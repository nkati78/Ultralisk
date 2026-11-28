import math
import random
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ultralisk.core.events import MarketEvent

HISTORY_END = date(2030, 12, 31)
MARKET_OPEN = time(9, 30)
BAR_MINUTES = 5
BARS_PER_DAY = 78  # 09:35 .. 16:00
DAILY_VOL = 0.02


@dataclass(frozen=True)
class DummySecurity:
    ticker: str
    security_id: str
    listed: date
    delisted: date | None = None


DEFAULT_SECURITIES: tuple[DummySecurity, ...] = (
    DummySecurity("AAA", "SEC0001", date(2020, 1, 1)),
    DummySecurity("BBB", "SEC0002", date(2020, 1, 1)),
    DummySecurity("CCC", "SEC0003", date(2020, 1, 1)),
    DummySecurity("DDD", "SEC0004", date(2020, 1, 1)),
    DummySecurity("EEE", "SEC0005", date(2020, 1, 1)),
    DummySecurity("FFF", "SEC0006", date(2020, 1, 1)),
    DummySecurity("GGG", "SEC0007", date(2020, 1, 1), delisted=date(2024, 6, 30)),
    DummySecurity("HHH", "SEC0008", date(2023, 1, 1)),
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

    def trading_days(self, start: date, end: date) -> list[date]:
        days = (start + timedelta(days=i) for i in range((end - start).days + 1))
        return [d for d in days if d.weekday() < 5]

    def previous_trading_day(self, day: date) -> date:
        prev = day - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        return prev

    def constituents(self, as_of: date) -> list[str]:
        return [
            s.ticker
            for s in self._securities
            if s.listed <= as_of and (s.delisted is None or as_of < s.delisted)
        ]

    def symbology(self, tickers: list[str]) -> dict[str, str]:
        by_ticker = {s.ticker: s.security_id for s in self._securities}
        return {t: by_ticker[t] for t in tickers}

    def price_history(self, security_id: str, as_of: date, lookback: int) -> list[float]:
        """Daily closes on trading days up to and including `as_of`."""
        dates, prices = self._path(security_id)
        end = bisect_right(dates, as_of)
        return prices[max(0, end - lookback):end]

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
            price = 100.0
            for _ in dates:
                price *= 1 + rng.gauss(0.0003, DAILY_VOL)
                prices.append(price)
            self._paths[security_id] = (dates, prices)
        return self._paths[security_id]
