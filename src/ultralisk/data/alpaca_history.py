"""Real historical data for backtests: Alpaca prices and quotes, plus point-in-time index
membership rebuilt from the dated change list (`membership.py`).

Everything is downloaded once into a local cache (`download`), so a backtest makes no API calls
except to sample spreads for any day that is missing:

    python -m ultralisk.backtest download --start 2021-12-01 --end 2026-12-01

Cache, under <data dir>/market/stocks (data/paths.py): daily adjusted closes and volumes per day, 5-minute bars (open and
close) per day, and spreads sampled at 3 of the live sample times. Prices are split- and
dividend-adjusted as of the download, so re-download everything when extending the range.

1-minute bars (open, high, low, close, volume) are a separate download into market/stocks/bars1, for
research on faster effects; nothing else reads them:

    python -m ultralisk.backtest download-1m --start 2016-04-01 --end 2026-12-01
"""

import csv
import gzip
import json
import time as time_module
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials, AlpacaDataProvider, _chunks
from ultralisk.data.base import DecisionPrices
from ultralisk.data.membership import IndexHistory, load_changes
from ultralisk.data.paths import DATA_DIR, DataPaths
from ultralisk.data.store import LocalStore
from ultralisk.pipeline.strategy import ADV_DAYS, LOOKBACK_DAYS

BAR_MINUTES = 5
MINUTE_BARS_DIR = "bars1"
MINUTE_ETFS = ("SPY", "QQQ")  # index ETFs in the 1-minute bars: market reference and single-asset research
# More liquid ETFs with 1-minute bars since before 2016, for testing single-asset rules beyond SPY/QQQ:
# small caps, the Dow, Treasuries, gold, developed and emerging markets, the nine original sector SPDRs.
BASKET_ETFS = ("IWM", "DIA", "TLT", "GLD", "EFA", "EEM", "XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
LEVERED_ETFS = ("TQQQ", "QLD")  # 3x and 2x daily QQQ, for Tidewater on a levered fund (trials 34-37, added 2026-12-11)
# 3 of the live sample times, so backtest costs are defined like live costs at a quarter of the download.
SPREAD_TIMES = (time(9, 45), time(12, 45), time(15, 45))
SPREAD_KIND = "spreads"
CALENDAR_START = date(2015, 1, 1)
SYMBOLS_PER_REQUEST = 200
BENCHMARK = "SPY"  # S&P 500; dividend-adjusted bars track its total return less the 0.09%/yr fund fee
RATE_LIMIT_RETRIES = 10
RATE_LIMIT_WAIT_SECONDS = 60  # Alpaca's limit is per minute
PRICE_BREAKS_FILE = "price_breaks.csv"
# A stock with fewer of its 5-minute bars than this on a day is not priced intraday that day: liquid
# names trade every 5 minutes, so a near-empty row is a gap in the vendor's data (2021-10-25).
MIN_BAR_COVERAGE = 0.5
# Alpaca's daily close is sometimes wrong while its 5-minute bars agree with an independent source
# (about 250 symbol-days, mostly March 2020; scripts/audit_prices.py): beyond this gap, the last
# 5-minute close replaces the daily close.
CLOSE_REPAIR_THRESHOLD = 0.01


def repair_closes(daily: dict[str, list[float]], bars5: dict[str, list] | None) -> dict[str, list[float]]:
    """One day's [close, volume] per symbol, with each close that differs from the last 5-minute close
    by more than CLOSE_REPAIR_THRESHOLD replaced by it (only where the stock traded most of the day)."""
    if not bars5:
        return daily
    out = dict(daily)
    for sid, (close, volume) in daily.items():
        row = bars5.get(sid)
        if not row or sum(b is not None for b in row) < MIN_BAR_COVERAGE * len(row):
            continue
        last = next(b[1] for b in reversed(row) if b)
        if abs(close / last - 1) > CLOSE_REPAIR_THRESHOLD:
            out[sid] = [last, volume]
    return out


def load_price_breaks() -> dict[str, list[date]]:
    """Days whose close-to-close return in the cache is not a real return (an unadjusted spin-off,
    share-class change or reused ticker), per symbol, sorted. See price_breaks.csv."""
    rows = [line for line in files("ultralisk.data").joinpath(PRICE_BREAKS_FILE).read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    breaks: dict[str, list[date]] = {}
    for r in csv.DictReader(rows):
        breaks.setdefault(r["symbol"], []).append(date.fromisoformat(r["date"]))
    return {sym: sorted(days) for sym, days in breaks.items()}


class AlpacaHistoryProvider:
    """Implements `BacktestDataProvider` from the local cache. Security ids are Alpaca symbols."""

    def __init__(
        self,
        trading_client: Any,
        data_client: Any,
        index_history: IndexHistory,
        root: Path = DATA_DIR,
        log: Callable[[str], None] = print,
        price_breaks: dict[str, list[date]] | None = None,
    ) -> None:
        self._trading = trading_client
        # A break makes the stock a new security from that day: its history restarts there, and a
        # holding is not priced intraday on the break day, so it is sold at the last close before it.
        self._breaks = price_breaks or {}
        self._data = data_client
        self._index = index_history
        self._cache = DataPaths(root).stock_market
        self._spreads = LocalStore(self._cache)
        # Reused for its spread sampling only, at the history sample times.
        self._sampler = AlpacaDataProvider(trading_client, data_client, self._spreads, spread_times=SPREAD_TIMES, spread_kind=SPREAD_KIND)
        self._log = log
        self._sessions: dict[date, tuple[datetime, datetime]] = {}
        self._days: list[date] = []
        self._daily: dict[date, dict[str, list[float]]] = {}
        self._minutes: dict[date, dict[str, list]] = {}

    @classmethod
    def from_env(cls, root: Path = DATA_DIR) -> "AlpacaHistoryProvider":
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        creds = AlpacaCredentials.from_env()
        fetched, changes = load_changes()
        snapshot = LocalStore(DataPaths(root).captured).latest_on_or_before("holdings", fetched)
        if snapshot is None:
            raise LookupError(f"no index holdings snapshot on or before {fetched} (when the change list was fetched)")
        return cls(
            TradingClient(creds.api_key, creds.secret_key, paper=creds.paper),
            StockHistoricalDataClient(creds.api_key, creds.secret_key),
            IndexHistory(snapshot[1], snapshot[0], changes),
            root,
            price_breaks=load_price_breaks(),
        )

    # --- calendar ---

    def _calendar(self) -> list[date]:
        if not self._days:
            from alpaca.trading.requests import GetCalendarRequest

            today = datetime.now(EASTERN).date()
            for s in self._trading.get_calendar(GetCalendarRequest(start=CALENDAR_START, end=today)):
                self._sessions[s.date] = (s.open.replace(tzinfo=EASTERN), s.close.replace(tzinfo=EASTERN))
            self._days = sorted(self._sessions)
        return self._days

    def trading_days(self, start: date, end: date) -> list[date]:
        days = self._calendar()
        return days[bisect_left(days, start):bisect_right(days, end)]

    def previous_trading_day(self, day: date) -> date:
        days = self._calendar()
        return days[bisect_left(days, day) - 1]

    # --- universe ---

    def index_constituents(self, index: str, as_of: date) -> list[str]:
        return self._index.members(index, as_of)

    def symbology(self, tickers: list[str]) -> dict[str, str]:
        return {t: t for t in tickers}

    def security_type(self, security_id: str) -> str | None:
        return None

    def shares_outstanding(self, security_id: str, as_of: date) -> float | None:
        return None

    # --- history ---

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return self._daily_window(security_ids, as_of, lookback, 0)

    def volumes(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return self._daily_window(security_ids, as_of, lookback, 1)

    def _daily_window(self, security_ids: list[str], as_of: date, lookback: int, field: int) -> dict[str, list[float]]:
        """The last `lookback` bars on or before `as_of`, searched over the same calendar window
        as the live provider, so a stock with gaps or a short history gets fewer values."""
        days = self.trading_days(as_of - timedelta(days=lookback * 2 + 14), as_of)
        bars = [self._daily_bars(d) for d in days]
        out: dict[str, list[float]] = {}
        for sid in security_ids:
            since = max((b for b in self._breaks.get(sid, []) if b <= as_of), default=date.min)
            values = [b[sid][field] for d, b in zip(days, bars) if sid in b and d >= since]
            out[sid] = values[-lookback:]
        return out

    def _daily_bars(self, day: date) -> dict[str, list[float]]:
        if day not in self._daily:
            loaded = _load(self._cache / "daily" / f"{day.isoformat()}.json.gz")
            if loaded is None:
                raise LookupError(f"no cached daily bars for {day}; run the download first")
            self._daily[day] = repair_closes(loaded, _load(self._cache / "bars5" / f"{day.isoformat()}.json.gz"))
        return self._daily[day]

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        """Daily average spreads at the history sample times; days missing from the cache are
        sampled now (slow)."""
        daily = []
        for day in self.trading_days(as_of - timedelta(days=lookback * 2 + 14), as_of)[-lookback:]:
            sampled: dict[str, float | None] = self._spreads.load(SPREAD_KIND, day) or {}
            missing = [sid for sid in security_ids if sid not in sampled]
            if missing:
                measured = self._sampler._sample_spreads(missing, day)
                sampled.update({sid: measured.get(sid) for sid in missing})
                self._spreads.save(SPREAD_KIND, day, sampled)
            daily.append(sampled)
        return {sid: [v for d in daily if (v := d.get(sid)) is not None] for sid in security_ids}

    # --- intraday ---

    def decision_prices(self, security_ids: list[str], day: date, interval_minutes: int) -> list[DecisionPrices]:
        """Decide on the close of the 5-minute bar ending at each decision time (the last trade
        before it); fill at the open of the next bar (the first trade after it)."""
        self._calendar()
        market_open, market_close = self._sessions[day]
        bars = _load(self._cache / "bars5" / f"{day.isoformat()}.json.gz")
        if bars is None:
            raise LookupError(f"no cached 5-minute bars for {day}; run the download first")
        session_minutes = int((market_close - market_open).total_seconds() // 60)
        out: list[DecisionPrices] = []
        for minute in range(interval_minutes, session_minutes - BAR_MINUTES + 1, interval_minutes):
            k = minute // BAR_MINUTES  # bars [0, k) ended by the decision time
            decide: dict[str, float] = {}
            fill: dict[str, float] = {}
            for sid in security_ids:
                row = bars.get(sid)
                if not row or day in self._breaks.get(sid, []) or sum(b is not None for b in row) < MIN_BAR_COVERAGE * len(row):
                    continue
                before = next((b[1] for b in reversed(row[:k]) if b), None)
                after = next((b[0] for b in row[k:] if b), None)
                if before is not None:
                    decide[sid] = before
                if after is not None:
                    fill[sid] = after
            out.append(DecisionPrices(at=market_open + timedelta(minutes=minute), decide=decide, fill=fill))
        return out

    def minute_rows(self, symbol: str, day: date) -> list[list[float] | None] | None:
        """One session of cached 1-minute bars for `symbol`: [open, high, low, close, volume] per
        minute, None for a minute with no trade; None if the day or symbol isn't cached."""
        if day not in self._minutes:
            self._minutes = {day: _load(self._cache / MINUTE_BARS_DIR / f"{day.isoformat()}.json.gz") or {}}  # one day kept: ~1.6 MB each
        return self._minutes[day].get(symbol)

    # --- download ---

    def download(self, start: date, end: date, workers: int = 4) -> None:
        """Fill the cache for backtests from `start` to `end`: daily bars from LOOKBACK_DAYS of
        history before `start`, spreads from ADV_DAYS before, 5-minute bars for the period.
        Resumable: days already cached are skipped."""
        days = self.trading_days(start, end)
        spread_days = self.trading_days(start - timedelta(days=ADV_DAYS * 2 + 14), end)[-(len(days) + ADV_DAYS):]
        members = {d: {s for index in ("SPX", "NDX") for s in self.index_constituents(index, d)} for d in spread_days}
        symbols = sorted(set().union(*(members[d] for d in days)))
        self._log(f"{len(symbols)} symbols were SPX or NDX members between {days[0]} and {days[-1]} ({len(days)} days)")

        # Per-day symbol sets, so a long range doesn't fetch every symbol on every day. A day's bars
        # cover its members and the previous day's (a stock leaving the index is sold on its first
        # day out). A day's spreads cover anyone who is a member within the ADV_DAYS window that
        # reads that day, or the day before (exit costs).
        position = {d: i for i, d in enumerate(spread_days)}

        def bar_symbols(d: date) -> list[str]:
            return sorted(members[d] | members[spread_days[position[d] - 1]])

        def spread_symbols(d: date) -> list[str]:
            i = position[d]
            return sorted(set().union(*(members[x] for x in spread_days[max(i - 1, 0):i + ADV_DAYS + 2])))

        # The pre-market run reads LOOKBACK_DAYS bars up to the previous close, searching back
        # LOOKBACK_DAYS * 2 + 14 calendar days (see _daily_window).
        first_close = self.previous_trading_day(days[0])
        history_days = self.trading_days(first_close - timedelta(days=LOOKBACK_DAYS * 2 + 14), end)
        self._download_daily([*symbols, BENCHMARK], history_days)

        bar_days = [d for d in days if not (self._cache / "bars5" / f"{d.isoformat()}.json.gz").exists()]
        self._log(f"5-minute bars: {len(bar_days)} days to download")
        self._parallel(bar_days, lambda d: self._download_bars5(bar_symbols(d), d), "5-minute bars", workers)

        todo = [d for d in spread_days if set(spread_symbols(d)) - set(self._spreads.load(SPREAD_KIND, d) or {})]
        self._log(f"spreads: {len(todo)} days to sample")
        self._parallel(todo, lambda d: self.spreads(spread_symbols(d), d, 1), "spreads", workers)

    def download_minute_bars(self, start: date, end: date, workers: int = 4) -> None:
        """Fill market/stocks/bars1 with 1-minute bars from `start` to `end`, for the same symbols per day
        as the 5-minute bars (that day's and the previous day's members) plus MINUTE_ETFS,
        BASKET_ETFS and LEVERED_ETFS, then sample the ETFs' spreads (members' spreads come from `download`) into the
        spread history. Independent of `download`; resumable: a cached day is only topped up with any
        ETF it lacks (files from before BASKET_ETFS existed)."""
        etfs = (*MINUTE_ETFS, *BASKET_ETFS, *LEVERED_ETFS)
        days = self.trading_days(start, end)
        before = self.trading_days(days[0] - timedelta(days=10), days[-1])
        previous = {d: before[i - 1] for i, d in enumerate(before) if i > 0}
        members = {d: {s for index in ("SPX", "NDX") for s in self.index_constituents(index, d)} for d in before}
        new = [d for d in days if not (self._cache / MINUTE_BARS_DIR / f"{d.isoformat()}.json.gz").exists()]
        self._log(f"1-minute bars: {len(new)} of {len(days)} days to download")
        self._parallel(
            new, lambda d: self._download_minute_bars(sorted(members[d] | members[previous[d]] | set(etfs)), d), "1-minute bars", workers
        )
        self._log("1-minute bars: checking cached days for missing ETFs")
        self._parallel([d for d in days if d not in new], lambda d: self._add_minute_bars(list(etfs), d), "1-minute ETF top-up", workers)
        etf_days = [d for d in days if set(etfs) - set(self._spreads.load(SPREAD_KIND, d) or {})]
        self._log(f"ETF spreads: {len(etf_days)} days to sample")
        self._parallel(etf_days, lambda d: self.spreads(list(etfs), d, 1), "ETF spreads", workers)

    def download_etfs(self, start: date, end: date, workers: int = 4) -> None:
        """Top up the cache with the ETFs only (MINUTE_ETFS, BASKET_ETFS, LEVERED_ETFS, BENCHMARK) from `start` to
        `end`: daily bars merged into each day's file, 1-minute bars and spreads. For days after the index change
        list was fetched, where member stocks can't be downloaded (`download`/`download-1m` refuse them).
        Resumable: a day already holding a symbol isn't fetched again."""
        etfs = sorted({*MINUTE_ETFS, *BASKET_ETFS, *LEVERED_ETFS, BENCHMARK})
        days = self.trading_days(start, end)
        if not days:
            return
        self._log(f"ETFs: {days[0]} .. {days[-1]} ({len(days)} days)")
        self._download_daily_merge(etfs, days)
        self._parallel(days, lambda d: self._add_minute_bars(etfs, d), "ETF 1-minute bars", workers)
        todo = [d for d in days if set(etfs) - set(self._spreads.load(SPREAD_KIND, d) or {})]
        self._parallel(todo, lambda d: self.spreads(etfs, d, 1), "ETF spreads", workers)

    def _download_daily_merge(self, symbols: list[str], days: list[date]) -> None:
        """Daily bars for `symbols` over `days`, added to whatever each day's file already holds."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        response = self._data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbols, timeframe=TimeFrame.Day,
            start=datetime.combine(days[0], time(), EASTERN),
            # the free plan refuses SIP data under 15 minutes old
            end=min(datetime.combine(days[-1], time(23, 59), EASTERN), datetime.now(EASTERN) - timedelta(minutes=16)),
            adjustment=Adjustment.ALL, feed=DataFeed.SIP,
        ))
        by_day: dict[date, dict[str, list[float]]] = {d: {} for d in days}
        for sid, bars in response.data.items():
            for b in bars:
                if (d := b.timestamp.astimezone(EASTERN).date()) in by_day:
                    by_day[d][sid] = [float(b.close), float(b.volume)]
        for d, bars_on_day in by_day.items():
            path = self._cache / "daily" / f"{d.isoformat()}.json.gz"
            _save(path, (_load(path) or {}) | bars_on_day)
        self._daily.clear()

    def _add_minute_bars(self, symbols: list[str], day: date) -> None:
        """Add to a cached day's 1-minute bars any of `symbols` it lacks."""
        path = self._cache / MINUTE_BARS_DIR / f"{day.isoformat()}.json.gz"
        rows = _load(path) or {}
        if missing := [s for s in symbols if s not in rows]:
            rows |= {s: [] for s in missing} | self._fetch_minute_bars(missing, day)  # [] = no trades that day, don't ask again
            _save(path, rows)

    def _download_minute_bars(self, symbols: list[str], day: date) -> None:
        _save(self._cache / MINUTE_BARS_DIR / f"{day.isoformat()}.json.gz", self._fetch_minute_bars(symbols, day))

    def _fetch_minute_bars(self, symbols: list[str], day: date) -> dict[str, list[list[float] | None]]:
        """One day of 1-minute bars: per symbol, one [open, high, low, close, volume] per minute of
        the session, None for a minute with no trade."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        market_open, market_close = self._sessions[day]
        n = int((market_close - market_open).total_seconds() // 60)
        rows: dict[str, list[list[float] | None]] = {}
        for chunk in _chunks(symbols, SYMBOLS_PER_REQUEST):
            response = self._data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame.Minute,
                start=market_open, end=market_close, adjustment=Adjustment.ALL, feed=DataFeed.SIP,
            ))
            for sid, bars in response.data.items():
                row: list[list[float] | None] = [None] * n
                for b in bars:
                    k = int((b.timestamp.astimezone(EASTERN) - market_open).total_seconds() // 60)
                    if 0 <= k < n:
                        row[k] = [round(float(b.open), 4), round(float(b.high), 4), round(float(b.low), 4), round(float(b.close), 4), float(b.volume)]
                rows[sid] = row
        return rows

    def _download_daily(self, symbols: list[str], days: list[date]) -> None:
        missing = [d for d in days if not (self._cache / "daily" / f"{d.isoformat()}.json.gz").exists()]
        last = _load(self._cache / "daily" / f"{days[-1].isoformat()}.json.gz")
        if not missing and last is not None and BENCHMARK in last:  # caches from before the benchmark lack it
            return
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        self._log(f"daily bars: {days[0]} .. {days[-1]}")
        by_day: dict[date, dict[str, list[float]]] = {d: {} for d in days}
        for chunk in _chunks(symbols, SYMBOLS_PER_REQUEST):
            response = self._data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame.Day,
                start=datetime.combine(days[0], time(), EASTERN), end=datetime.combine(days[-1], time(23, 59), EASTERN),
                adjustment=Adjustment.ALL, feed=DataFeed.SIP,
            ))
            for sid, bars in response.data.items():
                for b in bars:
                    d = b.timestamp.astimezone(EASTERN).date()
                    if d in by_day:
                        by_day[d][sid] = [float(b.close), float(b.volume)]
        for d, bars_on_day in by_day.items():  # every day is rewritten: adjustments are as of this download
            _save(self._cache / "daily" / f"{d.isoformat()}.json.gz", bars_on_day)
        self._daily.clear()

    def _download_bars5(self, symbols: list[str], day: date) -> None:
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        market_open, market_close = self._sessions[day]
        n = int((market_close - market_open).total_seconds() // 60) // BAR_MINUTES
        rows: dict[str, list[list[float] | None]] = {}
        for chunk in _chunks(symbols, SYMBOLS_PER_REQUEST):
            response = self._data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame(BAR_MINUTES, TimeFrameUnit.Minute),
                start=market_open, end=market_close, adjustment=Adjustment.ALL, feed=DataFeed.SIP,
            ))
            for sid, bars in response.data.items():
                row: list[list[float] | None] = [None] * n
                for b in bars:
                    k = int((b.timestamp.astimezone(EASTERN) - market_open).total_seconds() // 60) // BAR_MINUTES
                    if 0 <= k < n:
                        row[k] = [round(float(b.open), 4), round(float(b.close), 4)]
                rows[sid] = row
        _save(self._cache / "bars5" / f"{day.isoformat()}.json.gz", rows)

    def _parallel(self, days: list[date], work: Callable[[date], Any], label: str, workers: int) -> None:
        self._calendar()

        def patient(day: date) -> Any:
            """Alpaca's client retries a rate limit only briefly; wait longer before giving up."""
            for attempt in range(RATE_LIMIT_RETRIES):
                try:
                    return work(day)
                except Exception as e:
                    if "too many requests" not in str(e).lower() or attempt == RATE_LIMIT_RETRIES - 1:
                        raise
                    self._log(f"{label}: rate limited on {day}, waiting {RATE_LIMIT_WAIT_SECONDS}s")
                    time_module.sleep(RATE_LIMIT_WAIT_SECONDS)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for i, _ in enumerate(pool.map(patient, days), 1):
                if i % 20 == 0 or i == len(days):
                    self._log(f"{label}: {i}/{len(days)} days")


def _load(path: Path) -> Any | None:
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(value, f)
    tmp.replace(path)  # complete files only, so an interrupted download resumes cleanly
