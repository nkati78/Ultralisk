from dataclasses import dataclass, field


@dataclass
class Portfolio:
    """Holdings in shares plus cash. Weights are derived from live prices, so they drift as prices move."""

    cash: float
    shares: dict[str, float] = field(default_factory=dict)

    def value(self, prices: dict[str, float]) -> float:
        return self.cash + sum(q * prices[sid] for sid, q in self.shares.items())

    def weights(self, prices: dict[str, float]) -> dict[str, float]:
        nav = self.value(prices)
        return {sid: q * prices[sid] / nav for sid, q in self.shares.items()}

    def trade(self, security_id: str, quantity: float, price: float, cost_bps: float = 0.0) -> None:
        """Buy (quantity > 0) or sell (quantity < 0) at `price`, paying `cost_bps` on the notional.

        Long-only: selling more shares than are held raises ValueError.
        """
        position = self.shares.get(security_id, 0.0) + quantity
        if position < -1e-9:
            raise ValueError(f"sell of {-quantity} {security_id} exceeds holding; short selling is not allowed")
        notional = quantity * price
        self.cash -= notional + abs(notional) * cost_bps / 10_000
        if abs(position) < 1e-9:
            self.shares.pop(security_id, None)
        else:
            self.shares[security_id] = position
