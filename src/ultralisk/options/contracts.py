"""Option contracts: OCC symbols, expiry-day rules, and Black-Scholes pricing helpers."""

import math
from dataclasses import dataclass
from datetime import date

MULTIPLIER = 100  # shares per contract
# Alpaca's expiry-day rules for broad-based ETFs (SPY, QQQ): opening orders in contracts expiring
# that day are rejected after 15:30, and at-risk expiring positions may be auto-liquidated from 15:45.
# The backtest and live runner both stop opening them 30 minutes before the close and close them 20
# minutes before it (also on 13:00 early closes, where Alpaca's exact times are not documented).
OPEN_CUTOFF_MINUTES = 30
EXPIRY_EXIT_MINUTES = 20
RATE = 0.05  # risk-free rate for Black-Scholes (US T-bills, 2024-2026: about 4-5%)


@dataclass(frozen=True)
class Contract:
    underlying: str
    expiry: date
    kind: str  # "call" or "put"
    strike: float

    @property
    def symbol(self) -> str:
        """OCC symbol, e.g. QQQ240603C00450000."""
        return f"{self.underlying}{self.expiry:%y%m%d}{'C' if self.kind == 'call' else 'P'}{round(self.strike * 1000):08d}"

    def intrinsic(self, price: float) -> float:
        return max(price - self.strike, 0.0) if self.kind == "call" else max(self.strike - price, 0.0)


def parse(symbol: str) -> Contract:
    """The inverse of Contract.symbol."""
    root, rest = symbol[:-15], symbol[-15:]
    return Contract(root, date(2000 + int(rest[:2]), int(rest[2:4]), int(rest[4:6])), "call" if rest[6] == "C" else "put", int(rest[7:]) / 1000)


def _norm(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(kind: str, s: float, k: float, t: float, vol: float, rate: float = RATE) -> float:
    """Black-Scholes value of a European option (a fair approximation for short-dated ETF options).
    `t` in years."""
    if t <= 0 or vol <= 0:
        return max(s - k, 0.0) if kind == "call" else max(k - s, 0.0)
    d1 = (math.log(s / k) + (rate + vol * vol / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    if kind == "call":
        return s * _norm(d1) - k * math.exp(-rate * t) * _norm(d2)
    return k * math.exp(-rate * t) * _norm(-d2) - s * _norm(-d1)


def implied_vol(kind: str, price: float, s: float, k: float, t: float, rate: float = RATE) -> float | None:
    """The volatility at which bs_price matches `price` (bisection); None if none in 1%..500% does."""
    lo, hi = 0.01, 5.0
    if t <= 0 or not bs_price(kind, s, k, t, lo, rate) <= price <= bs_price(kind, s, k, t, hi, rate):
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if bs_price(kind, s, k, t, mid, rate) < price else (lo, mid)
    return (lo + hi) / 2


def bs_delta(kind: str, s: float, k: float, t: float, vol: float, rate: float = RATE) -> float:
    if t <= 0 or vol <= 0:
        itm = s > k if kind == "call" else s < k
        return (1.0 if kind == "call" else -1.0) if itm else 0.0
    d1 = (math.log(s / k) + (rate + vol * vol / 2) * t) / (vol * math.sqrt(t))
    return _norm(d1) if kind == "call" else _norm(d1) - 1


def years_to_expiry(today: date, minute: int, expiry: date, session_minutes: int) -> float:
    """Calendar time from `minute` of today's session to the expiry day's close, in years."""
    return ((expiry - today).days * 1440 + session_minutes - minute) / 525_600
