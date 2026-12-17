from datetime import date, datetime
from typing import Any

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.tradestation import TradeStationDataProvider

DAY = date(2026, 12, 16)
OPEN, CLOSE = datetime(2026, 12, 16, 9, 30, tzinfo=EASTERN), datetime(2026, 12, 16, 16, 0, tzinfo=EASTERN)


class FakeCalendar:
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return (OPEN, CLOSE) if day == DAY else None

    def trading_days(self, start: date, end: date) -> list[date]:
        return [DAY] if start <= DAY <= end else []


def _bar(stamp: str, close: str, status: str = "Closed") -> dict[str, Any]:
    return {"TimeStamp": stamp, "Open": "100", "High": "101", "Low": "99", "Close": close, "TotalVolume": "500", "BarStatus": status}


class FakeHttp:
    def __init__(self, bars: list[dict[str, Any]]) -> None:
        self.bars = bars
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        self.calls.append((path, params))
        if path.startswith("/marketdata/quotes/"):
            return {"Quotes": [{"Symbol": "QQQ", "Last": "666.085"}, {"Symbol": "TQQQ", "Last": "0"}]}
        return {"Bars": self.bars}

    def post(self, path: str, body: dict[str, Any]) -> Any:
        raise AssertionError("no posts")

    def delete(self, path: str) -> Any:
        raise AssertionError("no deletes")


def test_minute_rows_place_bars_stamped_at_the_minute_end():
    http = FakeHttp([_bar("2026-12-16T14:31:00Z", "100.5"), _bar("2026-12-16T14:33:00Z", "100.7")])
    rows = TradeStationDataProvider(http, FakeCalendar()).minute_rows("QQQ", DAY, until=datetime(2026, 12, 16, 9, 35, tzinfo=EASTERN))
    assert rows == [[100.0, 101.0, 99.0, 100.5, 500.0], None, [100.0, 101.0, 99.0, 100.7, 500.0], None, None]
    assert http.calls[0] == ("/marketdata/barcharts/QQQ", {
        "interval": "1", "unit": "Minute", "firstdate": "2026-12-16T14:30:00Z", "lastdate": "2026-12-16T14:35:00Z"})


def test_minute_rows_skip_the_minute_still_trading_and_holidays():
    http = FakeHttp([_bar("2026-12-16T14:31:00Z", "100.5"), _bar("2026-12-16T14:32:00Z", "100.6", status="Open")])
    provider = TradeStationDataProvider(http, FakeCalendar())
    assert provider.minute_rows("QQQ", DAY, until=datetime(2026, 12, 16, 9, 32, tzinfo=EASTERN)) == [[100.0, 101.0, 99.0, 100.5, 500.0], None]
    assert provider.minute_rows("QQQ", date(2026, 12, 25)) is None
    assert len(provider.minute_rows("QQQ", DAY) or []) == 390


def test_latest_prices_read_the_last_trade_and_drop_missing_ones():
    http = FakeHttp([])
    assert TradeStationDataProvider(http, FakeCalendar()).latest_prices(["QQQ", "TQQQ"]) == {"QQQ": 666.085}
    assert http.calls[0][0] == "/marketdata/quotes/QQQ,TQQQ"
