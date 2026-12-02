"""Unattended live trading for one day on Alpaca. A scheduler starts it each weekday morning:

    python -m ultralisk.live            # trade (paper unless ALPACA_PAPER_TRADE=false)
    python -m ultralisk.live --dry-run  # decide and log orders, send nothing

It exits on market holidays, runs the pre-market pipeline, then every 5 minutes from the open
until 5 minutes before the close (13:00 on early-close days): reads positions and equity back
from Alpaca (the broker is the source of truth), polls live prices, decides with the same code
as the backtest, and sends market orders. At the close it cancels anything still open.
"""

import argparse
import logging
import math
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Protocol

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials, AlpacaDataProvider
from ultralisk.data.base import DataProvider
from ultralisk.data.store import DEFAULT_DATA_DIR
from ultralisk.execution.alpaca import AccountSummary, AlpacaBroker
from ultralisk.pipeline.intraday import decide_orders
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import build_premarket_pipeline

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
    now: Callable[[], datetime] = lambda: datetime.now(EASTERN),
    sleep_until: Callable[[datetime], None] | None = None,
    dry_run: bool = False,
) -> None:
    sleep_until = sleep_until or (lambda at: _sleep_until(at, now))
    today = now().astimezone(EASTERN).date()
    hours = provider.market_hours(today)
    if hours is None:
        log.info("market closed on %s; nothing to do", today)
        return
    market_open, market_close = hours

    premarket = build_premarket_pipeline(provider).run(PipelineState(as_of=today))
    log.info(
        "pre-market: %d candidates, %d after screens (excluded %d)",
        len(premarket.combined_signal) + len(premarket.excluded),
        len(premarket.combined_signal),
        len(premarket.excluded),
    )

    for at in decision_times(market_open, market_close):
        if at < now() - timedelta(minutes=1):
            continue  # started late (e.g. after a restart): skip decisions already missed
        sleep_until(at)
        _decide_and_trade(provider, broker, premarket, dry_run)

    sleep_until(market_close)
    if not dry_run:
        broker.cancel_all()
    account = broker.account()
    log.info("close: equity %.2f, cash %.2f, positions %s", account.equity, account.cash, broker.positions())


def _decide_and_trade(provider: LiveDataProvider, broker: Broker, premarket: PipelineState, dry_run: bool) -> None:
    if not dry_run:
        broker.cancel_all()  # an order still open from the last decision would be double-counted
    shares = broker.positions()
    equity = broker.account().equity
    prices = provider.latest_prices(sorted(set(premarket.combined_signal) | set(shares)))
    unpriced = sorted(sid for sid in shares if sid not in prices)
    if unpriced:
        log.warning("no live price for holdings %s; skipping this decision", unpriced)
        return

    orders = decide_orders(premarket, prices, shares, equity, premarket.cost_bps)
    for sid, quantity in sorted(orders.items(), key=lambda kv: kv[1]):  # sells first, freeing cash
        quantity = _order_quantity(quantity, shares.get(sid, 0.0))
        if quantity == 0:
            continue
        if dry_run:
            log.info("dry run: would %s %s %s at ~%.2f", "buy" if quantity > 0 else "sell", abs(quantity), sid, prices[sid])
            continue
        try:
            order_id = broker.submit(sid, quantity)
            log.info("%s %s %s at ~%.2f (order %s)", "bought" if quantity > 0 else "sold", abs(quantity), sid, prices[sid], order_id)
        except Exception:
            log.exception("order failed: %s %s", sid, quantity)  # one rejected order must not stop the day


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
    args = parser.parse_args(argv)

    log_dir = DEFAULT_DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_dir / f"{datetime.now(EASTERN).date().isoformat()}.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    _keep_awake()
    mode = "paper" if AlpacaCredentials.from_env().paper else "LIVE MONEY"
    log.info("starting: %s account, %s", mode, "dry run" if args.dry_run else "trading")
    try:
        run_trading_day(AlpacaDataProvider.from_env(), AlpacaBroker.from_env(), dry_run=args.dry_run)
    except Exception:
        log.exception("trading day aborted")
        return 1  # non-zero lets the scheduler restart it; positions are read back from Alpaca
    return 0


if __name__ == "__main__":
    sys.exit(main())
