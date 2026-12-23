"""Charles Schwab as the broker (Trader API - Individual): account state, stock positions, market orders,
extended-hours limit orders and real-time bids, the same interface as `TradeStationBroker`. Schwab has no
simulated account: every order is real (test with `--dry-run`).

Credentials (user env vars, never committed; surrounding spaces from copy-paste are stripped): SCHWAB_APP_KEY
and SCHWAB_APP_SECRET (the app's key and secret), SCHWAB_REFRESH_TOKEN and SCHWAB_REFRESH_ISSUED (from
`python -m ultralisk.execution.schwab login`, which stores both), optional SCHWAB_ACCOUNT_NUMBER (default: the
only margin account). The refresh token expires 7 days after sign-in and can't be extended: sign in again weekly.

Whole shares only (`fractional` is False). Short sales and covers are their own instructions (SELL_SHORT,
BUY_TO_COVER), chosen from the position held; an order never crosses zero (the live day closes first). The API
identifies accounts by a hash of the account number, and returns a new order's id only in the Location header.
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from ultralisk.execution.alpaca import AccountSummary, OrderRecord

API_URL = "https://api.schwabapi.com"
CALLBACK = "https://127.0.0.1:8182"  # the app's registered callback; nothing listens there, the address is pasted back
REFRESH_LIFETIME = timedelta(days=7)
TOKEN_MARGIN_SECONDS = 60  # refresh the 30-minute access token this long before it expires
BUY_INSTRUCTIONS = ("BUY", "BUY_TO_COVER")


@dataclass(frozen=True)
class SchwabCredentials:
    app_key: str
    app_secret: str
    refresh_token: str
    refresh_issued: datetime | None  # when the refresh token was issued (UTC); None if not recorded
    account_number: str | None

    @classmethod
    def from_env(cls) -> "SchwabCredentials":
        env = lambda name: (os.environ.get(name) or "").strip()
        issued = env("SCHWAB_REFRESH_ISSUED")
        return cls(
            app_key=env("SCHWAB_APP_KEY"),
            app_secret=env("SCHWAB_APP_SECRET"),
            refresh_token=env("SCHWAB_REFRESH_TOKEN"),
            refresh_issued=datetime.fromisoformat(issued) if issued else None,
            account_number=env("SCHWAB_ACCOUNT_NUMBER") or None,
        )

    @property
    def refresh_expires(self) -> datetime | None:
        return self.refresh_issued + REFRESH_LIFETIME if self.refresh_issued else None


class Http(Protocol):
    """JSON over HTTP against the API base URL; raises on an error status. `post` returns the Location header."""

    def get(self, path: str, params: dict[str, str] | None = None) -> Any: ...

    def post(self, path: str, body: dict[str, Any]) -> str: ...

    def delete(self, path: str) -> None: ...


class SchwabHttp:
    """`Http` with OAuth: a fresh access token from the refresh token whenever the last one is about to expire."""

    def __init__(self, creds: SchwabCredentials, clock: Callable[[], float] = time.time) -> None:
        self._creds = creds
        self._clock = clock
        self._token: str | None = None
        self._expires = 0.0

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        with self._request("GET", path + query) as response:
            return json.loads(response.read() or b"null")

    def post(self, path: str, body: dict[str, Any]) -> str:
        with self._request("POST", path, body) as response:
            return response.headers.get("Location", "")

    def delete(self, path: str) -> None:
        with self._request("DELETE", path):
            pass

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(API_URL + path, data=data, headers=headers, method=method)
        try:
            return urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Schwab {method} {path}: {e.code} {e.read().decode(errors='replace')}") from None

    def _access_token(self) -> str:
        if self._token is None or self._clock() > self._expires - TOKEN_MARGIN_SECONDS:
            reply = _token_request(self._creds.app_key, self._creds.app_secret,
                                   {"grant_type": "refresh_token", "refresh_token": self._creds.refresh_token})
            self._token = reply["access_token"]
            self._expires = self._clock() + float(reply["expires_in"])
        return self._token


class SchwabBroker:
    fractional = False

    def __init__(self, http: Http, account_number: str | None = None, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._http = http
        self._clock = clock
        accounts = {a["accountNumber"]: a["hashValue"] for a in http.get("/trader/v1/accounts/accountNumbers")}
        if account_number is None:
            margin = [n for n in accounts if self._account(accounts[n])["type"] == "MARGIN"]
            if len(margin) != 1:
                raise ValueError(f"expected one margin account, found {len(margin)}; set SCHWAB_ACCOUNT_NUMBER")
            account_number = margin[0]
        if account_number not in accounts:
            raise ValueError(f"account ...{account_number[-3:]} not found")
        self._hash = accounts[account_number]

    @classmethod
    def from_env(cls) -> "SchwabBroker":
        creds = SchwabCredentials.from_env()
        return cls(SchwabHttp(creds), creds.account_number)

    def _account(self, account_hash: str, positions: bool = False) -> dict[str, Any]:
        reply = self._http.get(f"/trader/v1/accounts/{account_hash}", {"fields": "positions"} if positions else None)
        return reply["securitiesAccount"]

    def account(self) -> AccountSummary:
        a = self._account(self._hash)
        b = a["currentBalances"]
        return AccountSummary(
            equity=float(b["liquidationValue"]),
            cash=float(b["cashBalance"]),
            buying_power=float(b["buyingPower"]),
            pattern_day_trader=bool(a.get("isDayTrader")),
        )

    def positions(self) -> dict[str, float]:
        """Shares held per symbol, negative when short (options excluded: they belong to the options side)."""
        held: dict[str, float] = {}
        for p in self._account(self._hash, positions=True).get("positions", []):
            if p["instrument"].get("assetType") != "OPTION":
                symbol = p["instrument"]["symbol"]
                held[symbol] = held.get(symbol, 0.0) + float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0)
        return held

    def submit(self, security_id: str, quantity: float, allow_short: bool = False) -> str:
        """Market order for `quantity` whole shares (negative = sell), regular session, good for the day.
        Returns the broker's order id. Unless `allow_short`, a sell larger than the holding raises
        ValueError. An order may not cross zero: close first, then open."""
        if quantity != int(quantity) or not quantity:
            raise ValueError(f"Schwab takes whole shares only here: {quantity} {security_id}")
        held = self.positions().get(security_id, 0.0)
        if quantity > 0:
            instruction = "BUY_TO_COVER" if held < 0 else "BUY"
            crosses = held < 0 and quantity > -held
        else:
            if not allow_short and -quantity > held:
                raise ValueError(f"sell of {-quantity} {security_id} exceeds holding; short selling is not allowed")
            instruction = "SELL" if held > 0 else "SELL_SHORT"
            crosses = held > 0 and -quantity > held
        if crosses:
            raise ValueError(f"order of {quantity} {security_id} would cross zero from {held}; close first")
        return self._post_order({"orderType": "MARKET", "session": "NORMAL"}, security_id, quantity, instruction)

    def submit_limit(self, security_id: str, quantity: float, limit_price: float, extended_hours: bool = False) -> str:
        """Limit order to sell (negative) or buy back whole shares of a position, never opening one; with
        `extended_hours`, session SEAMLESS (pre-market, regular and after-hours), else the regular session."""
        if quantity != int(quantity) or not quantity:
            raise ValueError(f"Schwab takes whole shares only here: {quantity} {security_id}")
        held = self.positions().get(security_id, 0.0)
        if (held > 0 and quantity < 0 and -quantity <= held) or (held < 0 and quantity > 0 and quantity <= -held):
            instruction = "SELL" if quantity < 0 else "BUY_TO_COVER"
        else:
            raise ValueError(f"limit order of {quantity} {security_id} doesn't reduce the position of {held}")
        return self._post_order({"orderType": "LIMIT", "price": f"{limit_price:.2f}", "session": "SEAMLESS" if extended_hours else "NORMAL"},
                                security_id, quantity, instruction)

    def bid(self, security_id: str) -> float | None:
        """The real-time best bid in any session: the newer of the regular quote's and the extended-hours quote's."""
        q = self._http.get("/marketdata/v1/quotes", {"symbols": security_id, "fields": "quote,extended"}).get(security_id, {})
        regular, extended = q.get("quote", {}), q.get("extended", {})
        quotes = [(regular.get("bidTime") or regular.get("quoteTime") or 0, regular.get("bidPrice")),
                  (extended.get("quoteTime") or 0, extended.get("bidPrice"))]
        bids = [(t, float(b)) for t, b in quotes if b and float(b) > 0]
        return max(bids)[1] if bids else None

    def _post_order(self, terms: dict[str, Any], symbol: str, quantity: float, instruction: str) -> str:
        location = self._http.post(f"/trader/v1/accounts/{self._hash}/orders", {
            **terms,
            "duration": "DAY",
            "orderStrategyType": "SINGLE",
            "orderLegCollection": [{"instruction": instruction, "quantity": int(abs(quantity)),
                                    "instrument": {"symbol": symbol, "assetType": "EQUITY"}}],
        })
        order_id = location.rstrip("/").rsplit("/", 1)[-1]
        if not order_id.isdigit():
            raise RuntimeError(f"order sent but no order id returned (Location: {location!r})")
        return order_id

    def cancel_all(self) -> None:
        """Cancel today's open stock orders (open option orders belong to the options side)."""
        for o in self._orders(self._clock() - timedelta(days=1)):
            if o.get("cancelable") and all(leg["instrument"].get("assetType") != "OPTION" for leg in o.get("orderLegCollection", [])):
                self._http.delete(f"/trader/v1/accounts/{self._hash}/orders/{o['orderId']}")

    def order_history(self, after: datetime) -> list[OrderRecord]:
        """Stock orders entered after `after`, oldest first (the live day calls it at the close)."""
        records = [
            _record(o) for o in self._orders(after)
            if o.get("orderLegCollection") and o["orderLegCollection"][0]["instrument"].get("assetType") != "OPTION"
            and _time(o["enteredTime"]) >= after
        ]
        return sorted(records, key=lambda r: r.submitted_at)

    def _orders(self, after: datetime) -> list[dict[str, Any]]:
        stamp = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return self._http.get(f"/trader/v1/accounts/{self._hash}/orders", {
            "fromEnteredTime": stamp(after), "toEnteredTime": stamp(self._clock() + timedelta(minutes=1)),
        }) or []


def _time(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z")  # e.g. 2026-12-22T11:59:59+0000


def _record(o: dict[str, Any]) -> OrderRecord:
    leg = o["orderLegCollection"][0]
    # A cancel is also reported as an EXECUTION activity (executionType CANCELED, legs priced 0): count fills only.
    executions = [x for a in o.get("orderActivityCollection", []) if a.get("executionType", "FILL") == "FILL"
                  for x in a.get("executionLegs", [])]
    filled = sum(float(x["quantity"]) for x in executions) or float(o.get("filledQuantity") or 0)
    price = sum(float(x["quantity"]) * float(x["price"]) for x in executions) / filled if executions and filled else None
    last = max((x["time"] for x in executions), default=None, key=lambda t: _time(t))
    return OrderRecord(
        id=str(o["orderId"]),
        symbol=leg["instrument"]["symbol"],
        side="buy" if leg["instruction"] in BUY_INSTRUCTIONS else "sell",
        quantity=float(o.get("quantity") or leg["quantity"]),
        filled_quantity=filled,
        fill_price=price,
        status=o["status"],
        submitted_at=_time(o["enteredTime"]).isoformat(),
        filled_at=_time(last).isoformat() if last else None,
    )


def _token_request(app_key: str, app_secret: str, form: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{API_URL}/v1/oauth/token", data=urllib.parse.urlencode(form).encode(), method="POST",
        headers={"Authorization": "Basic " + base64.b64encode(f"{app_key}:{app_secret}".encode()).decode(),
                 "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Schwab sign-in: {e.code} {e.read().decode(errors='replace')}") from None


def login() -> None:
    """Weekly sign-in: opens the browser; after approving, paste back the address it lands on (an error page
    at 127.0.0.1). Stores the refresh token and its issue time in the user env vars SCHWAB_REFRESH_TOKEN and
    SCHWAB_REFRESH_ISSUED (the token is never printed). Needs SCHWAB_APP_KEY and SCHWAB_APP_SECRET set first."""
    import webbrowser
    import winreg

    def user_env(name: str) -> str:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return str(winreg.QueryValueEx(key, name)[0]).strip()

    app_key, app_secret = user_env("SCHWAB_APP_KEY"), user_env("SCHWAB_APP_SECRET")
    print("Opening Schwab sign-in. After you approve, the browser shows an error page at 127.0.0.1: that's expected.")
    webbrowser.open(f"{API_URL}/v1/oauth/authorize?" + urllib.parse.urlencode({"client_id": app_key, "redirect_uri": CALLBACK}))
    landed = input("Paste the full address from the browser's address bar: ").strip()
    code = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(landed).query)).get("code")
    if not code:
        raise SystemExit("no code in that address; sign in again")
    reply = _token_request(app_key, app_secret, {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK})
    issued = datetime.now(timezone.utc)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "SCHWAB_REFRESH_TOKEN", 0, winreg.REG_SZ, reply["refresh_token"])
        winreg.SetValueEx(key, "SCHWAB_REFRESH_ISSUED", 0, winreg.REG_SZ, issued.isoformat(timespec="seconds"))
    print(f"Signed in. Refresh token stored; it expires {(issued + REFRESH_LIFETIME).astimezone():%a %Y-%m-%d %H:%M} (sign in again before then).")


if __name__ == "__main__":
    if sys.argv[1:] != ["login"]:
        raise SystemExit("usage: python -m ultralisk.execution.schwab login")
    login()
