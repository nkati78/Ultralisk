"""Live market data from TradeStation for the noise strategies: real-time consolidated (all-exchange)
last trades and 1-minute bars, in place of Alpaca's free IEX feed. TradeStation has no market
calendar, so trading days and hours come from `calendar` (`NyseCalendar` live)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Protocol

from ultralisk.data.alpaca import EASTERN
from ultralisk.execution.tradestation import Http


class Calendar(Protocol):
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None: ...

    def trading_days(self, start: date, end: date) -> list[date]: ...


class TradeStationDataProvider:
    def __init__(self, http: Http, calendar: Calendar) -> None:
        self._http = http
        self._calendar = calendar

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return self._calendar.market_hours(day)

    def trading_days(self, start: date, end: date) -> list[date]:
        return self._calendar.trading_days(start, end)

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]:
        """Last trade per symbol, consolidated across exchanges, real time."""
        quotes = self._http.get(f"/marketdata/quotes/{','.join(security_ids)}").get("Quotes", [])
        return {q["Symbol"]: float(q["Last"]) for q in quotes if q.get("Last") and float(q["Last"]) > 0}

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False) -> list[list[float] | None] | None:
        """1-minute bars of `day`'s session up to `until` (default: the close), one [open, high, low,
        close, volume] per minute, None for a minute with no trade; None on a market holiday. Real time
        in any case (`live` is accepted for the Alpaca provider's signature). Prices are not adjusted
        for dividends, unlike the Alpaca bars and the backtest cache."""
        hours = self.market_hours(day)
        if hours is None:
            return None
        market_open, market_close = hours
        end = min(until, market_close) if until else market_close
        rows: list[list[float] | None] = [None] * int((end - market_open).total_seconds() // 60)
        if not rows:
            return rows
        reply = self._http.get(f"/marketdata/barcharts/{symbol}", {
            "interval": "1", "unit": "Minute", "firstdate": _utc(market_open), "lastdate": _utc(end),
        })
        for b in reply.get("Bars", []):
            if b.get("BarStatus") == "Open":
                continue  # the minute still trading
            stamp = datetime.fromisoformat(b["TimeStamp"].replace("Z", "+00:00")).astimezone(EASTERN)
            k = int((stamp - market_open).total_seconds() // 60) - 1  # stamped at the minute's end
            if 0 <= k < len(rows):
                rows[k] = [float(b["Open"]), float(b["High"]), float(b["Low"]), float(b["Close"]), float(b["TotalVolume"])]
        return rows


def _utc(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
