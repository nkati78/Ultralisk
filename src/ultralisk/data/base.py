from datetime import date
from typing import Protocol

from ultralisk.core.events import MarketEvent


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


class BacktestDataProvider(DataProvider, Protocol):
    """A provider that can also replay a day's intraday bars."""

    def intraday_bars(self, security_id: str, day: date) -> list[MarketEvent]: ...
