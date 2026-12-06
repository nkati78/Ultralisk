from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol


class DataProvider(Protocol):
    """What the pre-market pipeline needs from a data source. All data is point-in-time:
    nothing returned for `as_of` may depend on information from after it.

    History methods are batched (many securities per call) because real APIs are rate-limited.
    """

    def trading_days(self, start: date, end: date) -> list[date]: ...

    def previous_trading_day(self, day: date) -> date: ...

    def index_constituents(self, index: str, as_of: date) -> list[str]:
        """Tickers that were members of `index` on `as_of`."""
        ...

    def symbology(self, tickers: list[str]) -> dict[str, str]:
        """Ticker -> permanent security id."""
        ...

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        """Daily closes on trading days up to and including `as_of`, oldest first."""
        ...

    def volumes(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        """Daily share volumes, aligned with `prices` for the same arguments."""
        ...

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        """Daily average quoted bid-ask spread in bps of the mid, oldest first."""
        ...

    def security_type(self, security_id: str) -> str | None:
        """e.g. "common" or "etf"; None when the source doesn't say (the screen is skipped)."""
        ...

    def shares_outstanding(self, security_id: str, as_of: date) -> float | None:
        """None when the source doesn't say (the market-cap screen is skipped)."""
        ...


@dataclass(frozen=True)
class DecisionPrices:
    """Prices around one decision time: decide on the last trade before `at`, fill an order sent
    at `at` at the first trade after it (live orders fill within seconds)."""

    at: datetime
    decide: dict[str, float]
    fill: dict[str, float]


class BacktestDataProvider(DataProvider, Protocol):
    """A provider that can also replay a past day's intraday prices."""

    def decision_prices(self, security_ids: list[str], day: date, interval_minutes: int) -> list[DecisionPrices]:
        """One entry per decision time, every `interval_minutes` from the open plus the interval to
        5 minutes before the close (the live schedule). Securities with no trade yet that day are
        left out."""
        ...

class MinuteDataProvider(Protocol):
    """What single-ETF intraday strategies (pipeline/noise.py) need from a data source."""

    def trading_days(self, start: date, end: date) -> list[date]: ...

    def previous_trading_day(self, day: date) -> date: ...

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]: ...

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]: ...

    def minute_rows(self, symbol: str, day: date) -> list[list[float] | None] | None:
        """A past session's 1-minute bars, [open, high, low, close, volume] per minute of the
        session, None for a minute with no trade; None if there is no data for the day."""
        ...
