"""Broker fees charged per fill in backtests, on top of the spread cost."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

# A broker's per-share clearing fee (TradeStation's, the live broker 2026-12-21..28, from its pricing page): $ per share by the tier's
# monthly share volume. Passing a threshold upgrades the tier for the rest of that month and all of the next
# ("if you trade 1,000,002 shares by August 10, you will be upgraded to Tier 3 for the remainder of August and
# September"); a month's rate is the better of last month's total's tier and this month's so far. Tier 1 to start.
CLEARING_FEE_TIERS: tuple[tuple[float, float], ...] = (
    (0, 0.003),
    (100_000, 0.002),
    (1_000_000, 0.001),
    (10_000_000, 0.0),
)
# TQQQ's price on 2026-12-21. The cache's prices are split-adjusted, so a share count
# taken from them would overstate the shares traded in early years: shares are counted as notional / this price.
TQQQ_REFERENCE_PRICE = 54.2799


@dataclass
class TieredShareFee:
    """Per-share fee whose rate falls with this or last calendar month's share volume."""

    tiers: tuple[tuple[float, float], ...] = CLEARING_FEE_TIERS  # (shares a month from, $ a share), ascending
    reference_price: float = TQQQ_REFERENCE_PRICE
    _month: tuple[int, int] | None = field(default=None, repr=False)
    _shares: float = field(default=0.0, repr=False)
    _floor: float = field(default=-1.0, repr=False)  # the rate last month's total earned

    def rate(self, shares: float) -> float:
        return [r for start, r in self.tiers if shares > start or start == 0][-1]

    def charge(self, day: date, notional: float) -> float:
        """Dollars charged for a fill of `notional` on `day`; counts its shares toward the month."""
        month = (day.year, day.month)
        if month != self._month:
            self._floor = self.tiers[0][1] if self._month is None else self.rate(self._shares)
            self._month, self._shares = month, 0.0
        shares = abs(notional) / self.reference_price
        rate = min(self._floor, self.rate(self._shares))  # the fill that crosses a threshold still pays the old rate
        self._shares += shares
        return shares * rate
