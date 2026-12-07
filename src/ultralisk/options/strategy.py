"""What an options strategy is, and the market view it decides on (the same in backtest and live).

A strategy checks the market every `check_minutes` (at the end of minutes check_minutes - 1,
2 x check_minutes - 1, ... of the session, as noise momentum does) and returns tickets: each a set
of option orders sent together (one order, or a multi-leg spread). Positions are whole contracts,
positive long, negative short. Rules applied around it by both the backtester and the live runner:
no opening orders in contracts expiring today in the last OPEN_CUTOFF_MINUTES; positions expiring
today are closed EXPIRY_EXIT_MINUTES before the close; with `flat_at_close`, everything is closed a
minute before the close.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from ultralisk.options.contracts import OPEN_CUTOFF_MINUTES, Contract, parse
from ultralisk.pipeline.noise import Row, Session


@dataclass(frozen=True)
class OptionOrder:
    symbol: str  # OCC symbol
    quantity: int  # contracts: positive buys, negative sells


Ticket = tuple[OptionOrder, ...]  # sent together; more than one order = a multi-leg order


class MarketView(Protocol):
    """The market as of the end of minute `minute` of today's session; nothing later."""

    day: date
    minute: int
    session_minutes: int

    def underlying(self, symbol: str) -> list[Row]:
        """The ETF's 1-minute rows so far today, raw prices."""
        ...

    def chain(self, symbol: str) -> dict[date, dict[str, list[float]]]:
        """Tradable contracts: {expiry: {"call": strikes, "put": strikes}}, nearest expiries, strikes near the money."""
        ...

    def price(self, contract: str) -> float | None:
        """Latest option price (backtest: last trade; live: quote midpoint), None if unknown."""
        ...


class OptionStrategy(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def underlyings(self) -> tuple[str, ...]: ...
    @property
    def check_minutes(self) -> int: ...
    @property
    def history_days(self) -> int:
        """Previous sessions `premarket` needs."""
        ...
    @property
    def flat_at_close(self) -> bool: ...

    def premarket(self, history: dict[str, list[Session]]) -> Any:
        """Prepare the day from each underlying's previous sessions (raw prices), oldest first."""
        ...

    def decide(self, view: MarketView, state: Any, positions: dict[str, int], equity: float) -> list[Ticket]: ...


def opening_blocked(symbol: str, quantity: int, held: int, day: date, fill_minute: int, session_minutes: int) -> bool:
    """True if this order would open (or add to) a position in a contract expiring today after the cutoff."""
    contract: Contract = parse(symbol)
    opening = held == 0 or (held > 0) == (quantity > 0)
    return opening and contract.expiry == day and fill_minute >= session_minutes - OPEN_CUTOFF_MINUTES
