"""Alpaca as the broker: account state, positions, and market orders. Paper trading only.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ultralisk.data.alpaca import AlpacaCredentials


@dataclass(frozen=True)
class AccountSummary:
    equity: float
    cash: float
    buying_power: float
    pattern_day_trader: bool  # True means the broker may block intraday round trips under the old $25k rule


@dataclass(frozen=True)
class OrderRecord:
    """An order as the broker recorded it, including how (and whether) it filled."""

    id: str
    symbol: str
    side: str  # "buy" or "sell"
    quantity: float
    filled_quantity: float
    fill_price: float | None  # average fill price; None if nothing filled
    status: str
    submitted_at: str
    filled_at: str | None


ORDERS_PER_PAGE = 500  # Alpaca's maximum


class AlpacaBroker:
    fractional = True

    def __init__(self, trading_client: Any) -> None:
        self._client = trading_client

    @classmethod
    def from_env(cls) -> "AlpacaBroker":
        from alpaca.trading.client import TradingClient

        creds = AlpacaCredentials.from_env()
        return cls(TradingClient(creds.api_key, creds.secret_key, paper=True))  # real money trades at Schwab only

    def account(self) -> AccountSummary:
        a = self._client.get_account()
        return AccountSummary(
            equity=float(a.equity),
            cash=float(a.cash),
            buying_power=float(a.buying_power),
            pattern_day_trader=bool(a.pattern_day_trader),
        )

    def positions(self) -> dict[str, float]:
        """Shares held per symbol (stocks and ETFs only: option positions belong to the options side)."""
        return {p.symbol: float(p.qty) for p in self._client.get_all_positions() if not _is_option(p.asset_class)}

    def submit(self, security_id: str, quantity: float, allow_short: bool = False) -> str:
        """Market order for `quantity` shares (negative = sell), good for the day. Fractional
        quantities are allowed (whole shares only for short sales). Returns the broker's order id.

        Unless `allow_short`, a sell larger than the shares held raises ValueError, because in a
        margin account the broker would otherwise open a short position. An order may not cross
        zero (long to short or back): close first, then open.
        """
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        if not allow_short and quantity < 0 and -quantity > self.positions().get(security_id, 0.0) + 1e-9:
            raise ValueError(f"sell of {-quantity} {security_id} exceeds holding; short selling is not allowed")
        order = self._client.submit_order(MarketOrderRequest(
            symbol=security_id,
            qty=abs(quantity),
            side=OrderSide.BUY if quantity > 0 else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
        ))
        return str(order.id)

    def submit_limit(self, security_id: str, quantity: float, limit_price: float, extended_hours: bool = False) -> str:
        """Limit order for `quantity` shares (negative = sell), good for the day; with `extended_hours` it can
        fill in the pre-market and after-hours sessions (Alpaca: limit orders only, from 04:00 ET)."""
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest

        order = self._client.submit_order(LimitOrderRequest(
            symbol=security_id,
            qty=abs(quantity),
            side=OrderSide.BUY if quantity > 0 else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            limit_price=round(limit_price, 2),
            extended_hours=extended_hours,
        ))
        return str(order.id)

    def bid(self, security_id: str) -> float | None:
        """None: the free data plan has no real-time quote before the open (IEX's first TQQQ trade on
        2026-12-14 was at 08:10; SIP is 15 minutes late), so a pre-market sale is left to the open."""
        return None

    def cancel_all(self) -> None:
        """Cancel open stock orders (open option orders belong to the options side)."""
        self._cancel_open(options=False)

    def _cancel_open(self, options: bool) -> None:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        for o in self._client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=ORDERS_PER_PAGE)):
            is_option = _is_option(o.asset_class) or str(getattr(getattr(o, "order_class", None), "value", "")) == "mleg"  # spreads carry no asset class
            if is_option == options:
                self._client.cancel_order_by_id(o.id)

    def order_history(self, after: datetime) -> list[OrderRecord]:
        """Every order submitted after `after`, oldest first, paging through Alpaca's 500 limit."""
        from alpaca.common.enums import Sort
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        records: dict[str, OrderRecord] = {}
        while True:
            page = self._client.get_orders(GetOrdersRequest(
                status=QueryOrderStatus.ALL, after=after, direction=Sort.ASC, limit=ORDERS_PER_PAGE,
            ))
            for o in page:
                records[str(o.id)] = OrderRecord(
                    id=str(o.id),
                    symbol=o.symbol,
                    side=o.side.value,
                    quantity=float(o.qty),
                    filled_quantity=float(o.filled_qty or 0),
                    fill_price=float(o.filled_avg_price) if o.filled_avg_price else None,
                    status=o.status.value,
                    submitted_at=o.submitted_at.isoformat(),
                    filled_at=o.filled_at.isoformat() if o.filled_at else None,
                )
            if len(page) < ORDERS_PER_PAGE:
                return list(records.values())
            after = page[-1].submitted_at


def _is_option(asset_class: Any) -> bool:
    return str(getattr(asset_class, "value", asset_class)) == "us_option"
