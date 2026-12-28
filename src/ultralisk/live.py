"""Unattended live trading for one day. A scheduler starts it each weekday morning:

    python -m ultralisk.live            # trade the live strategy (paper unless ALPACA_PAPER_TRADE=false)
    python -m ultralisk.live --dry-run  # decide and log orders, send nothing
    python -m ultralisk.live --strategy NAME  # trade another registered strategy
    python -m ultralisk.live --broker tradestation  # orders at TradeStation (simulated unless TRADESTATION_SIM=false);
                                                    # a noise strategy's live prices and bars come from TradeStation too,
                                                    # the calendar from rules: nothing from Alpaca
    python -m ultralisk.live --broker schwab --dry-run  # the same with Schwab (no simulated account: every order is real);
                                                        # the journal and log go to <day>.schwab.* so it can run beside another broker
    python -m ultralisk.live --broker schwab --max-shares 1 --tag schwab1  # real orders, never more than 1 share held

A noise-momentum strategy (pipeline/noise.py, e.g. noise_qqq) runs its own day: pre-market noise
bands from the previous sessions' 1-minute bars, a check every 30 minutes from 10:00, market
orders (fractional longs, whole-share shorts) on the strategy's ETF only, and a flattening order one minute
before the close. Other holdings in the account are left alone. A step that fails (a dropped connection, a broker
error) is tried again, then skipped with an alert; the day goes on. If the day itself stops on an error it is started
again until the close, reading the position back from the broker. Errors also go to <data dir>/runs/alerts.log, which
scripts/alert_popup.py shows on screen.

It exits on market holidays, runs the pre-market pipeline, then every 5 minutes from the open
until 5 minutes before the close (13:00 on early-close days): reads positions and equity back
from Alpaca (the broker is the source of truth), polls live prices, decides with the same code
as the backtest, and sends market orders. At the close it cancels anything still open.

For analysis, every decision (prices, scores, targets, orders) is appended to
var/decisions/<day>.jsonl, and at the close the day's orders and fills are read back from
Alpaca into var/fills/<day>.json, with slippage against the price seen when deciding.
"""

import argparse
import json
import logging
import math
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ultralisk import strategies
from ultralisk.data.alpaca import EASTERN, AlpacaCredentials, AlpacaDataProvider
from ultralisk.data.base import DataProvider
from ultralisk.data.calendar import NyseCalendar
from ultralisk.data.paths import DATA_DIR, DataPaths
from ultralisk.data.store import LocalStore
from ultralisk.execution.alpaca import AccountSummary, AlpacaBroker, OrderRecord
from ultralisk.data.schwab import SchwabDataProvider
from ultralisk.data.tradestation import Calendar, TradeStationDataProvider
from ultralisk.execution.schwab import SchwabBroker, SchwabCredentials, SchwabHttp
from ultralisk.execution.tradestation import TradeStationBroker, TradeStationCredentials, TradeStationHttp
from ultralisk.pipeline import noise
from ultralisk.pipeline.intraday import decide_orders
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import Strategy, build_premarket_pipeline

DECISION_INTERVAL = timedelta(minutes=5)
SHARE_DECIMALS = 6  # fractional share precision sent to the broker
PREMARKET_LIMIT_BELOW_BID = 0.005  # the pre-market sale's limit: this far under the bid, so it fills at the bid
PREMARKET_FILL_WAIT_SECONDS = 60  # then cancel; what's left is sold at the open
PREMARKET_LATE = timedelta(minutes=30)  # a run started later than this after the exit time skips the pre-market sale
STEP_TRIES = 3  # a failed step of the noise day is tried this often, STEP_RETRY_SECONDS apart
STEP_RETRY_SECONDS = 10
CLOSE_TRIES = 4  # the last trade of the day: sent again until the position is right, while there's time
CLOSE_RETRY_SECONDS = 3
CLOSE_CUTOFF = timedelta(seconds=10)  # no new close order this close to the bell
RESTART_WAITS = (60, 120, 300)  # seconds before the day is started again after an error (then every 300)
CLOSE_TOLERANCE = 0.01  # at the close a long within this fraction of equity of the overnight hold is kept as is

log = logging.getLogger("ultralisk.live")


class LiveDataProvider(DataProvider, Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]: ...


class NoiseLiveProvider(Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def trading_days(self, start: date, end: date) -> list[date]: ...

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]: ...

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False) -> list[list[float] | None] | None: ...


class Broker(Protocol):
    fractional: bool  # False: whole shares only (noise strategies size longs in whole shares too)

    def account(self) -> AccountSummary: ...

    def positions(self) -> dict[str, float]: ...

    def submit(self, security_id: str, quantity: float, allow_short: bool = False) -> str: ...

    def submit_limit(self, security_id: str, quantity: float, limit_price: float, extended_hours: bool = False) -> str: ...

    def bid(self, security_id: str) -> float | None: ...  # real-time best bid, outside regular hours too; None if not available

    def cancel_all(self) -> None: ...

    def order_history(self, after: datetime) -> list[OrderRecord]: ...


def decision_times(market_open: datetime, market_close: datetime) -> list[datetime]:
    """Every 5 minutes from 5 minutes after the open to 5 minutes before the close, so the
    last orders still have time to fill."""
    times: list[datetime] = []
    at = market_open + DECISION_INTERVAL
    while at <= market_close - DECISION_INTERVAL:
        times.append(at)
        at += DECISION_INTERVAL
    return times


def run_trading_day(
    provider: LiveDataProvider,
    broker: Broker,
    strategy: Strategy,
    now: Callable[[], datetime] = lambda: datetime.now(EASTERN),
    sleep_until: Callable[[datetime], None] | None = None,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,  # the data root (data/paths.py)
) -> None:
    sleep_until = sleep_until or (lambda at: _sleep_until(at, now))
    today = now().astimezone(EASTERN).date()
    hours = provider.market_hours(today)
    if hours is None:
        log.info("market closed on %s; nothing to do", today)
        return
    market_open, market_close = hours
    journal = DataPaths(data_dir).runs("stocks") / "decisions" / f"{today.isoformat()}.jsonl"

    premarket = build_premarket_pipeline(provider, strategy).run(PipelineState(as_of=today))
    log.info(
        "pre-market (%s): %d candidates, %d after screens (excluded %d)",
        strategy.name,
        len(premarket.combined_signal) + len(premarket.excluded),
        len(premarket.combined_signal),
        len(premarket.excluded),
    )

    for at in decision_times(market_open, market_close):
        if at < now() - timedelta(minutes=1):
            continue  # started late (e.g. after a restart): skip decisions already missed
        sleep_until(at)
        _decide_and_trade(provider, broker, strategy, premarket, dry_run, now(), journal)

    sleep_until(market_close)
    if not dry_run:
        broker.cancel_all()
        fills = reconcile_fills(broker.order_history(market_open), journal)
        LocalStore(DataPaths(data_dir).runs("stocks")).save("fills", today, fills)
        slippage = [f["slippage_bps"] for f in fills if f["slippage_bps"] is not None]
        log.info(
            "fills: %d of %d orders filled, mean slippage %s bps",
            sum(1 for f in fills if f["filled_quantity"] > 0),
            len(fills),
            f"{sum(slippage) / len(slippage):.2f}" if slippage else "n/a",
        )
    _log_close(broker, strategy.name, dry_run, now(), journal)


FLATTEN_BEFORE_CLOSE = timedelta(minutes=1)
SIP_DELAY = timedelta(minutes=16)  # the free plan serves full-market bars once they are 15 minutes old
FLAT_WAIT_SECONDS = 10  # after closing a position, how long to wait for the fill before opening the other side


def run_noise_day(
    provider: NoiseLiveProvider,
    broker: Broker,
    strategy: noise.NoiseMomentum,
    now: Callable[[], datetime] = lambda: datetime.now(EASTERN),
    sleep_until: Callable[[datetime], None] | None = None,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,  # the data root (data/paths.py)
    pause: Callable[[float], None] = time.sleep,
    record_tag: str = "",  # the journal goes to <day>.<tag>.jsonl (a second broker's run beside the live one)
    max_shares: int | None = None,  # never hold more than this many shares, long or short (a small real test)
    max_hold_shares: int | None = None,  # the same for the overnight hold only; day trades keep their size
) -> None:
    """One day of noise-boundary momentum on `strategy.symbol`, with the backtest's rule
    (`run_noise_backtest`). Decides on the latest IEX trade and the IEX VWAP so far; the day's open
    is the first full-market trade. Orders, the position and sizing are in `strategy.traded` (another
    fund than the signal's with `trade_symbol`); the position is read back from the broker at every check.
    With `strategy.overnight`, the position held at the open (last night's hold) is sold at the open,
    and a minute before the close the position goes to the overnight hold instead of flat."""
    sleep_until = sleep_until or (lambda at: _sleep_until(at, now))
    today = now().astimezone(EASTERN).date()
    hours = provider.market_hours(today)
    if hours is None:
        log.info("market closed on %s; nothing to do", today)
        return
    market_open, market_close = hours
    if now() >= market_close:
        log.warning("started after the %s close; nothing to do", market_close.strftime("%H:%M"))
        return
    journal = DataPaths(data_dir).runs("stocks") / "decisions" / f"{today.isoformat()}{'.' + record_tag if record_tag else ''}.jsonl"
    sym = strategy.symbol
    levels: noise.NoiseLevels | None = None
    day_open: float | None = None

    def load_levels() -> None:
        nonlocal levels
        days = provider.trading_days(today - timedelta(days=strategy.history_days * 2 + 14), today - timedelta(days=1))[-strategy.history_days:]
        history = [s for d in days if (rows := provider.minute_rows(sym, d)) and (s := noise.Session.from_rows(rows))]
        levels = noise.premarket_levels(strategy, history)
        log.info("pre-market (%s): %s previous close %.2f, daily vol %.2f%%, size %.2f of equity",
                 strategy.name, sym, levels.prev_close, levels.daily_vol * 100, levels.size)

    def check(k: int, at: datetime) -> None:
        nonlocal day_open
        if levels is None:
            load_levels()
        assert levels is not None
        if day_open is None:
            first = provider.minute_rows(sym, today, until=min(at - SIP_DELAY, market_open + timedelta(minutes=1))) if at - SIP_DELAY > market_open else None
            if not first or not any(first):
                first = provider.minute_rows(sym, today, until=at, live=True)
            day_open = next((r[0] for r in first or [] if r), None)
        _noise_check(provider, broker, strategy, levels, day_open, k, at, dry_run, journal, pause, max_shares)

    def save_fills() -> None:
        broker.cancel_all()
        # From midnight, so the pre-market sale's order is in the record too.
        orders = broker.order_history(datetime.combine(today, datetime.min.time(), EASTERN))
        fills = [f for f in reconcile_fills(orders, journal) if f["symbol"] == strategy.traded]
        fills_path = DataPaths(data_dir).runs("stocks") / "fills" / f"{today.isoformat()}{'.' + record_tag if record_tag else ''}.json"
        fills_path.parent.mkdir(parents=True, exist_ok=True)
        fills_path.write_text(json.dumps(fills, sort_keys=True), encoding="utf-8")  # a tagged run keeps its own file
        slippage = [f["slippage_bps"] for f in fills if f["slippage_bps"] is not None]
        log.info("fills: %d of %d orders filled, mean slippage %s bps", sum(1 for f in fills if f["filled_quantity"] > 0), len(fills),
                 f"{sum(slippage) / len(slippage):.2f}" if slippage else "n/a")

    _attempt("pre-market bands", load_levels, pause)  # still missing: tried again at each check; selling the hold doesn't need them
    checks = noise.check_minutes(int((market_close - market_open).total_seconds() // 60), strategy.check_minutes)
    if strategy.overnight and strategy.overnight_exit:
        exit_at = datetime.combine(today, strategy.overnight_exit, EASTERN)
        if now() < exit_at + PREMARKET_LATE:
            sleep_until(exit_at)
            _attempt("pre-market sale", lambda: _noise_premarket_sale(broker, strategy, dry_run, now(), journal, pause), pause)
    if strategy.overnight and now() < market_open + timedelta(minutes=checks[0] + 1):
        sleep_until(market_open)  # a later start leaves any position to the first check's rule
        _attempt("open sale", lambda: _noise_open_sale(broker, strategy, dry_run, now(), journal), pause)
    for k in checks:
        at = market_open + timedelta(minutes=k + 1)
        if at < now() - timedelta(minutes=1):
            continue  # started late: skip checks already missed
        sleep_until(at)
        _attempt(f"{at:%H:%M} check", lambda: check(k, at), pause)

    sleep_until(market_close - FLATTEN_BEFORE_CLOSE)
    if not record_tag and _no_hold(DataPaths(data_dir).no_hold, today):
        log.info("no overnight hold today (%s): going flat at the close", DataPaths(data_dir).no_hold.name)
        strategy = replace(strategy, overnight=0.0)
    hold_cap = min((n for n in (max_shares, max_hold_shares) if n is not None), default=None)
    _noise_close(provider, broker, strategy, dry_run, now, market_close, journal, pause, hold_cap)
    sleep_until(market_close)
    if not dry_run:
        _attempt("fills record", save_fills, pause)
    _attempt("close record", lambda: _log_close(broker, strategy.name, dry_run, now(), journal), pause)


def _attempt(what: str, step: Callable[[], None], pause: Callable[[float], None]) -> bool:
    """Run one step of the day; on an error try it again, then give up on the step (logged as an error, so it
    alerts) but not on the day. Each step reads the position back from the broker first and stops raising
    once it has sent an order, so a second try never repeats one."""
    for n in range(1, STEP_TRIES + 1):
        try:
            step()
            return True
        except Exception:
            log.log(logging.ERROR if n == STEP_TRIES else logging.WARNING, "%s failed (try %d of %d)", what, n, STEP_TRIES, exc_info=True)
            if n < STEP_TRIES:
                pause(STEP_RETRY_SECONDS)
    return False


def _log_close(broker: Broker, strategy: str, dry_run: bool, at: datetime, journal: Path) -> None:
    """The day's last journal line: equity, cash and positions after the close."""
    account, positions = broker.account(), broker.positions()
    log.info("close: equity %.2f, cash %.2f, positions %s", account.equity, account.cash, positions)
    _append(journal, {"time": at.isoformat(), "strategy": strategy, "close": True, "dry_run": dry_run,
                      "equity": account.equity, "cash": account.cash, "positions": positions})


def _noise_check(
    provider: NoiseLiveProvider,
    broker: Broker,
    strategy: noise.NoiseMomentum,
    levels: noise.NoiseLevels,
    day_open: float | None,
    k: int,
    at: datetime,
    dry_run: bool,
    journal: Path,
    pause: Callable[[float], None],
    max_shares: int | None = None,
) -> None:
    sym, traded = strategy.symbol, strategy.traded
    if not dry_run:
        broker.cancel_all()
    held = broker.positions().get(traded, 0.0)
    equity = broker.account().equity
    prices = provider.latest_prices(list(dict.fromkeys([sym, traded])))
    price, traded_price = prices.get(sym), prices.get(traded)
    rows = provider.minute_rows(sym, at.date(), until=at, live=True) or []
    record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "equity": equity, "held": held, "price": price, "open": day_open}
    if traded != sym:
        record["traded_price"] = traded_price
    if price is None or traded_price is None or day_open is None:
        log.warning("no live price or open for %s; skipping this check", sym)
        _append(journal, {**record, "skipped": "no live price" if price is None or traded_price is None else "no open"})
        return
    vwap = noise.vwap(rows) or price
    upper, lower = noise.bands(levels, day_open, k)
    side = (held > 0) - (held < 0)
    new = noise.decide(side, price, upper, lower, vwap, strategy.long_short)
    record |= {"vwap": vwap, "upper": upper, "lower": lower, "side": side, "new_side": new, "orders": []}
    if new != side:
        target = _capped(noise.target_shares(new, levels.size, equity, traded_price, broker.fractional), max_shares)
        steps = [-held, target] if held and target and (held > 0) != (target > 0) else [target - held]  # never cross zero in one order
        try:
            for n, quantity in enumerate(q for q in steps if q):
                if n and not dry_run:
                    _wait_flat(broker, traded, pause)
                record["orders"].append(_send(broker, traded, quantity, traded_price, dry_run))
                if "error" in record["orders"][-1]:
                    break  # don't open the other side on a close that failed
        except Exception as e:  # an order may be in: leave it to the next check, never repeat it
            record["error"] = str(e)
            log.exception("%s check stopped after sending an order", at.strftime("%H:%M"))
    _append(journal, record)


def _noise_premarket_sale(
    broker: Broker, strategy: noise.NoiseMomentum, dry_run: bool, at: datetime, journal: Path, pause: Callable[[float], None],
) -> None:
    """Sell last night's hold at `strategy.overnight_exit`, before the open: an extended-hours limit order a little
    under the real-time bid (marketable: it fills at the bid or better). Not filled within a minute: cancelled,
    and the open sale sells what's left. No bid (e.g. Alpaca's free data): left to the open sale."""
    sym = strategy.traded
    if not dry_run:
        broker.cancel_all()
    held = broker.positions().get(sym, 0.0)
    record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "held": held, "premarket_sale": True, "orders": []}
    if held > 0:
        bid = broker.bid(sym)
        record["bid"] = bid
        if bid is None:
            log.warning("no pre-market bid for %s; the hold is left for the open sale", sym)
        else:
            limit = math.floor(bid * (1 - PREMARKET_LIMIT_BELOW_BID) * 100) / 100
            entry: dict[str, Any] = {"symbol": sym, "quantity": -held, "price": bid, "limit": limit, "order_id": None}
            if dry_run:
                log.info("dry run: would sell %s %s pre-market, limit %.2f", held, sym, limit)
            else:
                try:
                    entry["order_id"] = broker.submit_limit(sym, -held, limit, extended_hours=True)
                    log.info("sold %s %s pre-market, limit %.2f (order %s)", held, sym, limit, entry["order_id"])
                    for _ in range(PREMARKET_FILL_WAIT_SECONDS):
                        if not broker.positions().get(sym):
                            break
                        pause(1)
                    else:
                        broker.cancel_all()
                        log.warning("pre-market sale of %s not filled after %d s; cancelled, the rest goes at the open", sym, PREMARKET_FILL_WAIT_SECONDS)
                except Exception as e:
                    entry["error"] = str(e)
                    log.exception("pre-market order failed: %s", sym)
            record["orders"].append(entry)
    _append(journal, record)


def _noise_open_sale(broker: Broker, strategy: noise.NoiseMomentum, dry_run: bool, at: datetime, journal: Path) -> None:
    """Sell last night's hold at the open, at the market."""
    if not dry_run:
        broker.cancel_all()
    held = broker.positions().get(strategy.traded, 0.0)
    record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "held": held, "open_sale": True, "orders": []}
    if held:
        record["orders"].append(_send(broker, strategy.traded, -held, None, dry_run))
    _append(journal, record)


def _noise_close(
    provider: NoiseLiveProvider, broker: Broker, strategy: noise.NoiseMomentum, dry_run: bool, now: Callable[[], datetime],
    market_close: datetime, journal: Path, pause: Callable[[float], None], max_shares: int | None = None,
) -> None:
    """A minute before the close, at the market: flat, or with `strategy.overnight` long that
    fraction of equity (one order for the difference; a short is bought back first; a long
    already within CLOSE_TOLERANCE of equity of it is left as is). The position is then read back; if it isn't
    there (an order rejected or not filled) the difference is sent again until just before the close. Before
    sending again, the position must equal the first one plus the fills since: a position that hasn't
    caught up with a fill would otherwise be bought or sold twice."""
    sym = strategy.traded
    since = now() - timedelta(seconds=5)  # the broker's order times are in whole seconds
    first: float | None = None
    for n in range(CLOSE_TRIES):
        if n:
            pause(CLOSE_RETRY_SECONDS)
        if now() >= market_close - CLOSE_CUTOFF:
            break
        try:
            if not dry_run:
                broker.cancel_all()
            held = broker.positions().get(sym, 0.0)
            if first is None:
                first = held
            else:
                filled = sum((1 if o.side == "buy" else -1) * o.filled_quantity for o in broker.order_history(since) if o.symbol == sym)
                if not _same(held, first + filled):
                    log.warning("close: %s position %s doesn't match %s held plus %s filled yet; waiting", sym, held, first, filled)
                    continue
            record: dict[str, Any] = {"time": now().isoformat(), "strategy": strategy.name, "held": held, "flatten": True, "orders": []}
            target = 0.0
            price = provider.latest_prices([sym]).get(sym) if strategy.overnight else None
            if price:
                equity = broker.account().equity
                target = _capped(noise.target_shares(1, strategy.overnight, equity, price, broker.fractional), max_shares)
                record |= {"equity": equity, "price": price, "overnight_target": target}
                if held > 0 and abs(target - held) * price < CLOSE_TOLERANCE * equity and (max_shares is None or held <= max_shares):
                    target = held  # already long about the hold: a top-up or trim this small only pays a spread
            elif strategy.overnight:
                log.warning("no live price for %s at the close; going flat instead of holding overnight", sym)
            steps = [q for q in ([-held, target] if held < 0 < target else [target - held]) if q]  # never cross zero in one order
            try:
                for i, quantity in enumerate(steps):
                    if i and not dry_run:
                        _wait_flat(broker, sym, pause)
                    record["orders"].append(_send(broker, sym, quantity, price, dry_run))
                    if "error" in record["orders"][-1]:
                        break
            finally:
                if steps or not n:
                    _append(journal, record)
            if dry_run or _reached(broker, sym, target, pause):
                return
        except Exception:
            log.warning("close: try %d of %d failed", n + 1, CLOSE_TRIES, exc_info=True)
    log.error("the closing trade in %s is not confirmed: check the position at the broker", sym)


def _no_hold(path: Path, today: date) -> bool:
    """Whether the user has switched off the overnight hold for `today`: its date, or `always`, is a line in `path`."""
    return path.exists() and not {today.isoformat(), "always"}.isdisjoint(path.read_text(encoding="utf-8").split())


def _capped(shares: float, max_shares: int | None) -> float:
    return shares if max_shares is None else max(-max_shares, min(max_shares, shares))


def _same(a: float, b: float) -> bool:
    return abs(a - b) < 10**-SHARE_DECIMALS / 2


def _reached(broker: Broker, sym: str, target: float, pause: Callable[[float], None]) -> bool:
    for _ in range(FLAT_WAIT_SECONDS):
        if _same(broker.positions().get(sym, 0.0), target):
            return True
        pause(1)
    return False


def _send(broker: Broker, sym: str, quantity: float, price: float | None, dry_run: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {"symbol": sym, "quantity": quantity, "price": price, "order_id": None}
    if dry_run:
        log.info("dry run: would %s %s %s", "buy" if quantity > 0 else "sell", abs(quantity), sym)
        return entry
    try:
        entry["order_id"] = broker.submit(sym, quantity, allow_short=True)
        log.info("%s %s %s (order %s)", "bought" if quantity > 0 else "sold", abs(quantity), sym, entry["order_id"])
    except Exception as e:
        entry["error"] = str(e)
        log.exception("order failed: %s %s", sym, quantity)
    return entry


def _wait_flat(broker: Broker, sym: str, pause: Callable[[float], None]) -> None:
    for _ in range(FLAT_WAIT_SECONDS):
        if not broker.positions().get(sym):
            return
        pause(1)
    log.warning("%s position not closed after %d s; sending the opening order anyway", sym, FLAT_WAIT_SECONDS)


def reconcile_fills(orders: list[OrderRecord], journal: Path) -> list[dict[str, Any]]:
    """The broker's orders joined (by order id) to the price seen when each was decided.
    Slippage is in bps, positive when the fill was worse than that price (paid more on a buy,
    got less on a sell)."""
    decided: dict[str, float] = {}
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            for o in json.loads(line).get("orders", []):
                if o.get("order_id"):
                    decided[o["order_id"]] = o["price"]
    fills: list[dict[str, Any]] = []
    for order in orders:
        decision_price = decided.get(order.id)
        slippage = None
        if order.fill_price is not None and decision_price:
            sign = 1 if order.side == "buy" else -1
            slippage = sign * (order.fill_price / decision_price - 1) * 10_000
        fills.append({**asdict(order), "decision_price": decision_price, "slippage_bps": slippage})
    return fills


def _decide_and_trade(
    provider: LiveDataProvider,
    broker: Broker,
    strategy: Strategy,
    premarket: PipelineState,
    dry_run: bool,
    at: datetime,
    journal: Path,
) -> None:
    if not dry_run:
        broker.cancel_all()  # an order still open from the last decision would be double-counted
    shares = broker.positions()
    equity = broker.account().equity
    prices = provider.latest_prices(sorted(set(premarket.combined_signal) | set(shares)))
    record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "equity": equity, "shares": shares, "prices": prices}
    unpriced = sorted(sid for sid in shares if sid not in prices)
    if unpriced:
        log.warning("no live price for holdings %s; skipping this decision", unpriced)
        _append(journal, {**record, "skipped": f"no live price for holdings {unpriced}"})
        return

    decision = decide_orders(premarket, strategy, prices, shares, equity, premarket.cost_bps)
    record["scores"] = decision.scores
    record["targets"] = {sid: w for sid, w in decision.targets.items() if w > 0}
    record["orders"] = []
    for sid, quantity in sorted(decision.orders.items(), key=lambda kv: kv[1]):  # sells first, freeing cash
        quantity = _order_quantity(quantity, shares.get(sid, 0.0))
        if quantity == 0:
            continue
        entry: dict[str, Any] = {"symbol": sid, "quantity": quantity, "price": prices[sid], "order_id": None}
        record["orders"].append(entry)
        if dry_run:
            log.info("dry run: would %s %s %s at ~%.2f", "buy" if quantity > 0 else "sell", abs(quantity), sid, prices[sid])
            continue
        try:
            entry["order_id"] = broker.submit(sid, quantity)
            log.info("%s %s %s at ~%.2f (order %s)", "bought" if quantity > 0 else "sold", abs(quantity), sid, prices[sid], entry["order_id"])
        except Exception as e:
            entry["error"] = str(e)
            log.exception("order failed: %s %s", sid, quantity)  # one rejected order must not stop the day
    _append(journal, record)


def _append(journal: Path, record: dict[str, Any]) -> None:
    """One JSON line per decision, appended, so a crash loses at most the decision in progress."""
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def _order_quantity(quantity: float, held: float) -> float:
    """Round to the broker's fractional precision, never selling more than is held. A sell of
    (nearly) the whole holding sells exactly the holding, so no dust is left behind."""
    if quantity < 0 and -quantity >= held * (1 - 1e-6):
        return -held
    scale = 10**SHARE_DECIMALS
    return math.trunc(quantity * scale) / scale


def _sleep_until(at: datetime, now: Callable[[], datetime]) -> None:
    while (remaining := (at - now()).total_seconds()) > 0:
        time.sleep(min(remaining, 30))


def _keep_awake() -> None:
    """Stop Windows from sleeping while this process runs (released when it exits)."""
    if sys.platform == "win32":
        import ctypes

        es_continuous, es_system_required = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)


def schwab_signed_in(creds: SchwabCredentials, calendar: Calendar, now: datetime) -> bool:
    """False (logged as an error: nothing is traded) if the weekly sign-in runs out before today's close; a
    warning if it runs out before the next session's close, so there's a day to sign in again."""
    expires = creds.refresh_expires
    if expires is None:
        log.warning("Schwab sign-in time not recorded; run python -m ultralisk.execution.schwab login")
        return True
    sessions = [h for d in calendar.trading_days(now.date(), now.date() + timedelta(days=10)) if (h := calendar.market_hours(d))]
    closes = [close for _, close in sessions if close > now]
    if closes and expires < closes[0] + timedelta(minutes=5):
        log.error("Schwab sign-in expires %s, before today's close: not trading. Run python -m ultralisk.execution.schwab login",
                  expires.astimezone(EASTERN))
        return False
    if len(closes) > 1 and expires < closes[1] + timedelta(minutes=5):
        log.warning("Schwab sign-in expires %s, before the next session's close: run python -m ultralisk.execution.schwab login today",
                    expires.astimezone(EASTERN))
    return True


class _AlertFormatter(logging.Formatter):
    """One line per error: time, which run, what failed, and the exception without its traceback."""

    def __init__(self, run: str) -> None:
        super().__init__()
        self._run = run

    def format(self, record: logging.LogRecord) -> str:
        error = record.exc_info[1] if record.exc_info else None
        text = f"{self.formatTime(record)} [{self._run}] {record.getMessage()}{f': {error}' if error else ''}"
        return " ".join(text.split())


def _trade(args: argparse.Namespace, tag: str) -> int:
    """Connect and run the day once."""
    if args.broker == "tradestation":
        paper = TradeStationCredentials.from_env().sim
    elif args.broker == "schwab":
        paper = False  # Schwab has no simulated account
    else:
        paper = AlpacaCredentials.from_env().paper
    log.info("starting: %s %s account, %s%s, strategy %s", args.broker, "paper" if paper else "LIVE MONEY",
             "dry run" if args.dry_run else "trading", (f" at most {args.max_shares} share(s)" if args.max_shares else "")
             + (f", at most {args.max_hold_shares} share(s) overnight" if args.max_hold_shares is not None else ""), args.strategy)
    strategy = strategies.STRATEGIES[args.strategy]
    broker: Broker
    noise_data: NoiseLiveProvider
    if args.broker == "tradestation":
        creds = TradeStationCredentials.from_env()
        http = TradeStationHttp(creds)
        broker = TradeStationBroker(http, creds.account_id)
        noise_data = TradeStationDataProvider(http, NyseCalendar())
    elif args.broker == "schwab":
        schwab = SchwabCredentials.from_env()
        if not schwab_signed_in(schwab, NyseCalendar(), datetime.now(EASTERN)):
            return 1
        schwab_http = SchwabHttp(schwab)
        broker = SchwabBroker(schwab_http, schwab.account_number)
        noise_data = SchwabDataProvider(schwab_http, NyseCalendar())
    else:
        broker = AlpacaBroker.from_env()
        noise_data = AlpacaDataProvider.from_env()
    if isinstance(strategy, noise.NoiseMomentum):
        run_noise_day(noise_data, broker, strategy, dry_run=args.dry_run, record_tag=tag, max_shares=args.max_shares,
                      max_hold_shares=args.max_hold_shares)
    else:
        run_trading_day(AlpacaDataProvider.from_env(), broker, strategy, dry_run=args.dry_run)
    return 0


def run_until_done(
    day: Callable[[], int],
    now: Callable[[], datetime] = lambda: datetime.now(EASTERN),
    pause: Callable[[float], None] = time.sleep,
) -> int:
    """`day` again after an error, until 16:00 ET: Windows' task scheduler doesn't restart a program that exits
    with an error. A restarted day reads the position back from the broker and skips what it missed."""
    failures = 0
    while True:
        try:
            return day()
        except Exception:
            # The first failure alerts; the ones after it are the same problem.
            log.log(logging.WARNING if failures else logging.ERROR, "trading day stopped by an error", exc_info=True)
        wait = RESTART_WAITS[min(failures, len(RESTART_WAITS) - 1)]
        failures += 1
        if now() + timedelta(seconds=wait) >= now().replace(hour=16, minute=0, second=0, microsecond=0):
            log.error("trading day given up after %d errors", failures)
            return 1
        log.info("starting the day again in %d s", wait)
        pause(wait)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one live trading day.")
    parser.add_argument("--dry-run", action="store_true", help="decide and log orders without sending them")
    parser.add_argument("--strategy", choices=sorted(strategies.STRATEGIES), default=strategies.LIVE_STRATEGY)
    parser.add_argument("--broker", choices=["alpaca", "tradestation", "schwab"], default="alpaca",
                        help="where orders go; tradestation and schwab also supply a noise strategy's live prices and bars, with the NYSE calendar from rules (no Alpaca)")
    parser.add_argument("--max-shares", type=int, help="noise strategies: never hold more than this many shares (a small real test)")
    parser.add_argument("--max-hold-shares", type=int, help="noise strategies: never hold more than this many shares overnight; day trades keep their size")
    parser.add_argument("--tag", help="records go to <day>.<tag>.* (default: schwab for --broker schwab, else none)")
    args = parser.parse_args(argv)
    if args.max_shares is not None and (args.max_shares < 1 or not isinstance(strategies.STRATEGIES[args.strategy], noise.NoiseMomentum)):
        parser.error("--max-shares needs a noise strategy and at least 1 share")
    tag = args.tag if args.tag is not None else "schwab" if args.broker == "schwab" else ""

    log_dir = DataPaths().runs("stocks") / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    alerts = logging.FileHandler(DataPaths().alerts, encoding="utf-8", delay=True)
    alerts.setLevel(logging.ERROR)
    alerts.setFormatter(_AlertFormatter(f"{args.broker}{' dry run' if args.dry_run else ''}"))
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_dir / f"{datetime.now(EASTERN).date().isoformat()}{'.' + tag if tag else ''}.log", encoding="utf-8"),
        alerts,
    ]
    if sys.stderr is not None:  # None under pythonw.exe (the scheduled task runs without a console)
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    _keep_awake()
    return run_until_done(lambda: _trade(args, tag))


if __name__ == "__main__":
    sys.exit(main())
