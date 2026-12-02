"""Alpaca as the broker: account state, positions, and market orders. Paper trading unless
ALPACA_PAPER_TRADE=false.
"""

from dataclasses import dataclass
from typing import Any

from ultralisk.data.alpaca import AlpacaCredentials


@dataclass(frozen=True)
class AccountSummary:
    equity: float
    cash: float
    buying_power: float
    pattern_day_trader: bool  # True means the broker may block intraday round trips under the old $25k rule


class AlpacaBroker:
    def __init__(self, trading_client: Any) -> None:
        self._client = trading_client

    @classmethod
    def from_env(cls) -> "AlpacaBroker":
        from alpaca.trading.client import TradingClient

        creds = AlpacaCredentials.from_env()
        return cls(TradingClient(creds.api_key, creds.secret_key, paper=creds.paper))

    def account(self) -> AccountSummary:
        a = self._client.get_account()
        return AccountSummary(
            equity=float(a.equity),
            cash=float(a.cash),
            buying_power=float(a.buying_power),
            pattern_day_trader=bool(a.pattern_day_trader),
        )

    def positions(self) -> dict[str, float]:
        """Shares held per symbol."""
        return {p.symbol: float(p.qty) for p in self._client.get_all_positions()}

    def submit(self, security_id: str, quantity: float) -> str:
        """Market order for `quantity` shares (negative = sell), good for the day. Fractional
        quantities are allowed. Returns the broker's order id.

        Long-only: a sell larger than the shares held raises ValueError, because in a margin
        account the broker would otherwise open a short position.
        """
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        if quantity < 0 and -quantity > self.positions().get(security_id, 0.0) + 1e-9:
            raise ValueError(f"sell of {-quantity} {security_id} exceeds holding; short selling is not allowed")
        order = self._client.submit_order(MarketOrderRequest(
            symbol=security_id,
            qty=abs(quantity),
            side=OrderSide.BUY if quantity > 0 else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
        ))
        return str(order.id)

    def cancel_all(self) -> None:
        self._client.cancel_orders()
