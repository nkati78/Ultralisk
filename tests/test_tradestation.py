from datetime import datetime, timezone
from typing import Any

import pytest

from ultralisk.execution.tradestation import TradeStationBroker

ACCOUNTS = {"Accounts": [
    {"AccountID": "11111111", "AccountType": "Cash", "Status": "Active"},
    {"AccountID": "22222222", "AccountType": "Margin", "Status": "Active", "AccountDetail": {"PatternDayTrader": False}},
]}


def _order(order_id: str, symbol: str, action: str, ordered: str, executed: str, price: str, status: str, opened: str) -> dict[str, Any]:
    return {
        "OrderID": order_id, "Status": status, "StatusDescription": {"FLL": "Filled", "OPN": "Sent"}.get(status, status),
        "FilledPrice": price, "OpenedDateTime": opened, "ClosedDateTime": "2026-12-14T15:00:02Z",
        "Legs": [{"AssetType": "STOCK", "Symbol": symbol, "BuyOrSell": action, "QuantityOrdered": ordered, "ExecQuantity": executed}],
    }


class FakeHttp:
    """The API's replies, as documented in its OpenAPI spec; records every request."""

    def __init__(self, positions: list[dict[str, Any]] | None = None, orders: list[list[dict[str, Any]]] | None = None) -> None:
        self.positions = positions or []
        self.pages = orders or [[]]
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        self.calls.append(("GET", path, params))
        if path == "/brokerage/accounts":
            return ACCOUNTS
        if path.endswith("/balances"):
            return {"Balances": [{"Equity": "10250.5", "CashBalance": "-200.25", "BuyingPower": "20500"}]}
        if path.endswith("/positions"):
            return {"Positions": self.positions}
        if path.startswith("/marketdata/quotes/"):
            return {"Quotes": [{"Symbol": path.rsplit("/", 1)[1], "Bid": "43.21", "Ask": "43.23"}]}
        if path.endswith("/orders"):
            page = int((params or {}).get("nextToken", "0"))
            reply: dict[str, Any] = {"Orders": self.pages[page]}
            if page + 1 < len(self.pages):
                reply["NextToken"] = str(page + 1)
            return reply
        raise AssertionError(path)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append(("POST", path, body))
        return {"Orders": [{"OrderID": "286179831", "Message": "Sent order"}]}

    def delete(self, path: str) -> Any:
        self.calls.append(("DELETE", path, None))
        return {"OrderID": path.rsplit("/", 1)[1]}


def _position(symbol: str, quantity: str, asset: str = "STOCK") -> dict[str, Any]:
    return {"Symbol": symbol, "Quantity": quantity, "AssetType": asset, "LongShort": "Short" if quantity.startswith("-") else "Long"}


def _sent(http: FakeHttp) -> list[tuple[str, str, str]]:
    return [(b["Symbol"], b["TradeAction"], b["Quantity"]) for m, _, b in http.calls if m == "POST"]


def test_picks_the_margin_account_and_reads_balances_and_stock_positions() -> None:
    http = FakeHttp([_position("TQQQ", "-12"), _position("QQQ 261218C600", "1", "STOCKOPTION")])
    broker = TradeStationBroker(http)
    account = broker.account()
    assert broker.account_id == "22222222"
    assert (account.equity, account.cash, account.buying_power) == (10250.5, -200.25, 20500.0)
    assert broker.positions() == {"TQQQ": -12.0}


def test_orders_use_the_short_sale_and_cover_actions_from_the_position() -> None:
    flat, long_, short = FakeHttp(), FakeHttp([_position("TQQQ", "10")]), FakeHttp([_position("TQQQ", "-10")])
    TradeStationBroker(flat).submit("TQQQ", 5)
    TradeStationBroker(flat).submit("TQQQ", -5, allow_short=True)
    TradeStationBroker(long_).submit("TQQQ", -10)
    TradeStationBroker(short).submit("TQQQ", 10)
    assert _sent(flat) == [("TQQQ", "BUY", "5"), ("TQQQ", "SELLSHORT", "5")]
    assert _sent(long_) == [("TQQQ", "SELL", "10")]
    assert _sent(short) == [("TQQQ", "BUYTOCOVER", "10")]
    body = next(b for m, _, b in flat.calls if m == "POST")
    assert body["OrderType"] == "Market" and body["TimeInForce"] == {"Duration": "DAY"} and body["Route"] == "Intelligent"


def test_refuses_fractions_unasked_shorts_and_orders_across_zero() -> None:
    broker = TradeStationBroker(FakeHttp([_position("TQQQ", "10")]))
    with pytest.raises(ValueError, match="whole shares"):
        broker.submit("TQQQ", 1.5)
    with pytest.raises(ValueError, match="short selling"):
        broker.submit("TQQQ", -11)
    with pytest.raises(ValueError, match="cross zero"):
        broker.submit("TQQQ", -11, allow_short=True)


def test_cancels_open_stock_orders_only() -> None:
    option = _order("3", "QQQ 261218C600", "Buy", "1", "0", "0", "OPN", "2026-12-14T14:31:00Z")
    option["Legs"][0]["AssetType"] = "STOCKOPTION"
    http = FakeHttp(orders=[[_order("1", "TQQQ", "Buy", "10", "0", "0", "OPN", "2026-12-14T14:31:00Z"), option]])
    TradeStationBroker(http).cancel_all()
    assert [c for c in http.calls if c[0] == "DELETE"] == [("DELETE", "/orderexecution/orders/1", None)]
    assert http.calls[1][2]["status"] == "Open"


def test_order_history_pages_through_today_and_maps_fills() -> None:
    http = FakeHttp(orders=[
        [_order("2", "TQQQ", "SellShort", "10", "10", "50.10", "FLL", "2026-12-14T15:00:00Z")],
        [_order("1", "TQQQ", "Buy", "10", "10", "50.25", "FLL", "2026-12-14T14:31:00Z"),
         _order("0", "TQQQ", "Buy", "5", "5", "49.00", "FLL", "2026-12-14T13:00:00Z")],  # before the open: not today's run
    ])
    records = TradeStationBroker(http).order_history(datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc))
    assert [(r.id, r.side, r.filled_quantity, r.fill_price, r.status) for r in records] == [
        ("1", "buy", 10.0, 50.25, "Filled"), ("2", "sell", 10.0, 50.10, "Filled"),
    ]


def test_pre_market_limit_sale_uses_day_plus_and_reads_the_bid() -> None:
    http = FakeHttp([_position("TQQQ", "230")])
    broker = TradeStationBroker(http)
    assert broker.bid("TQQQ") == 43.21
    broker.submit_limit("TQQQ", -230, 42.99, extended_hours=True)
    body = next(b for m, _, b in http.calls if m == "POST")
    assert (body["TradeAction"], body["Quantity"], body["OrderType"], body["LimitPrice"], body["TimeInForce"]) == (
        "SELL", "230", "Limit", "42.99", {"Duration": "DYP"})
    with pytest.raises(ValueError):
        broker.submit_limit("TQQQ", -231, 42.99)  # more than held: would open a short
