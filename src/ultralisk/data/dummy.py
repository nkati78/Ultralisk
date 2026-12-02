import math
import random
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ultralisk.core.events import MarketEvent
from ultralisk.data.base import DecisionPrices

HISTORY_END = date(2030, 12, 31)
MARKET_OPEN = time(9, 30)
BAR_MINUTES = 5
BARS_PER_DAY = 78  # 09:35 .. 16:00
DAILY_VOL = 0.02


@dataclass(frozen=True)
class IndexMembership:
    index: str  # "SPX" (S&P 500) or "NDX" (Nasdaq-100, tracked by QQQ)
    start: date
    end: date | None = None  # first day no longer a member


SPX = (IndexMembership("SPX", date(2020, 1, 1)),)
SPX_NDX = (IndexMembership("SPX", date(2020, 1, 1)), IndexMembership("NDX", date(2020, 1, 1)))
NDX = (IndexMembership("NDX", date(2020, 1, 1)),)


@dataclass(frozen=True)
class DummySecurity:
    ticker: str
    security_id: str
    listed: date
    delisted: date | None = None
    security_type: str = "common"
    start_price: float = 100.0
    avg_volume: float = 3_000_000.0  # shares per day
    avg_spread_bps: float = 2.0  # quoted bid-ask spread, in bps of the mid price
    shares_outstanding: float = 100_000_000.0
    indexes: tuple[IndexMembership, ...] = SPX


# III-LLL and S28 are index members here only so each universe screen has something to exclude.
DEFAULT_SECURITIES: tuple[DummySecurity, ...] = (
    DummySecurity("AAA", "SEC0001", date(2020, 1, 1), indexes=SPX_NDX),
    DummySecurity("BBB", "SEC0002", date(2020, 1, 1), indexes=SPX_NDX),
    DummySecurity("CCC", "SEC0003", date(2020, 1, 1), indexes=SPX_NDX),
    DummySecurity("DDD", "SEC0004", date(2020, 1, 1)),
    DummySecurity("EEE", "SEC0005", date(2020, 1, 1)),
    DummySecurity("FFF", "SEC0006", date(2020, 1, 1)),
    DummySecurity("GGG", "SEC0007", date(2020, 1, 1), delisted=date(2024, 6, 30)),
    DummySecurity("HHH", "SEC0008", date(2023, 1, 1), indexes=(IndexMembership("SPX", date(2023, 1, 1)),)),
    DummySecurity("III", "SEC0009", date(2020, 1, 1), security_type="etf"),
    DummySecurity("JJJ", "SEC0010", date(2020, 1, 1), start_price=2.0, avg_volume=20_000_000.0),
    DummySecurity("KKK", "SEC0011", date(2020, 1, 1), avg_volume=20_000.0),
    DummySecurity("LLL", "SEC0012", date(2020, 1, 1), avg_volume=2_000_000.0, shares_outstanding=5_000_000.0),
    *(DummySecurity(f"S{i:02d}", f"SEC{i:04d}", date(2020, 1, 1)) for i in range(13, 28)),
    DummySecurity("S28", "SEC0028", date(2020, 1, 1), avg_spread_bps=12.0),
    DummySecurity("S29", "SEC0029", date(2020, 1, 1), indexes=NDX),
    DummySecurity("S30", "SEC0030", date(2020, 1, 1), indexes=NDX),
    DummySecurity("S31", "SEC0031", date(2020, 1, 1), indexes=()),  # in neither index
    DummySecurity("S32", "SEC0032", date(2020, 1, 1), indexes=(IndexMembership("SPX", date(2020, 1, 1), date(2025, 1, 2)),)),
)


class DummyDataProvider:
    """Deterministic synthetic stand-in for real universe, symbology, and market data vendors.

    Trading days are weekdays. Daily closes are a seeded random walk per security; intraday
    5-minute bars are a seeded path from the previous close to that day's close. Nothing
    depends on the date data is requested for, so all data is point-in-time safe.
    """

    def __init__(self, securities: tuple[DummySecurity, ...] = DEFAULT_SECURITIES, seed: int = 0) -> None:
        self._securities = securities
        self._by_id = {s.security_id: s for s in securities}
        self._seed = seed
        self._paths: dict[str, tuple[list[date], list[float]]] = {}
        self._noise: dict[tuple[str, str], list[float]] = {}

    def trading_days(self, start: date, end: date) -> list[date]:
        days = (start + timedelta(days=i) for i in range((end - start).days + 1))
        return [d for d in days if d.weekday() < 5]

    def previous_trading_day(self, day: date) -> date:
        prev = day - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        return prev

    def index_constituents(self, index: str, as_of: date) -> list[str]:
        """Tickers that were members of `index` on `as_of` (point-in-time, including names
        later removed or delisted)."""
        return [
            s.ticker
            for s in self._securities
            if s.listed <= as_of
            and (s.delisted is None or as_of < s.delisted)
            and any(m.index == index and m.start <= as_of and (m.end is None or as_of < m.end) for m in s.indexes)
        ]

    def symbology(self, tickers: list[str]) -> dict[str, str]:
        by_ticker = {s.ticker: s.security_id for s in self._securities}
        return {t: by_ticker[t] for t in tickers}

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {sid: self._window(sid, self._path(sid)[1], as_of, lookback) for sid in security_ids}

    def volumes(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {
            sid: self._window(sid, self._noisy_series(sid, "volume", self._by_id[sid].avg_volume), as_of, lookback)
            for sid in security_ids
        }

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {
            sid: self._window(sid, self._noisy_series(sid, "spread", self._by_id[sid].avg_spread_bps), as_of, lookback)
            for sid in security_ids
        }

    def _window(self, security_id: str, series: list[float], as_of: date, lookback: int) -> list[float]:
        """The last `lookback` values of a per-trading-day series, up to and including `as_of`."""
        dates, _ = self._path(security_id)
        end = bisect_right(dates, as_of)
        return series[max(0, end - lookback):end]

    def security_type(self, security_id: str) -> str:
        return self._by_id[security_id].security_type

    def shares_outstanding(self, security_id: str, as_of: date) -> float:
        return self._by_id[security_id].shares_outstanding

    def decision_prices(self, security_ids: list[str], day: date, interval_minutes: int) -> list[DecisionPrices]:
        """Decide on the bar at each decision time, fill at the next bar (5 minutes later)."""
        bars = {}
        for sid in security_ids:
            try:
                bars[sid] = self.intraday_bars(sid, day)
            except ValueError:
                continue  # not trading that day
        out: list[DecisionPrices] = []
        for minute in range(interval_minutes, BAR_MINUTES * (BARS_PER_DAY - 1) + 1, interval_minutes):
            k = minute // BAR_MINUTES - 1  # the bar ending at the decision time
            out.append(DecisionPrices(
                at=datetime.combine(day, MARKET_OPEN) + timedelta(minutes=minute),
                decide={sid: b[k].price for sid, b in bars.items()},
                fill={sid: b[k + 1].price for sid, b in bars.items()},
            ))
        return out

    def intraday_bars(self, security_id: str, day: date) -> list[MarketEvent]:
        dates, prices = self._path(security_id)
        i = bisect_right(dates, day) - 1
        if i < 0 or dates[i] != day:
            raise ValueError(f"{security_id} did not trade on {day}")
        prev_close = prices[i - 1] if i > 0 else 100.0
        log_move_to_close = math.log(prices[i] / prev_close)

        rng = random.Random(f"{self._seed}:{security_id}:{day.isoformat()}")
        walk = [0.0]
        for _ in range(BARS_PER_DAY):
            walk.append(walk[-1] + rng.gauss(0.0, DAILY_VOL / math.sqrt(BARS_PER_DAY)))

        bars: list[MarketEvent] = []
        for k in range(1, BARS_PER_DAY + 1):
            frac = k / BARS_PER_DAY
            log_move = walk[k] - frac * walk[-1] + frac * log_move_to_close  # pinned to the close
            bars.append(MarketEvent(
                symbol=security_id,
                timestamp=datetime.combine(day, MARKET_OPEN) + timedelta(minutes=BAR_MINUTES * k),
                price=prev_close * math.exp(log_move),
            ))
        return bars

    def _path(self, security_id: str) -> tuple[list[date], list[float]]:
        if security_id not in self._paths:
            security = self._by_id[security_id]
            rng = random.Random(f"{self._seed}:{security_id}")
            dates = self.trading_days(security.listed, security.delisted or HISTORY_END)
            prices: list[float] = []
            price = security.start_price
            for _ in dates:
                price *= 1 + rng.gauss(0.0003, DAILY_VOL)
                prices.append(price)
            self._paths[security_id] = (dates, prices)
        return self._paths[security_id]

    def _noisy_series(self, security_id: str, name: str, level: float) -> list[float]:
        """One value per trading day: `level` with seeded lognormal noise."""
        key = (security_id, name)
        if key not in self._noise:
            rng = random.Random(f"{self._seed}:{security_id}:{name}")
            dates, _ = self._path(security_id)
            self._noise[key] = [level * math.exp(rng.gauss(0.0, 0.3)) for _ in dates]
        return self._noise[key]
