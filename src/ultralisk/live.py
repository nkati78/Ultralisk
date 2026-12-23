"""Unattended live trading for one day on Alpaca. A scheduler starts it each weekday morning:

    python -m ultralisk.live            # trade the live strategy (paper unless ALPACA_PAPER_TRADE=false)
    python -m ultralisk.live --dry-run  # decide and log orders, send nothing
    python -m ultralisk.live --strategy NAME  # trade another registered strategy
    python -m ultralisk.live --broker tradestation  # orders at TradeStation (simulated unless TRADESTATION_SIM=false);
                                                    # a noise strategy's live prices and bars come from TradeStation too,
                                                    # the calendar from rules: nothing from Alpaca
    python -m ultralisk.live --broker schwab --dry-run  # the same with Schwab (no simulated account: every order is real);
                                                        # the journal and log go to <day>.schwab.* so it can run beside another broker

A noise-momentum strategy (pipeline/noise.py, e.g. noise_qqq) runs its own day: pre-market noise
bands from the previous sessions' 1-minute bars, a check every 30 minutes from 10:00, market
orders (fractional longs, whole-share shorts) on the strategy's ETF only, and a flattening order one minute
before the close. Other holdings in the account are left alone.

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
from dataclasses import asdict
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
    journal = DataPaths(data_dir).runs("stocks") / "decisions" / f"{today.isoformat()}{'.' + record_tag if record_tag else ''}.jsonl"
    sym = strategy.symbol

    days = provider.trading_days(today - timedelta(days=strategy.history_days * 2 + 14), today - timedelta(days=1))[-strategy.history_days:]
    history = [s for d in days if (rows := provider.minute_rows(sym, d)) and (s := noise.Session.from_rows(rows))]
    levels = noise.premarket_levels(strategy, history)
    log.info("pre-market (%s): %s previous close %.2f, daily vol %.2f%%, size %.2f of equity",
             strategy.name, sym, levels.prev_close, levels.daily_vol * 100, levels.size)

    session_minutes = int((market_close - market_open).total_seconds() // 60)
    checks = noise.check_minutes(session_minutes, strategy.check_minutes)
    if strategy.overnight and strategy.overnight_exit:
        exit_at = datetime.combine(today, strategy.overnight_exit, EASTERN)
        if now() < exit_at + PREMARKET_LATE:
            sleep_until(exit_at)
            _noise_premarket_sale(broker, strategy, dry_run, now(), journal, pause)
    if strategy.overnight and now() < market_open + timedelta(minutes=checks[0] + 1):
        sleep_until(market_open)  # a later start leaves any position to the first check's rule
        _noise_open_sale(broker, strategy, dry_run, now(), journal)
    day_open: float | None = None
    for k in checks:
        at = market_open + timedelta(minutes=k + 1)
        if at < now() - timedelta(minutes=1):
            continue  # started late: skip checks already missed
        sleep_until(at)
        if day_open is None:
            first = provider.minute_rows(sym, today, until=min(at - SIP_DELAY, market_open + timedelta(minutes=1))) if at - SIP_DELAY > market_open else None
            if not first or not any(first):
                first = provider.minute_rows(sym, today, until=at, live=True)
            day_open = next((r[0] for r in first or [] if r), None)
        _noise_check(provider, broker, strategy, levels, day_open, k, at, dry_run, journal, pause)

    sleep_until(market_close - FLATTEN_BEFORE_CLOSE)
    _noise_close(provider, broker, strategy, dry_run, now(), journal, pause)
    sleep_until(market_close)
    if not dry_run:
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
    _log_close(broker, strategy.name, dry_run, now(), journal)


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
        target = noise.target_shares(new, levels.size, equity, traded_price, broker.fractional)
        steps = [-held, target] if held and target and (held > 0) != (target > 0) else [target - held]  # never cross zero in one order
        for n, quantity in enumerate(q for q in steps if q):
            if n and not dry_run:
                _wait_flat(broker, traded, pause)
            record["orders"].append(_send(broker, traded, quantity, traded_price, dry_run))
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
    provider: NoiseLiveProvider, broker: Broker, strategy: noise.NoiseMomentum, dry_run: bool, at: datetime, journal: Path,
    pause: Callable[[float], None],
) -> None:
    """A minute before the close, at the market: flat, or with `strategy.overnight` long that
    fraction of equity in fractional shares (one order for the difference; a short is bought back first; a long
    already within CLOSE_TOLERANCE of equity of it is left as is)."""
    sym = strategy.traded
    if not dry_run:
        broker.cancel_all()
    held = broker.positions().get(sym, 0.0)
    record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "held": held, "flatten": True, "orders": []}
    target = 0.0
    price = provider.latest_prices([sym]).get(sym) if strategy.overnight else None
    if price:
        equity = broker.account().equity
        target = noise.target_shares(1, strategy.overnight, equity, price, broker.fractional)
        record |= {"equity": equity, "price": price, "overnight_target": target}
        if held > 0 and abs(target - held) * price < CLOSE_TOLERANCE * equity:
            target = held  # already long about the hold: a top-up or trim this small only pays a spread
    elif strategy.overnight:
        log.warning("no live price for %s at the close; going flat instead of holding overnight", sym)
    steps = [-held, target] if held < 0 < target else [target - held]  # never cross zero in one order
    for n, quantity in enumerate(q for q in steps if q):
        if n and not dry_run:
            _wait_flat(broker, sym, pause)
        record["orders"].append(_send(broker, sym, quantity, price, dry_run))
    _append(journal, record)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one live trading day on Alpaca.")
    parser.add_argument("--dry-run", action="store_true", help="decide and log orders without sending them")
    parser.add_argument("--strategy", choices=sorted(strategies.STRATEGIES), default=strategies.LIVE_STRATEGY)
    parser.add_argument("--broker", choices=["alpaca", "tradestation", "schwab"], default="alpaca",
                        help="where orders go; tradestation and schwab also supply a noise strategy's live prices and bars, with the NYSE calendar from rules (no Alpaca)")
    args = parser.parse_args(argv)

    log_dir = DataPaths().runs("stocks") / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_dir / f"{datetime.now(EASTERN).date().isoformat()}{'.schwab' if args.broker == 'schwab' else ''}.log", encoding="utf-8"),
    ]
    if sys.stderr is not None:  # None under pythonw.exe (the scheduled task runs without a console)
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    _keep_awake()
    if args.broker == "tradestation":
        paper = TradeStationCredentials.from_env().sim
    elif args.broker == "schwab":
        paper = False  # Schwab has no simulated account
    else:
        paper = AlpacaCredentials.from_env().paper
    log.info("starting: %s %s account, %s, strategy %s", args.broker, "paper" if paper else "LIVE MONEY",
             "dry run" if args.dry_run else "trading", args.strategy)
    try:
        strategy = strategies.STRATEGIES[args.strategy]
        broker: Broker
        if args.broker == "tradestation":
            creds = TradeStationCredentials.from_env()
            http = TradeStationHttp(creds)
            broker = TradeStationBroker(http, creds.account_id)
            noise_data: NoiseLiveProvider = TradeStationDataProvider(http, NyseCalendar())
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
            run_noise_day(noise_data, broker, strategy, dry_run=args.dry_run, record_tag="schwab" if args.broker == "schwab" else "")
        else:
            run_trading_day(AlpacaDataProvider.from_env(), broker, strategy, dry_run=args.dry_run)
    except Exception:
        log.exception("trading day aborted")
        return 1  # non-zero lets the scheduler restart it; positions are read back from Alpaca
    return 0


if __name__ == "__main__":
    sys.exit(main())
