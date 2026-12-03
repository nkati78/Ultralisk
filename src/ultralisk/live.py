"""Unattended live trading for one day on Alpaca. A scheduler starts it each weekday morning:

    python -m ultralisk.live            # trade the live strategy (paper unless ALPACA_PAPER_TRADE=false)
    python -m ultralisk.live --dry-run  # decide and log orders, send nothing
    python -m ultralisk.live --strategy NAME  # trade another registered strategy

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
from ultralisk.data.store import DEFAULT_DATA_DIR, LocalStore
from ultralisk.execution.alpaca import AccountSummary, AlpacaBroker, OrderRecord
from ultralisk.pipeline.intraday import decide_orders
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import Strategy, build_premarket_pipeline

DECISION_INTERVAL = timedelta(minutes=5)
SHARE_DECIMALS = 6  # fractional share precision sent to the broker

log = logging.getLogger("ultralisk.live")


class LiveDataProvider(DataProvider, Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]: ...


class Broker(Protocol):
    def account(self) -> AccountSummary: ...

    def positions(self) -> dict[str, float]: ...

    def submit(self, security_id: str, quantity: float) -> str: ...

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
    data_dir: Path = DEFAULT_DATA_DIR,
) -> None:
    sleep_until = sleep_until or (lambda at: _sleep_until(at, now))
    today = now().astimezone(EASTERN).date()
    hours = provider.market_hours(today)
    if hours is None:
        log.info("market closed on %s; nothing to do", today)
        return
    market_open, market_close = hours
    journal = data_dir / "decisions" / f"{today.isoformat()}.jsonl"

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
        LocalStore(data_dir).save("fills", today, fills)
        slippage = [f["slippage_bps"] for f in fills if f["slippage_bps"] is not None]
        log.info(
            "fills: %d of %d orders filled, mean slippage %s bps",
            sum(1 for f in fills if f["filled_quantity"] > 0),
            len(fills),
            f"{sum(slippage) / len(slippage):.2f}" if slippage else "n/a",
        )
    account = broker.account()
    log.info("close: equity %.2f, cash %.2f, positions %s", account.equity, account.cash, broker.positions())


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one live trading day on Alpaca.")
    parser.add_argument("--dry-run", action="store_true", help="decide and log orders without sending them")
    parser.add_argument("--strategy", choices=sorted(strategies.STRATEGIES), default=strategies.LIVE_STRATEGY)
    args = parser.parse_args(argv)

    log_dir = DEFAULT_DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_dir / f"{datetime.now(EASTERN).date().isoformat()}.log", encoding="utf-8"),
    ]
    if sys.stderr is not None:  # None under pythonw.exe (the scheduled task runs without a console)
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    _keep_awake()
    mode = "paper" if AlpacaCredentials.from_env().paper else "LIVE MONEY"
    log.info("starting: %s account, %s, strategy %s", mode, "dry run" if args.dry_run else "trading", args.strategy)
    try:
        run_trading_day(AlpacaDataProvider.from_env(), AlpacaBroker.from_env(), strategies.STRATEGIES[args.strategy], dry_run=args.dry_run)
    except Exception:
        log.exception("trading day aborted")
        return 1  # non-zero lets the scheduler restart it; positions are read back from Alpaca
    return 0


if __name__ == "__main__":
    sys.exit(main())
