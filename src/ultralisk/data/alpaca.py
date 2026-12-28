"""Alpaca as the data source: trading calendar, daily bars, sampled quote spreads, live prices.

Index membership comes from ETF holdings (see `holdings.py`), snapshotted daily to a local store.
Alpaca has no security type or shares outstanding, so those screens are skipped.

Free (Basic) data plan: full-market (SIP) history older than 15 minutes, and IEX-only live prices.
Credentials come from ALPACA_API_KEY / ALPACA_SECRET_KEY; ALPACA_PAPER_TRADE=false switches to live.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from ultralisk.data.holdings import fetch_index_members
from ultralisk.data.paths import DataPaths
from ultralisk.data.store import LocalStore

EASTERN = ZoneInfo("America/New_York")
SYMBOLS_PER_REQUEST = 200
# Spreads are sampled from quotes in a short window at each of these times (Eastern), then averaged.
SPREAD_SAMPLE_TIMES = tuple(time(h, m) for h in range(9, 16) for m in (15, 45))[1:]  # 09:45 .. 15:45
SPREAD_SAMPLE_WINDOW = timedelta(milliseconds=250)  # liquid names quote many times a second; we only need the last


@dataclass(frozen=True)
class AlpacaCredentials:
    api_key: str
    secret_key: str
    paper: bool

    @classmethod
    def from_env(cls, prefix: str = "ALPACA") -> "AlpacaCredentials":
        """Same variable names as Alpaca's MCP server, so one set of keys serves both. The options side
        reads ALPACA_OPTIONS_API_KEY / ALPACA_OPTIONS_SECRET_KEY / ALPACA_OPTIONS_PAPER_TRADE when set
        (a separate paper account), else falls back to these."""
        if prefix != "ALPACA" and f"{prefix}_API_KEY" not in os.environ:
            prefix = "ALPACA"
        return cls(
            api_key=os.environ[f"{prefix}_API_KEY"],
            secret_key=os.environ[f"{prefix}_SECRET_KEY"],
            paper=os.environ.get(f"{prefix}_PAPER_TRADE", "true").lower() != "false",
        )


def quoted_spread_bps(bid: float, ask: float) -> float | None:
    """Bid-ask spread in bps of the mid; None for an empty or crossed quote."""
    if bid <= 0 or ask <= bid:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 10_000


class AlpacaDataProvider:
    """Implements `DataProvider` against Alpaca. Security ids are Alpaca symbols (e.g. BRK.B)."""

    def __init__(
        self,
        trading_client: Any,
        data_client: Any,
        store: LocalStore | None = None,
        fetch_members: Callable[[], dict[str, list[str]]] = fetch_index_members,
        today: Callable[[], date] = lambda: datetime.now(EASTERN).date(),
        spread_times: tuple[time, ...] = SPREAD_SAMPLE_TIMES,
        spread_kind: str = "live_spreads",  # store kind; a different set of sample times needs its own
    ) -> None:
        self._trading = trading_client
        self._data = data_client
        self._store = store or LocalStore(DataPaths().captured)
        self._fetch_members = fetch_members
        self._today = today
        self._spread_times = spread_times
        self._spread_kind = spread_kind
        self._bars: dict[tuple[date, int], dict[str, tuple[list[float], list[float]]]] = {}

    @classmethod
    def from_env(cls) -> "AlpacaDataProvider":
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        creds = AlpacaCredentials.from_env()
        return cls(
            TradingClient(creds.api_key, creds.secret_key, paper=creds.paper),
            StockHistoricalDataClient(creds.api_key, creds.secret_key),
        )

    # --- calendar ---

    def trading_days(self, start: date, end: date) -> list[date]:
        from alpaca.trading.requests import GetCalendarRequest

        return [c.date for c in self._trading.get_calendar(GetCalendarRequest(start=start, end=end))]

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        """(open, close) in Eastern time, or None when the market is closed that day.
        Early-close days (e.g. the day after Thanksgiving) close at 13:00."""
        from alpaca.trading.requests import GetCalendarRequest

        sessions = self._trading.get_calendar(GetCalendarRequest(start=day, end=day))
        if not sessions or sessions[0].date != day:
            return None
        return sessions[0].open.replace(tzinfo=EASTERN), sessions[0].close.replace(tzinfo=EASTERN)

    def previous_trading_day(self, day: date) -> date:
        return self.trading_days(day - timedelta(days=14), day - timedelta(days=1))[-1]

    # --- universe ---

    def index_constituents(self, index: str, as_of: date) -> list[str]:
        """Members per the latest holdings snapshot on or before `as_of`. Today's snapshot is
        downloaded on first use; earlier dates only have what was saved at the time."""
        known = self._store.latest_on_or_before("holdings", as_of)
        if as_of >= self._today() and (known is None or known[0] < as_of):
            members = self._fetch_members()
            self._store.save("holdings", as_of, members)
            known = (as_of, members)
        if known is None:
            raise LookupError(f"no index holdings snapshot on or before {as_of}")
        return known[1].get(index, [])

    def symbology(self, tickers: list[str]) -> dict[str, str]:
        return {t: t for t in tickers}

    def security_type(self, security_id: str) -> str | None:
        return None

    def shares_outstanding(self, security_id: str, as_of: date) -> float | None:
        return None

    # --- history ---

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        bars = self._daily_bars(security_ids, as_of, lookback)
        return {sid: bars[sid][0] for sid in security_ids}

    def volumes(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        bars = self._daily_bars(security_ids, as_of, lookback)
        return {sid: bars[sid][1] for sid in security_ids}

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        """Daily average spreads from the local store, sampling any missing days from Alpaca."""
        days = self.trading_days(as_of - timedelta(days=lookback * 2 + 14), as_of)[-lookback:]
        daily: list[dict[str, float | None]] = []
        for day in days:
            sampled: dict[str, float | None] = self._store.load(self._spread_kind, day) or {}
            missing = [sid for sid in security_ids if sid not in sampled]
            if missing:
                measured = self._sample_spreads(missing, day)
                sampled.update({sid: measured.get(sid) for sid in missing})  # None = no valid quote that day
                self._store.save(self._spread_kind, day, sampled)
            daily.append(sampled)
        return {sid: [v for d in daily if (v := d.get(sid)) is not None] for sid in security_ids}

    def _daily_bars(
        self, security_ids: list[str], as_of: date, lookback: int
    ) -> dict[str, tuple[list[float], list[float]]]:
        """(closes, volumes) per security, split- and dividend-adjusted, fetched once per batch."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        cache = self._bars.setdefault((as_of, lookback), {})
        missing = [sid for sid in security_ids if sid not in cache]
        start = datetime.combine(as_of - timedelta(days=lookback * 2 + 14), time(), EASTERN)
        end = datetime.combine(as_of, time(23, 59), EASTERN)
        for chunk in _chunks(missing, SYMBOLS_PER_REQUEST):
            response = self._data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=start, end=end,
                adjustment=Adjustment.ALL, feed=DataFeed.SIP,
            ))
            for sid in chunk:
                bars = [b for b in response.data.get(sid, []) if b.timestamp.astimezone(EASTERN).date() <= as_of]
                bars = bars[-lookback:]
                cache[sid] = ([float(b.close) for b in bars], [float(b.volume) for b in bars])
        return cache

    def _sample_spreads(self, security_ids: list[str], day: date) -> dict[str, float]:
        """Average quoted spread per security over the day's sample times (last valid quote in
        each short window). Securities with no valid quote all day are left out."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockQuotesRequest

        samples: dict[str, list[float]] = {}
        for at in self._spread_times:
            start = datetime.combine(day, at, EASTERN)
            for chunk in _chunks(security_ids, SYMBOLS_PER_REQUEST):
                response = self._data.get_stock_quotes(StockQuotesRequest(
                    symbol_or_symbols=chunk, start=start, end=start + SPREAD_SAMPLE_WINDOW, feed=DataFeed.SIP,
                ))
                for sid, quotes in response.data.items():
                    spreads = [s for q in quotes if (s := quoted_spread_bps(q.bid_price, q.ask_price)) is not None]
                    if spreads:
                        samples.setdefault(sid, []).append(spreads[-1])
        return {sid: mean(values) for sid, values in samples.items()}

    # --- live ---

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]:
        """Last trade per security from the free IEX feed (full-market data needs the paid plan)."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest

        prices: dict[str, float] = {}
        for chunk in _chunks(security_ids, SYMBOLS_PER_REQUEST):
            snapshots = self._data.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=chunk, feed=DataFeed.IEX))
            prices.update({sid: float(s.latest_trade.price) for sid, s in snapshots.items() if s and s.latest_trade})
        return prices


    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False, raw: bool = False) -> list[list[float] | None] | None:
        """1-minute bars of `day`'s session up to `until` (default: the close), one
        [open, high, low, close, volume] per minute, None for a minute with no trade; None on a
        market holiday. Adjusted full-market (SIP) bars, which the free plan serves only when
        older than 15 minutes; `live=True` reads the IEX feed instead (real time, IEX volume only).
        `raw=True`: unadjusted prices (option strikes are in raw prices)."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        hours = self.market_hours(day)
        if hours is None:
            return None
        market_open, market_close = hours
        end = min(until, market_close) if until else market_close
        response = self._data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame.Minute, start=market_open, end=end,
            adjustment=Adjustment.RAW if raw else Adjustment.ALL, feed=DataFeed.IEX if live else DataFeed.SIP,
        ))
        rows: list[list[float] | None] = [None] * int((end - market_open).total_seconds() // 60)
        for b in response.data.get(symbol, []):
            k = int((b.timestamp.astimezone(EASTERN) - market_open).total_seconds() // 60)
            if 0 <= k < len(rows):
                rows[k] = [float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume)]
        return rows


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]
