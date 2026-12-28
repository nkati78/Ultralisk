"""Alpaca for live options trading: option positions and orders, and live option chains and prices.

Credentials: ALPACA_OPTIONS_API_KEY / ALPACA_OPTIONS_SECRET_KEY if set
(a separate paper account keeps options P&L apart from stocks), else the ALPACA_* keys. In a shared
account the two sides never touch each other's positions or open orders. The paper account needs
options level 2 (buy calls and puts) or 3 (spreads); Alpaca's default paper account has level 3.

Live option prices come from the free "indicative" feed (OPRA needs a subscription): quote
midpoints, which Alpaca derives from the real market but does not guarantee.
"""

import math
from datetime import date, datetime, timedelta
from typing import Any

from ultralisk.data.alpaca import AlpacaCredentials
from ultralisk.execution.alpaca import AccountSummary, AlpacaBroker, OrderRecord
from ultralisk.options.contracts import parse
from ultralisk.options.strategy import Ticket

CREDENTIALS_PREFIX = "ALPACA_OPTIONS"
SYMBOLS_PER_REQUEST = 100


class AlpacaOptionsBroker:
    def __init__(self, trading_client: Any) -> None:
        self._client = trading_client
        self._stocks = AlpacaBroker(trading_client)  # shared account calls

    @classmethod
    def from_env(cls) -> "AlpacaOptionsBroker":
        from alpaca.trading.client import TradingClient

        c = AlpacaCredentials.from_env(CREDENTIALS_PREFIX)
        return cls(TradingClient(c.api_key, c.secret_key, paper=True))  # real money trades at Schwab only

    def account(self) -> AccountSummary:
        return self._stocks.account()

    def options_level(self) -> int:
        return int(getattr(self._client.get_account(), "options_trading_level", 0) or 0)

    def positions(self) -> dict[str, int]:
        """Contracts held per OCC symbol (negative = short)."""
        return {p.symbol: int(float(p.qty)) for p in self._client.get_all_positions() if str(getattr(p.asset_class, "value", p.asset_class)) == "us_option"}

    def submit(self, ticket: Ticket, limit_price: float | None = None) -> str:
        """One day order: a single contract, or a multi-leg order (ratios reduced by their common
        factor) for a spread. Market unless `limit_price` (net debit > 0, credit < 0 for multi-leg)."""
        from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, OptionLegRequest

        if not ticket or any(o.quantity == 0 for o in ticket):
            raise ValueError("a ticket needs orders with nonzero quantities")
        side = lambda q: OrderSide.BUY if q > 0 else OrderSide.SELL  # noqa: E731
        common: dict[str, Any] = {"time_in_force": TimeInForce.DAY}
        if len(ticket) == 1:
            o = ticket[0]
            common |= {"symbol": o.symbol, "qty": abs(o.quantity), "side": side(o.quantity)}
        else:
            g = math.gcd(*(abs(o.quantity) for o in ticket))
            common |= {"qty": g, "order_class": OrderClass.MLEG,
                       "legs": [OptionLegRequest(symbol=o.symbol, ratio_qty=abs(o.quantity) // g, side=side(o.quantity)) for o in ticket]}
        request = LimitOrderRequest(limit_price=round(abs(limit_price) if len(ticket) == 1 else limit_price, 2), **common) \
            if limit_price is not None else MarketOrderRequest(**common)
        return str(self._client.submit_order(request).id)

    def cancel_all(self) -> None:
        """Cancel open option orders only."""
        self._stocks._cancel_open(options=True)  # noqa: SLF001

    def order_history(self, after: datetime) -> list[OrderRecord]:
        """Option orders submitted after `after`."""
        return [o for o in self._stocks.order_history(after) if _is_occ(o.symbol)]


class AlpacaOptionsData:
    """Live option chains (listed contracts near the money) and prices."""

    def __init__(self, trading_client: Any, option_client: Any) -> None:
        self._trading, self._options = trading_client, option_client

    @classmethod
    def from_env(cls) -> "AlpacaOptionsData":
        from alpaca.data.historical.option import OptionHistoricalDataClient
        from alpaca.trading.client import TradingClient

        c = AlpacaCredentials.from_env(CREDENTIALS_PREFIX)
        return cls(TradingClient(c.api_key, c.secret_key, paper=True), OptionHistoricalDataClient(c.api_key, c.secret_key))

    def chain(self, underlying: str, today: date, price: float, max_dte: int, band: float) -> dict[date, dict[str, list[float]]]:
        """Active contracts expiring within `max_dte` calendar days, strikes within `band` of `price`
        (whole and half dollars, as in the backtest cache)."""
        from alpaca.trading.requests import GetOptionContractsRequest

        out: dict[date, dict[str, list[float]]] = {}
        token = None
        while True:
            r = self._trading.get_option_contracts(GetOptionContractsRequest(
                underlying_symbols=[underlying], expiration_date_gte=today, expiration_date_lte=today + timedelta(days=max_dte),
                strike_price_gte=str(price * (1 - band)), strike_price_lte=str(price * (1 + band)), limit=10000, page_token=token,
            ))
            for c in r.option_contracts or []:
                k = float(c.strike_price)
                if c.root_symbol == underlying and k * 2 == int(k * 2):
                    out.setdefault(c.expiration_date, {"call": [], "put": []})[c.type.value].append(k)
            token = r.next_page_token
            if not token:
                break
        return {e: {kind: sorted(set(ks)) for kind, ks in sides.items()} for e, sides in sorted(out.items())}

    def prices(self, symbols: list[str]) -> dict[str, float]:
        """Quote midpoints from the indicative feed; a one-sided quote uses its side."""
        from alpaca.data.enums import OptionsFeed
        from alpaca.data.requests import OptionLatestQuoteRequest

        out: dict[str, float] = {}
        for i in range(0, len(symbols), SYMBOLS_PER_REQUEST):
            quotes = self._options.get_option_latest_quote(OptionLatestQuoteRequest(symbol_or_symbols=symbols[i:i + SYMBOLS_PER_REQUEST], feed=OptionsFeed.INDICATIVE))
            for s, q in quotes.items():
                bid, ask = float(q.bid_price or 0), float(q.ask_price or 0)
                if bid > 0 and ask >= bid:
                    out[s] = (bid + ask) / 2
                elif ask > 0 or bid > 0:
                    out[s] = ask or bid
        return out


def _is_occ(symbol: str) -> bool:
    try:
        parse(symbol)
        return len(symbol) > 15
    except (ValueError, IndexError):
        return False
