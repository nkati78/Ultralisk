"""Live market data from Schwab for the noise strategies: real-time consolidated last trades and 1-minute
bars. Trading days and hours come from `calendar` (`NyseCalendar` live), as with TradeStation."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.tradestation import Calendar
from ultralisk.execution.schwab import Http


class SchwabDataProvider:
    def __init__(self, http: Http, calendar: Calendar) -> None:
        self._http = http
        self._calendar = calendar

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return self._calendar.market_hours(day)

    def trading_days(self, start: date, end: date) -> list[date]:
        return self._calendar.trading_days(start, end)

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]:
        """Last trade per symbol, consolidated across exchanges, real time."""
        reply = self._http.get("/marketdata/v1/quotes", {"symbols": ",".join(security_ids), "fields": "quote"})
        prices = {s: float(q.get("quote", {}).get("lastPrice") or 0) for s, q in reply.items()}
        return {s: p for s, p in prices.items() if p > 0}

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False) -> list[list[float] | None] | None:
        """1-minute bars of `day`'s session up to `until` (default: the close), one [open, high, low, close,
        volume] per minute, None for a minute with no trade; None on a market holiday. Bars are stamped at the
        minute's start; only minutes finished by `until` are kept. Real time (`live` is accepted for the Alpaca
        provider's signature). Not adjusted for dividends, unlike the backtest cache."""
        hours = self.market_hours(day)
        if hours is None:
            return None
        market_open, market_close = hours
        end = min(until, market_close) if until else market_close
        rows: list[list[float] | None] = [None] * int((end - market_open).total_seconds() // 60)
        if not rows:
            return rows
        ms = lambda t: str(int(t.timestamp() * 1000))
        reply = self._http.get("/marketdata/v1/pricehistory", {
            "symbol": symbol, "frequencyType": "minute", "frequency": "1", "needExtendedHoursData": "false",
            "startDate": ms(market_open), "endDate": ms(end + timedelta(minutes=1)),
        })
        for c in reply.get("candles", []):
            k = int((datetime.fromtimestamp(c["datetime"] / 1000, EASTERN) - market_open).total_seconds() // 60)
            if 0 <= k < len(rows):  # minute k ends at open + k + 1 <= end
                rows[k] = [float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]), float(c["volume"])]
        return rows
