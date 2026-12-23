from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.schwab import SchwabDataProvider
from ultralisk.execution.schwab import SchwabBroker, SchwabCredentials
from ultralisk.live import schwab_signed_in

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
CASH_HASH, MARGIN_HASH = "HASHCASH", "HASHMARGIN"


def _order(order_id: int, symbol: str, instruction: str, quantity: int, fills: list[tuple[int, float]], status: str,
           entered: str = "2026-12-22T11:59:59+0000", cancelable: bool = False, asset: str = "EQUITY") -> dict[str, Any]:
    return {
        "orderId": order_id, "status": status, "enteredTime": entered, "quantity": quantity, "cancelable": cancelable,
        "filledQuantity": sum(q for q, _ in fills),
        "orderLegCollection": [{"instruction": instruction, "quantity": quantity, "instrument": {"symbol": symbol, "assetType": asset}}],
        "orderActivityCollection": [{"activityType": "EXECUTION", "executionType": "FILL",
                                     "executionLegs": [{"quantity": q, "price": p, "time": entered} for q, p in fills]}] if fills else [],
    }


def _cancelled(order_id: int, quantity: int) -> dict[str, Any]:
    """A cancelled order as the real API returned it (2026-12-23): the cancel is an EXECUTION activity priced 0."""
    o = _order(order_id, "TQQQ", "BUY_TO_COVER", quantity, [], "CANCELED")
    o["orderActivityCollection"] = [{"activityType": "EXECUTION", "executionType": "CANCELED", "quantity": quantity,
                                     "executionLegs": [{"quantity": quantity, "price": 0.0, "time": "2026-12-22T11:59:59+0000"}]}]
    return o


class FakeHttp:
    """Schwab's replies in the shapes seen on the real API (2026-12-22); records every request."""

    def __init__(self, positions: list[dict[str, Any]] | None = None, orders: list[dict[str, Any]] | None = None) -> None:
        self.positions = positions or []
        self.orders = orders or []
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        self.calls.append(("GET", path, params))
        if path == "/trader/v1/accounts/accountNumbers":
            return [{"accountNumber": "111", "hashValue": CASH_HASH}, {"accountNumber": "222", "hashValue": MARGIN_HASH}]
        if path.endswith("/orders"):
            return self.orders
        if path.startswith("/trader/v1/accounts/"):
            account: dict[str, Any] = {
                "type": "MARGIN" if path.endswith(MARGIN_HASH) else "CASH", "isDayTrader": False,
                "currentBalances": {"liquidationValue": 9601.468, "cashBalance": 9601.468, "buyingPower": 38405.872, "equity": 9601.468},
            }
            if (params or {}).get("fields") == "positions":
                account["positions"] = self.positions
            return {"securitiesAccount": account}
        if path == "/marketdata/v1/quotes":
            return {"TQQQ": {"quote": {"bidPrice": 51.39, "bidTime": 1797957769960, "lastPrice": 51.395},
                             "extended": {"bidPrice": 52.49, "quoteTime": 1797929998649}},
                    "QQQ": {"quote": {"lastPrice": 665.67}}, "XYZ": {"quote": {"lastPrice": 0}}}
        raise AssertionError(path)

    def post(self, path: str, body: dict[str, Any]) -> str:
        self.calls.append(("POST", path, body))
        return f"https://api.schwabapi.com{path}/1004231"

    def delete(self, path: str) -> None:
        self.calls.append(("DELETE", path, None))


def _position(symbol: str, long: float = 0, short: float = 0, asset: str = "EQUITY") -> dict[str, Any]:
    return {"longQuantity": long, "shortQuantity": short, "instrument": {"symbol": symbol, "assetType": asset}}


def _sent(http: FakeHttp) -> list[tuple[str, str, int]]:
    return [(leg["instrument"]["symbol"], leg["instruction"], leg["quantity"])
            for m, _, b in http.calls if m == "POST" for leg in b["orderLegCollection"]]


def _broker(http: FakeHttp) -> SchwabBroker:
    return SchwabBroker(http, clock=lambda: NOW)


def test_picks_the_margin_account_and_reads_balances_and_stock_positions() -> None:
    http = FakeHttp([_position("TQQQ", long=184), _position("SQQQ", short=10), _position("QQQ  261218C00600000", long=1, asset="OPTION")])
    broker = _broker(http)
    assert broker.account().equity == 9601.468 and broker.account().buying_power == 38405.872
    assert broker.positions() == {"TQQQ": 184.0, "SQQQ": -10.0}
    assert ("GET", f"/trader/v1/accounts/{MARGIN_HASH}", {"fields": "positions"}) in http.calls


def test_orders_use_the_short_sale_and_cover_instructions_and_return_the_id_from_location() -> None:
    http = FakeHttp([_position("TQQQ", short=50)])
    broker = _broker(http)
    assert broker.submit("TQQQ", 50) == "1004231"
    http.positions = []
    broker.submit("TQQQ", -30, allow_short=True)
    http.positions = [_position("TQQQ", long=20)]
    broker.submit("TQQQ", -20)
    broker.submit("TQQQ", 5)
    assert _sent(http) == [("TQQQ", "BUY_TO_COVER", 50), ("TQQQ", "SELL_SHORT", 30), ("TQQQ", "SELL", 20), ("TQQQ", "BUY", 5)]
    body = next(b for m, _, b in http.calls if m == "POST")
    assert (body["orderType"], body["session"], body["duration"], body["orderStrategyType"]) == ("MARKET", "NORMAL", "DAY", "SINGLE")


def test_refuses_fractions_unasked_shorts_and_orders_across_zero() -> None:
    http = FakeHttp([_position("TQQQ", long=10)])
    broker = _broker(http)
    with pytest.raises(ValueError):
        broker.submit("TQQQ", 1.5)
    with pytest.raises(ValueError):
        broker.submit("TQQQ", -11)
    with pytest.raises(ValueError):
        broker.submit("TQQQ", -11, allow_short=True)
    assert _sent(http) == []


def test_pre_market_limit_sale_is_seamless_and_reads_the_newest_bid() -> None:
    http = FakeHttp([_position("TQQQ", long=184)])
    broker = _broker(http)
    assert broker.bid("TQQQ") == 51.39  # the regular quote is newer here than the extended one
    broker.submit_limit("TQQQ", -184, 51.85, extended_hours=True)
    body = next(b for m, _, b in http.calls if m == "POST")
    assert (body["orderType"], body["price"], body["session"]) == ("LIMIT", "51.85", "SEAMLESS")
    with pytest.raises(ValueError):
        broker.submit_limit("TQQQ", -185, 51.85, extended_hours=True)  # more than held: would open a short


def test_cancels_open_stock_orders_only_and_maps_fills() -> None:
    http = FakeHttp(orders=[
        _order(1, "TQQQ", "SELL", 184, [(100, 52.12), (84, 52.10)], "FILLED"),
        _order(2, "TQQQ", "BUY", 10, [], "WORKING", entered="2026-12-22T15:00:00+0000", cancelable=True),
        _order(3, "QQQ  261218C00600000", "BUY_TO_OPEN", 1, [], "WORKING", cancelable=True, asset="OPTION"),
        _cancelled(4, 1),
    ])
    broker = _broker(http)
    broker.cancel_all()
    assert [p for m, p, _ in http.calls if m == "DELETE"] == [f"/trader/v1/accounts/{MARGIN_HASH}/orders/2"]
    records = broker.order_history(datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc))
    assert [(r.id, r.side, r.filled_quantity, r.status) for r in records] == [
        ("1", "sell", 184.0, "FILLED"), ("4", "buy", 0.0, "CANCELED"), ("2", "buy", 0.0, "WORKING")]
    assert records[0].fill_price == pytest.approx((100 * 52.12 + 84 * 52.10) / 184) and records[2].fill_price is None
    assert records[1].fill_price is None and records[1].filled_at is None
    assert records[0].filled_at == "2026-12-22T11:59:59+00:00"


class FakeCalendar:
    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        if day.weekday() >= 5:
            return None
        return datetime(day.year, day.month, day.day, 9, 30, tzinfo=EASTERN), datetime(day.year, day.month, day.day, 16, 0, tzinfo=EASTERN)

    def trading_days(self, start: date, end: date) -> list[date]:
        return [start + timedelta(days=i) for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() < 5]


def test_minute_rows_keep_finished_minutes_stamped_at_their_start_and_prices_drop_missing_ones() -> None:
    day, open_ = date(2026, 12, 22), datetime(2026, 12, 22, 9, 30, tzinfo=EASTERN)
    candles = [{"datetime": int((open_ + timedelta(minutes=k)).timestamp() * 1000), "open": 1, "high": 2, "low": 0.5, "close": 10 + k, "volume": 100}
               for k in (0, 2, 3)]

    class Bars(FakeHttp):
        def get(self, path: str, params: dict[str, str] | None = None) -> Any:
            return {"candles": candles} if path == "/marketdata/v1/pricehistory" else super().get(path, params)

    data = SchwabDataProvider(Bars(), FakeCalendar())
    rows = data.minute_rows("QQQ", day, until=open_ + timedelta(minutes=3))
    assert rows == [[1.0, 2.0, 0.5, 10.0, 100.0], None, [1.0, 2.0, 0.5, 12.0, 100.0]]  # minute 3 still trading
    assert data.minute_rows("QQQ", date(2026, 12, 26)) is None
    assert data.latest_prices(["TQQQ", "QQQ", "XYZ"]) == {"TQQQ": 51.395, "QQQ": 665.67}


def _creds(issued: datetime | None) -> SchwabCredentials:
    return SchwabCredentials("key", "secret", "token", issued, None)


def test_the_live_run_refuses_a_sign_in_expiring_before_the_close_and_warns_a_day_ahead(caplog: pytest.LogCaptureFixture) -> None:
    morning = datetime(2026, 12, 22, 6, 45, tzinfo=EASTERN)  # a Tuesday
    assert not schwab_signed_in(_creds(datetime(2026, 12, 15, 15, 0, tzinfo=EASTERN)), FakeCalendar(), morning)
    assert schwab_signed_in(_creds(datetime(2026, 12, 16, 12, 0, tzinfo=EASTERN)), FakeCalendar(), morning)
    assert "before the next session's close" in caplog.text
    caplog.clear()
    assert schwab_signed_in(_creds(datetime(2026, 12, 21, 12, 0, tzinfo=EASTERN)), FakeCalendar(), morning)
    assert schwab_signed_in(_creds(None), FakeCalendar(), morning)
    assert "not recorded" in caplog.text and "next session" not in caplog.text
