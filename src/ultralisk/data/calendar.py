"""NYSE trading days and hours computed from rules (holidays, early closes) by the `exchange_calendars`
library, with no API calls: the calendar for runs that don't use Alpaca. Covers 20 years back to a
year ahead of when it is built. One-off closures (a national day of mourning) appear only once the
library is upgraded."""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from ultralisk.data.alpaca import EASTERN


class Calendar(Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def trading_days(self, start: date, end: date) -> list[date]: ...


class NyseCalendar:
    def __init__(self) -> None:
        import exchange_calendars  # optional dependency (the `schwab` extra)

        self._cal = exchange_calendars.get_calendar("XNYS")

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        """Open and close in ET, or None when the market is closed."""
        if not self._cal.is_session(day):
            return None
        return (self._cal.session_open(day).to_pydatetime().astimezone(EASTERN),
                self._cal.session_close(day).to_pydatetime().astimezone(EASTERN))

    def trading_days(self, start: date, end: date) -> list[date]:
        """Sessions from start to end, both included."""
        return [s.date() for s in self._cal.sessions_in_range(start, end)]
