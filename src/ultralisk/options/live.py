"""Live (paper) trading of one options strategy for one day on Alpaca:

    python -m ultralisk.options.live --strategy NAME [--dry-run]

Exits on market holidays; pre-market, the strategy's step on the underlyings' previous sessions
(raw SIP 1-minute bars); then at each check (the backtest's schedule): cancel open option orders,
read option positions and equity from Alpaca, build the market view (IEX 1-minute bars of the
underlying so far, listed contracts near the money, indicative quote midpoints), let the strategy
decide, drop orders the expiry-day cutoff would reject, and send each ticket (closing tickets
first) as a day market order, multi-leg for spreads. Positions expiring today are closed
EXPIRY_EXIT_MINUTES before the close (Alpaca may liquidate them from 15:45); with `flat_at_close`
everything is closed a minute before the close. Records go under <data dir>/runs/options: logs,
decisions/<day>.jsonl (each check's inputs and orders), fills/<day>.json at the close.
"""

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials, AlpacaDataProvider
from ultralisk.data.paths import DATA_DIR, DataPaths
from ultralisk.data.store import LocalStore
from ultralisk.execution.alpaca import AccountSummary, OrderRecord
from ultralisk.options.alpaca import CREDENTIALS_PREFIX, AlpacaOptionsBroker, AlpacaOptionsData
from ultralisk.options.contracts import EXPIRY_EXIT_MINUTES, parse
from ultralisk.options.data import BAND, MAX_DTE
from ultralisk.options.strategies import STRATEGIES
from ultralisk.options.strategy import OptionOrder, OptionStrategy, Ticket, opening_blocked
from ultralisk.pipeline import noise
from ultralisk.pipeline.noise import Row

log = logging.getLogger("ultralisk.options.live")


class UnderlyingData(Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def trading_days(self, start: date, end: date) -> list[date]: ...

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False, raw: bool = False) -> list[Row] | None: ...


class OptionData(Protocol):
    def chain(self, underlying: str, today: date, price: float, max_dte: int, band: float) -> dict[date, dict[str, list[float]]]: ...

    def prices(self, symbols: list[str]) -> dict[str, float]: ...


class OptionBroker(Protocol):
    def account(self) -> AccountSummary: ...

    def positions(self) -> dict[str, int]: ...

    def submit(self, ticket: Ticket, limit_price: float | None = None) -> str: ...

    def cancel_all(self) -> None: ...

    def order_history(self, after: datetime) -> list[OrderRecord]: ...


class LiveView:
    def __init__(self, day: date, minute: int, session_minutes: int, rows: dict[str, list[Row]],
                 chains: dict[str, dict[date, dict[str, list[float]]]], options: OptionData) -> None:
        self.day, self.minute, self.session_minutes = day, minute, session_minutes
        self._rows, self._chains, self._options = rows, chains, options
        self.prices: dict[str, float] = {}  # every option price the strategy looked at, for the journal

    def underlying(self, symbol: str) -> list[Row]:
        return self._rows[symbol]

    def chain(self, symbol: str) -> dict[date, dict[str, list[float]]]:
        return self._chains[symbol]

    def price(self, contract: str) -> float | None:
        if contract not in self.prices:
            got = self._options.prices([contract]).get(contract)
            if got is None:
                return None
            self.prices[contract] = got
        return self.prices[contract]


def run_options_day(
    stocks: UnderlyingData,
    options: OptionData,
    broker: OptionBroker,
    strategy: OptionStrategy,
    now: Callable[[], datetime] = lambda: datetime.now(EASTERN),
    sleep_until: Callable[[datetime], None] | None = None,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,  # the data root (data/paths.py)
    max_dte: int = MAX_DTE,
    band: float = BAND,
) -> None:
    sleep_until = sleep_until or (lambda at: _sleep_until(at, now))
    today = now().astimezone(EASTERN).date()
    hours = stocks.market_hours(today)
    if hours is None:
        log.info("market closed on %s; nothing to do", today)
        return
    market_open, market_close = hours
    n = int((market_close - market_open).total_seconds() // 60)
    journal = DataPaths(data_dir).runs("options") / "decisions" / f"{today.isoformat()}.jsonl"

    days = stocks.trading_days(today - timedelta(days=strategy.history_days * 2 + 14), today - timedelta(days=1))[-strategy.history_days:]
    history = {u: [s for d in days if (r := stocks.minute_rows(u, d, raw=True)) and (s := noise.Session.from_rows(r))] for u in strategy.underlyings}
    state = strategy.premarket(history)
    log.info("pre-market (%s): %s", strategy.name, state)

    checks = set(noise.check_minutes(n, strategy.check_minutes))
    expiry_exit, flatten = n - EXPIRY_EXIT_MINUTES - 1, n - 2
    for k in sorted(checks | {expiry_exit, flatten}):
        at = market_open + timedelta(minutes=k + 1)
        if at < now() - timedelta(minutes=1):
            continue  # started late: skip what was missed
        sleep_until(at)
        if not dry_run:
            broker.cancel_all()
        positions = broker.positions()
        record: dict[str, Any] = {"time": at.isoformat(), "strategy": strategy.name, "positions": positions, "tickets": []}
        tickets: list[Ticket] = []
        if k in checks:
            rows = {u: stocks.minute_rows(u, today, until=at, live=True) or [] for u in strategy.underlyings}
            chains = {}
            for u, r in rows.items():
                s = noise.Session.from_rows(r)
                chains[u] = options.chain(u, today, s.closes[-1], max_dte, band) if s else {}
            view = LiveView(today, k, n, rows, chains, options)
            equity = broker.account().equity
            tickets += strategy.decide(view, state, positions, equity)
            record |= {"equity": equity, "underlying": {u: r[-1] if r else None for u, r in rows.items()}, "option_prices": view.prices}
        if k == expiry_exit:
            tickets += [(OptionOrder(s, -q),) for s, q in positions.items() if parse(s).expiry == today]
        if k == flatten and strategy.flat_at_close:
            tickets += [(OptionOrder(s, -q),) for s, q in positions.items()]
        sent: set[str] = set()
        for ticket in sorted(tickets, key=lambda t: not _closing(t, positions)):  # closing first
            if any(o.symbol in sent for o in ticket):
                continue  # already closed by an earlier ticket this minute
            sent |= {o.symbol for o in ticket}
            record["tickets"].append(_send(broker, ticket, positions, today, k + 1, n, dry_run))
        _append(journal, record)

    sleep_until(market_close)
    if not dry_run:
        fills = [asdict(o) for o in broker.order_history(market_open)]
        LocalStore(DataPaths(data_dir).runs("options")).save("fills", today, fills)
        log.info("fills: %d option orders, %d filled", len(fills), sum(1 for f in fills if f["filled_quantity"] > 0))
    log.info("close: equity %.2f, option positions %s", broker.account().equity, broker.positions())


def _closing(ticket: Ticket, positions: dict[str, int]) -> bool:
    return all(positions.get(o.symbol, 0) * o.quantity < 0 for o in ticket)


def _send(broker: OptionBroker, ticket: Ticket, positions: dict[str, int], today: date, fill_minute: int, n: int, dry_run: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {"orders": [asdict(o) for o in ticket], "order_id": None}
    if any(opening_blocked(o.symbol, o.quantity, positions.get(o.symbol, 0), today, fill_minute, n) for o in ticket):
        entry["error"] = "opening order in a contract expiring today after the cutoff"
        log.warning("skipped %s: %s", entry["orders"], entry["error"])
        return entry
    if dry_run:
        log.info("dry run: would send %s", entry["orders"])
        return entry
    try:
        entry["order_id"] = broker.submit(ticket)
        log.info("sent %s (order %s)", entry["orders"], entry["order_id"])
    except Exception as e:
        entry["error"] = str(e)
        log.exception("order failed: %s", entry["orders"])  # one rejected order must not stop the day
    return entry


def _append(journal: Path, record: dict[str, Any]) -> None:
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, default=str) + "\n")


def _sleep_until(at: datetime, now: Callable[[], datetime]) -> None:
    while (remaining := (at - now()).total_seconds()) > 0:
        time.sleep(min(remaining, 30))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one live options trading day on Alpaca.")
    parser.add_argument("--dry-run", action="store_true", help="decide and log orders without sending them")
    parser.add_argument("--strategy", choices=sorted(STRATEGIES), required=True)
    args = parser.parse_args(argv)

    log_dir = DataPaths().runs("options") / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.FileHandler(log_dir / f"{datetime.now(EASTERN).date().isoformat()}.log", encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    creds = AlpacaCredentials.from_env(CREDENTIALS_PREFIX)
    broker = AlpacaOptionsBroker.from_env()
    log.info("starting: %s account (options level %d), %s, strategy %s", "paper" if creds.paper else "LIVE MONEY",
             broker.options_level(), "dry run" if args.dry_run else "trading", args.strategy)
    try:
        run_options_day(AlpacaDataProvider.from_env(), AlpacaOptionsData.from_env(), broker, STRATEGIES[args.strategy], dry_run=args.dry_run)
    except Exception:
        log.exception("options trading day aborted")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
