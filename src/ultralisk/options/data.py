"""Historical option data from Alpaca, cached locally for backtests.

One file per underlying and trading day: <data dir>/market/options/<UNDERLYING>/<day>.json.gz with
  "underlying": the ETF's 1-minute rows, RAW prices (not dividend-adjusted like the stock cache:
                strikes are in raw prices), [open, high, low, close, volume] or None per minute;
  "chain":      {expiry: {"call": [strikes], "put": [strikes]}} for expiries within `max_dte`
                calendar days, strikes within `band` of the day's open (whole and half dollars only:
                odd adjusted strikes such as 414.78 trade thinly);
  "bars":       {OCC symbol: [[minute, open, high, low, close, volume, vwap], ...]} for those contracts,
                minutes with a trade only.
Alpaca's option history starts in February 2024; the free plan has trades and bars but no quote
history, so backtests price fills from bars plus an assumed spread.
"""

import gzip
import json
import time as clock
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials
from ultralisk.data.paths import DATA_DIR, DataPaths
from ultralisk.options.contracts import Contract

OPTIONS_START = date(2024, 2, 1)  # Alpaca's option history (2024-02-02 has no option bars)
UNDERLYINGS = ("SPY", "QQQ")
MAX_DTE, BAND = 7, 0.04
SYMBOLS_PER_REQUEST = 100
RATE_LIMIT_RETRIES, RATE_LIMIT_WAIT_SECONDS = 10, 60

OptionBar = list[float]  # [minute, open, high, low, close, volume, vwap]


@dataclass
class OptionDay:
    """One underlying's cached session."""

    underlying: list[list[float] | None]
    chain: dict[date, dict[str, list[float]]]
    bars: dict[str, dict[int, OptionBar]] = field(default_factory=dict)  # symbol -> minute -> bar

    def contracts(self, underlying: str) -> list[Contract]:
        return [Contract(underlying, e, kind, k) for e, sides in self.chain.items() for kind, ks in sides.items() for k in ks]


class OptionHistory:
    """Reads (and downloads) the option cache."""

    def __init__(self, trading_client: Any = None, stock_client: Any = None, option_client: Any = None,
                 root: Path = DATA_DIR, log: Callable[[str], None] = print) -> None:
        self._trading, self._stocks, self._options = trading_client, stock_client, option_client
        self._root = DataPaths(root).option_market
        self._log = log
        self._days: dict[tuple[str, date], OptionDay | None] = {}

    @classmethod
    def from_env(cls, root: Path = DATA_DIR) -> "OptionHistory":
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.historical.option import OptionHistoricalDataClient
        from alpaca.trading.client import TradingClient

        c = AlpacaCredentials.from_env()
        return cls(TradingClient(c.api_key, c.secret_key, paper=True), StockHistoricalDataClient(c.api_key, c.secret_key),
                   OptionHistoricalDataClient(c.api_key, c.secret_key), root)

    def path(self, underlying: str, day: date) -> Path:
        return self._root / underlying / f"{day.isoformat()}.json.gz"

    def day(self, underlying: str, day: date) -> OptionDay | None:
        """The cached session, or None if it wasn't downloaded. Keeps the last few days in memory."""
        key = (underlying, day)
        if key not in self._days:
            if len(self._days) > 8:
                self._days.clear()
            p = self.path(underlying, day)
            raw = json.loads(gzip.decompress(p.read_bytes())) if p.exists() else None
            self._days[key] = None if raw is None else OptionDay(
                raw["underlying"],
                {date.fromisoformat(e): sides for e, sides in raw["chain"].items()},
                {s: {int(b[0]): b for b in bars} for s, bars in raw["bars"].items()},
            )
        return self._days[key]

    # --- download ---

    def download(self, days: list[tuple[date, datetime, datetime]], underlyings: tuple[str, ...] = UNDERLYINGS,
                 max_dte: int = MAX_DTE, band: float = BAND, workers: int = 4) -> None:
        """Fill the cache for (day, open, close) sessions; resumable (cached days are skipped)."""
        todo = [(u, d, o, c) for d, o, c in days for u in underlyings if d >= OPTIONS_START and not self.path(u, d).exists()]
        self._log(f"options: {len(todo)} underlying-days to download")
        done = 0

        def work(item: tuple[str, date, datetime, datetime]) -> None:
            nonlocal done
            for attempt in range(RATE_LIMIT_RETRIES):
                try:
                    self._download_day(*item, max_dte, band)
                    break
                except Exception as e:  # rate limits arrive as generic API errors
                    if "429" not in str(e) and "too many" not in str(e).lower() or attempt == RATE_LIMIT_RETRIES - 1:
                        raise
                    clock.sleep(RATE_LIMIT_WAIT_SECONDS)
            done += 1
            if done % 20 == 0:
                self._log(f"  {done}/{len(todo)} ({item[0]} {item[1]})")

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(work, todo))

    def _download_day(self, underlying: str, day: date, market_open: datetime, market_close: datetime, max_dte: int, band: float) -> None:
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import OptionBarsRequest, StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        from alpaca.trading.enums import AssetStatus
        from alpaca.trading.requests import GetOptionContractsRequest

        n = int((market_close - market_open).total_seconds() // 60)
        response = self._stocks.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=underlying, timeframe=TimeFrame.Minute, start=market_open, end=market_close,
            adjustment=Adjustment.RAW, feed=DataFeed.SIP,
        ))
        rows: list[list[float] | None] = [None] * n
        for b in response.data.get(underlying, []):
            k = int((b.timestamp.astimezone(EASTERN) - market_open).total_seconds() // 60)
            if 0 <= k < n:
                rows[k] = [float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume)]
        first = next((r[0] for r in rows if r), None)
        if first is None:
            raise LookupError(f"no {underlying} bars on {day}")

        chain: dict[str, dict[str, list[float]]] = {}
        for status in (AssetStatus.INACTIVE, AssetStatus.ACTIVE):
            token = None
            while True:
                r = self._trading.get_option_contracts(GetOptionContractsRequest(
                    underlying_symbols=[underlying], status=status, expiration_date_gte=day,
                    expiration_date_lte=day + timedelta(days=max_dte), strike_price_gte=str(first * (1 - band)),
                    strike_price_lte=str(first * (1 + band)), limit=10000, page_token=token,
                ))
                for c in r.option_contracts or []:
                    strike = float(c.strike_price)
                    if c.root_symbol == underlying and strike * 2 == int(strike * 2):
                        sides = chain.setdefault(c.expiration_date.isoformat(), {"call": [], "put": []})
                        sides[c.type.value].append(strike)
                token = r.next_page_token
                if not token:
                    break
        chain = {e: {kind: sorted(set(ks)) for kind, ks in sides.items()} for e, sides in sorted(chain.items())}
        symbols = [Contract(underlying, date.fromisoformat(e), kind, k).symbol for e, sides in chain.items() for kind, ks in sides.items() for k in ks]

        bars: dict[str, list[list[float]]] = {}
        for i in range(0, len(symbols), SYMBOLS_PER_REQUEST):
            chunk = symbols[i:i + SYMBOLS_PER_REQUEST]
            r = self._options.get_option_bars(OptionBarsRequest(symbol_or_symbols=chunk, timeframe=TimeFrame.Minute, start=market_open, end=market_close))
            for sym, bs in r.data.items():
                bars[sym] = [[int((b.timestamp.astimezone(EASTERN) - market_open).total_seconds() // 60), float(b.open), float(b.high),
                              float(b.low), float(b.close), float(b.volume), float(b.vwap or b.close)] for b in bs]
        p = self.path(underlying, day)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(json.dumps({"underlying": rows, "chain": chain, "bars": bars}).encode()))
        tmp.replace(p)  # complete files only, so an interrupted download resumes cleanly
