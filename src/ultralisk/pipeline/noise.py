"""Noise-boundary momentum on one ETF (Zarattini, Aziz & Barbon 2024): the rule shared by the
backtest and live trading.

The "noise area" at minute k of the session is the average, over the previous `band_days`
sessions, of |price at minute k / that day's open - 1|. Bands: max(today's open, yesterday's
close) x (1 + noise) and min(...) x (1 - noise). Every `check_minutes` (10:00, 10:30 ... 15:30 on
a full day): go long above the upper band, short below the lower; a long exits when the price
falls below max(upper band, VWAP), a short when it rises above min(lower band, VWAP). Flat at the
close. Size, fixed for the day: min(max_leverage, target_vol / standard deviation of the
previous `vol_days` daily returns) of equity: longs in fractional shares, shorts in whole shares
(Alpaca doesn't sell fractional shares short).

Validated (trials 11, 14, 15) on QQQ long-short, 14 days / 30 minutes, max_leverage 1.

Optionally (`overnight` > 0, trial 25) the close becomes a buy of `overnight` x equity (fractional
shares), held until the next session's open: the overnight drift, which doesn't overlap the
intraday trading (its first check is 30 minutes after the open). Backtest only so far.
"""

import math
from dataclasses import dataclass
from datetime import time
from statistics import pstdev

Row = list[float] | None  # one minute: [open, high, low, close, volume], None if nothing traded


@dataclass(frozen=True)
class NoiseMomentum:
    name: str
    description: str
    symbol: str
    band_days: int = 14
    check_minutes: int = 30
    long_short: bool = True
    target_vol: float = 0.02
    vol_days: int = 14
    max_leverage: float = 1.0
    overnight: float = 0.0  # fraction of equity held long from the close to the next open (0: flat overnight)
    trade_symbol: str | None = None  # orders go to this fund instead of `symbol` (signals stay on `symbol`)
    overnight_exit: time | None = None  # ET time the overnight hold is sold pre-market (None: at the open)

    @property
    def traded(self) -> str:
        """The fund the orders buy and sell."""
        return self.trade_symbol or self.symbol

    @property
    def history_days(self) -> int:
        """Previous sessions the pre-market run needs."""
        return max(self.band_days, self.vol_days + 1)


@dataclass(frozen=True)
class Session:
    """One session of 1-minute prices: the first trade, and the close of every minute (carried
    forward over minutes with no trade; before the first trade, the first trade)."""

    open: float
    closes: list[float]

    @classmethod
    def from_rows(cls, rows: list[Row]) -> "Session | None":
        traded = [r for r in rows if r]
        if not traded:
            return None
        first = traded[0][0]
        closes: list[float] = []
        last = first
        for r in rows:
            last = r[3] if r else last
            closes.append(last)
        return cls(first, closes)

    @property
    def close(self) -> float:
        return self.closes[-1]


@dataclass(frozen=True)
class NoiseLevels:
    """What the pre-market run prepares for one day."""

    sigma: list[float]  # noise per minute of the session (NaN where no previous day reached it)
    prev_close: float
    daily_vol: float
    size: float  # fraction of equity to hold when in a position


def premarket_levels(strategy: NoiseMomentum, history: list[Session]) -> NoiseLevels:
    """From the previous sessions, oldest first (at least `strategy.history_days`)."""
    if len(history) < strategy.history_days:
        raise ValueError(f"need {strategy.history_days} previous sessions, got {len(history)}")
    band = history[-strategy.band_days:]
    sigma: list[float] = []
    for k in range(max(len(s.closes) for s in band)):
        moves = [abs(s.closes[k] / s.open - 1) for s in band if k < len(s.closes)]
        sigma.append(sum(moves) / len(moves))
    closes = [s.close for s in history[-strategy.vol_days - 1:]]
    vol = pstdev([b / a - 1 for a, b in zip(closes, closes[1:])])
    size = min(strategy.max_leverage, strategy.target_vol / vol) if vol > 0 else strategy.max_leverage
    return NoiseLevels(sigma, history[-1].close, vol, size)


def check_minutes(session_minutes: int, step: int) -> list[int]:
    """Minutes k whose close is checked; the decision is at the end of minute k (open + k + 1
    minutes) and fills in minute k + 1. The last check leaves at least one minute before the close."""
    return list(range(step - 1, session_minutes - 1, step))


def bands(levels: NoiseLevels, day_open: float, k: int) -> tuple[float, float]:
    sigma = levels.sigma[min(k, len(levels.sigma) - 1)]
    return max(day_open, levels.prev_close) * (1 + sigma), min(day_open, levels.prev_close) * (1 - sigma)


def decide(side: int, price: float, upper: float, lower: float, vwap: float, long_short: bool) -> int:
    """The position to hold (1 long, -1 short, 0 flat) after a check, given the current one."""
    if side == 1 and price < max(upper, vwap) or side == -1 and price > min(lower, vwap):
        side = 0
    if side == 0:
        if price > upper:
            return 1
        if long_short and price < lower:
            return -1
    return side


def vwap(rows: list[Row]) -> float | None:
    """Volume-weighted average of each minute's typical price (high + low + close) / 3."""
    pv = vol = 0.0
    for r in rows:
        if r and r[4] > 0:
            pv += (r[1] + r[2] + r[3]) / 3 * r[4]
            vol += r[4]
    return pv / vol if vol else None


SHARE_DECIMALS = 6  # fractional quantities, as Alpaca accepts them


def target_shares(side: int, size: float, equity: float, price: float, fractional: bool = True) -> float:
    """Shares for `size` x equity on `side`, rounded down: a long to 6 decimals (whole shares unless
    `fractional`), a short to whole shares."""
    n = size * equity / price
    if side > 0 and fractional:
        return math.floor(n * 10**SHARE_DECIMALS) / 10**SHARE_DECIMALS
    return side * math.floor(n)
