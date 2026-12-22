"""Broker fees charged per fill in backtests, on top of the spread cost."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

# TradeStation's US stock/ETF clearing fee (2026-12-22, from its pricing page): $ per share by the tier's
# monthly share volume. A month's tier is set by the shares traded the month before; the first month is tier 1.
TRADESTATION_TIERS: tuple[tuple[float, float], ...] = (
    (0, 0.003),
    (100_000, 0.002),
    (1_000_000, 0.001),
    (10_000_000, 0.0),
)
# TQQQ's price on the first real fill (2026-12-21). The cache's prices are split-adjusted, so a share count
# taken from them would overstate the shares traded in early years: shares are counted as notional / this price.
TQQQ_REFERENCE_PRICE = 54.2799


@dataclass
class TieredShareFee:
    """Per-share fee whose rate falls with last calendar month's share volume."""

    tiers: tuple[tuple[float, float], ...] = TRADESTATION_TIERS  # (shares a month from, $ a share), ascending
    reference_price: float = TQQQ_REFERENCE_PRICE
    _month: tuple[int, int] | None = field(default=None, repr=False)
    _shares: float = field(default=0.0, repr=False)
    _rate: float = field(default=-1.0, repr=False)

    def rate(self, shares_last_month: float) -> float:
        return [r for start, r in self.tiers if shares_last_month > start or start == 0][-1]

    def charge(self, day: date, notional: float) -> float:
        """Dollars charged for a fill of `notional` on `day`; counts its shares toward the month."""
        month = (day.year, day.month)
        if month != self._month:
            self._rate = self.tiers[0][1] if self._month is None else self.rate(self._shares)
            self._month, self._shares = month, 0.0
        shares = abs(notional) / self.reference_price
        self._shares += shares
        return shares * self._rate
