"""TradeStation as the broker (Web API v3): account state, stock positions, market orders, extended-hours
limit orders and real-time bids, the same interface as `AlpacaBroker`. Simulated accounts unless TRADESTATION_SIM=false.

Credentials (user env vars, never committed): TRADESTATION_CLIENT_ID and TRADESTATION_CLIENT_SECRET
(the API key), TRADESTATION_REFRESH_TOKEN (from `python -m ultralisk.execution.tradestation login`,
which stores it), optional TRADESTATION_ACCOUNT_ID (default: the only active margin account).

TradeStation has no fractional shares: `submit` takes whole shares only (`fractional` is False, so
the live day sizes in whole shares). Short sales and covers are their own order actions (SELLSHORT,
BUYTOCOVER), chosen from the position held; an order never crosses zero (the live day closes first).
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ultralisk.execution.alpaca import AccountSummary, OrderRecord

LIVE_URL = "https://api.tradestation.com/v3"
SIM_URL = "https://sim-api.tradestation.com/v3"
AUTH_URL = "https://signin.tradestation.com"
SCOPES = "openid offline_access MarketData ReadAccount Trade"
REDIRECT_URI = "http://localhost:3000"  # one of the callbacks an individual API key allows by default
TOKEN_MARGIN_SECONDS = 60  # refresh the 20-minute access token this long before it expires
ORDERS_PER_PAGE = 600  # the API's maximum per page
BUY_ACTIONS = ("Buy", "BuyToCover")


@dataclass(frozen=True)
class TradeStationCredentials:
    client_id: str
    client_secret: str
    refresh_token: str
    account_id: str | None
    sim: bool

    @classmethod
    def from_env(cls) -> "TradeStationCredentials":
        return cls(
            client_id=os.environ["TRADESTATION_CLIENT_ID"],
            client_secret=os.environ["TRADESTATION_CLIENT_SECRET"],
            refresh_token=os.environ["TRADESTATION_REFRESH_TOKEN"],
            account_id=os.environ.get("TRADESTATION_ACCOUNT_ID") or None,
            sim=os.environ.get("TRADESTATION_SIM", "true").lower() != "false",
        )


class Http(Protocol):
    """JSON over HTTP against the API base URL; raises on an error status."""

    def get(self, path: str, params: dict[str, str] | None = None) -> Any: ...

    def post(self, path: str, body: dict[str, Any]) -> Any: ...

    def delete(self, path: str) -> Any: ...


class TradeStationHttp:
    """`Http` with OAuth: a fresh access token from the refresh token whenever the last one is about to expire."""

    def __init__(self, creds: TradeStationCredentials, clock: Callable[[], float] = time.time) -> None:
        self._creds = creds
        self._base = SIM_URL if creds.sim else LIVE_URL
        self._clock = clock
        self._token: str | None = None
        self._expires = 0.0

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request("GET", path + query)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("POST", path, body)

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self._base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"TradeStation {method} {path}: {e.code} {e.read().decode(errors='replace')}") from None

    def _access_token(self) -> str:
        if self._token is None or self._clock() > self._expires - TOKEN_MARGIN_SECONDS:
            reply = _token_request({
                "grant_type": "refresh_token",
                "client_id": self._creds.client_id,
                "client_secret": self._creds.client_secret,
                "refresh_token": self._creds.refresh_token,
            })
            self._token = reply["access_token"]
            self._expires = self._clock() + float(reply["expires_in"])
        return self._token


class TradeStationBroker:
    fractional = False

    def __init__(self, http: Http, account_id: str | None = None) -> None:
        self._http = http
        accounts = http.get("/brokerage/accounts")["Accounts"]
        if account_id is None:
            margin = [a for a in accounts if a["AccountType"] == "Margin" and a["Status"] == "Active"]
            if len(margin) != 1:
                raise ValueError(f"expected one active margin account, found {len(margin)}; set TRADESTATION_ACCOUNT_ID")
            account_id = margin[0]["AccountID"]
        self.account_id = account_id
        detail = next((a.get("AccountDetail") or {} for a in accounts if a["AccountID"] == account_id), None)
        if detail is None:
            raise ValueError(f"account {account_id} not found")
        self._pattern_day_trader = bool(detail.get("PatternDayTrader"))

    @classmethod
    def from_env(cls) -> "TradeStationBroker":
        creds = TradeStationCredentials.from_env()
        return cls(TradeStationHttp(creds), creds.account_id)

    def account(self) -> AccountSummary:
        b = self._http.get(f"/brokerage/accounts/{self.account_id}/balances")["Balances"][0]
        return AccountSummary(
            equity=float(b["Equity"]),
            cash=float(b["CashBalance"]),
            buying_power=float(b["BuyingPower"]),
            pattern_day_trader=self._pattern_day_trader,
        )

    def positions(self) -> dict[str, float]:
        """Shares held per symbol, negative when short (stocks and ETFs only)."""
        reply = self._http.get(f"/brokerage/accounts/{self.account_id}/positions")
        return {p["Symbol"]: float(p["Quantity"]) for p in reply.get("Positions", []) if p["AssetType"] == "STOCK"}

    def submit(self, security_id: str, quantity: float, allow_short: bool = False) -> str:
        """Market order for `quantity` whole shares (negative = sell), good for the day, smart-routed.
        Returns the broker's order id. Unless `allow_short`, a sell larger than the holding raises
        ValueError. An order may not cross zero: close first, then open."""
        if quantity != int(quantity) or not quantity:
            raise ValueError(f"TradeStation takes whole shares only: {quantity} {security_id}")
        held = self.positions().get(security_id, 0.0)
        if quantity > 0:
            action = "BUYTOCOVER" if held < 0 else "BUY"
            crosses = held < 0 and quantity > -held
        else:
            if not allow_short and -quantity > held:
                raise ValueError(f"sell of {-quantity} {security_id} exceeds holding; short selling is not allowed")
            action = "SELL" if held > 0 else "SELLSHORT"
            crosses = held > 0 and -quantity > held
        if crosses:
            raise ValueError(f"order of {quantity} {security_id} would cross zero from {held}; close first")
        return self._post_order({
            "AccountID": self.account_id,
            "Symbol": security_id,
            "Quantity": str(int(abs(quantity))),
            "OrderType": "Market",
            "TradeAction": action,
            "TimeInForce": {"Duration": "DAY"},
            "Route": "Intelligent",
        })

    def submit_limit(self, security_id: str, quantity: float, limit_price: float, extended_hours: bool = False) -> str:
        """Limit order to sell (negative) or buy back whole shares of a position, never opening one; with
        `extended_hours`, Day+ (DYP): it can fill in the pre-market and after-hours sessions too."""
        if quantity != int(quantity) or not quantity:
            raise ValueError(f"TradeStation takes whole shares only: {quantity} {security_id}")
        held = self.positions().get(security_id, 0.0)
        if (held > 0 and quantity < 0 and -quantity <= held) or (held < 0 and quantity > 0 and quantity <= -held):
            action = "SELL" if quantity < 0 else "BUYTOCOVER"
        else:
            raise ValueError(f"limit order of {quantity} {security_id} doesn't reduce the position of {held}")
        return self._post_order({
            "AccountID": self.account_id,
            "Symbol": security_id,
            "Quantity": str(int(abs(quantity))),
            "OrderType": "Limit",
            "LimitPrice": f"{limit_price:.2f}",
            "TradeAction": action,
            "TimeInForce": {"Duration": "DYP" if extended_hours else "DAY"},
            "Route": "Intelligent",
        })

    def bid(self, security_id: str) -> float | None:
        """The real-time best bid, in any session (TradeStation's quotes cover pre-market and after-hours)."""
        quotes = self._http.get(f"/marketdata/quotes/{security_id}").get("Quotes", [])
        bid = float(quotes[0].get("Bid") or 0) if quotes else 0.0
        return bid or None

    def _post_order(self, body: dict[str, Any]) -> str:
        reply = self._http.post("/orderexecution/orders", body)
        reply = reply[0] if isinstance(reply, list) else reply  # the spec says a list, its example an object
        if reply.get("Errors"):
            raise RuntimeError(f"order rejected: {reply['Errors'][0].get('Message')}")
        return str(reply["Orders"][0]["OrderID"])

    def cancel_all(self) -> None:
        """Cancel open stock orders (open option orders belong to the options side)."""
        for o in self._orders({"status": "Open"}):
            if all(leg.get("AssetType") == "STOCK" for leg in o.get("Legs", [])):
                self._http.delete(f"/orderexecution/orders/{o['OrderID']}")

    def order_history(self, after: datetime) -> list[OrderRecord]:
        """Today's stock orders opened after `after`, oldest first (the live day calls it at the close)."""
        records = [
            _record(o) for o in self._orders({})
            if o.get("Legs") and o["Legs"][0].get("AssetType") == "STOCK" and datetime.fromisoformat(o["OpenedDateTime"]) >= after
        ]
        return sorted(records, key=lambda r: r.submitted_at)

    def _orders(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """Today's orders, every page."""
        orders: list[dict[str, Any]] = []
        token = None
        while True:
            reply = self._http.get(f"/brokerage/accounts/{self.account_id}/orders",
                                   {**params, "pageSize": str(ORDERS_PER_PAGE), **({"nextToken": token} if token else {})})
            orders += reply.get("Orders", [])
            token = reply.get("NextToken")
            if not token:
                return orders


def _record(o: dict[str, Any]) -> OrderRecord:
    leg = o["Legs"][0]
    filled = float(leg.get("ExecQuantity") or 0)
    price = float(o.get("FilledPrice") or 0)
    return OrderRecord(
        id=str(o["OrderID"]),
        symbol=leg["Symbol"],
        side="buy" if leg["BuyOrSell"] in BUY_ACTIONS else "sell",
        quantity=float(leg["QuantityOrdered"]),
        filled_quantity=filled,
        fill_price=price if filled and price else None,
        status=o.get("StatusDescription") or o["Status"],
        submitted_at=datetime.fromisoformat(o["OpenedDateTime"]).isoformat(),
        filled_at=datetime.fromisoformat(o["ClosedDateTime"]).isoformat() if filled and o.get("ClosedDateTime") else None,
    )


def _token_request(form: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{AUTH_URL}/oauth/token", data=urllib.parse.urlencode(form).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"TradeStation sign-in: {e.code} {e.read().decode(errors='replace')}") from None


def login() -> None:
    """One-time sign-in: opens the browser, catches the redirect on localhost:3000, swaps the code for
    a refresh token and stores it in the user env var TRADESTATION_REFRESH_TOKEN (never printed).
    Needs TRADESTATION_CLIENT_ID and TRADESTATION_CLIENT_SECRET set first."""
    import http.server
    import secrets
    import webbrowser
    import winreg

    client_id, client_secret = os.environ["TRADESTATION_CLIENT_ID"], os.environ["TRADESTATION_CLIENT_SECRET"]
    state = secrets.token_urlsafe(16)
    caught: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if "code" in query or "error" in query:
                caught.update(query)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Signed in. You can close this tab.")

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("localhost", 3000), Handler)
    webbrowser.open(f"{AUTH_URL}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "audience": "https://api.tradestation.com",
        "redirect_uri": REDIRECT_URI, "scope": SCOPES, "state": state,
    }))
    while "code" not in caught and "error" not in caught:
        server.handle_request()
    if caught.get("state") != state or "code" not in caught:
        raise SystemExit(f"sign-in failed: {caught.get('error_description') or caught.get('error') or 'state mismatch'}")
    reply = _token_request({
        "grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret,
        "code": caught["code"], "redirect_uri": REDIRECT_URI,
    })
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "TRADESTATION_REFRESH_TOKEN", 0, winreg.REG_SZ, reply["refresh_token"])
    print("Refresh token stored in the user env var TRADESTATION_REFRESH_TOKEN (open a new terminal to see it).")


if __name__ == "__main__":
    if sys.argv[1:] != ["login"]:
        raise SystemExit("usage: python -m ultralisk.execution.tradestation login")
    login()
