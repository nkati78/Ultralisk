"""Minute-scale trading of the index ETFs (SPY, QQQ): four rules, each logged as its own trial.

    python scripts/measure_etf_scalping.py [in_sample|validation|holdout]

Declared 2026-12-05 before any result was seen. All rules use the 1-minute bars (market/stocks/bars1):
decide at a bar's close, fill at the next bar's open (the first one with a trade), one position at
a time, flat at the day's last 1-minute close. Each trade uses 100% of capital, unlevered. Cost per
round trip: the ETF's average quoted spread over the 20 days before (~0.4 bps SPY, ~0.6 bps QQQ).
Variants: long_short, and long_only (short signals stay flat).

1. orb_etf (Zarattini & Aziz 2023, opening-range breakout on QQQ, 2016-2023): the first 5-minute
   candle (09:30-09:35) sets the direction: long if it closed above its open, short if below, none
   if equal. Enter at 09:35. Stop at the opening range's low (long) or high (short); target 10x the
   entry-to-stop distance; else exit at the close. A bar that touches the stop exits at the stop (at
   the bar's open if it opened beyond it); stop is checked before target. The paper reports large
   gains on QQQ with risk-based sizing and up to 4x leverage (figures from memory). Our in-sample
   overlaps their sample, so a positive result here is a replication, not new evidence.
   Expected: positive on QQQ, about +1 to +3 bps a day before costs, unlevered; weaker on SPY.

2. noise_momentum_etf (Zarattini, Aziz & Barbon 2024, SPY 2007-2024, reported Sharpe ~1.3 with
   volatility-scaled sizing): the "noise area" at minute t is the average over the previous 14 days
   of |close at t / that day's open - 1|. Upper band = max(today's open, yesterday's close) x
   (1 + noise), lower band = min(...) x (1 - noise). Every 30 minutes (10:00, 10:30, ... 15:30):
   long above the upper band, short below the lower; a long exits when the price falls below
   max(upper band, VWAP), a short when it rises above min(lower band, VWAP). Unit sizing here (no
   volatility scaling). Expected: positive, about +1 to +2 bps a day before costs, Sharpe 0.5-1.0,
   best in volatile years (2020, 2022).

3. minute_reversion_etf: fade sharp 5-minute moves. From 09:45, when the last 5 minutes' return is
   beyond 2 standard deviations of 5-minute returns (non-overlapping, previous 20 days, first 15
   minutes of each day excluded), take the opposite side and hold 5 minutes (exit at the open 5
   bars after entry). Hypothesis: short-lived order-flow imbalances overshoot. Expected: gross near
   zero (0 to +0.5 bps per trade) and negative after costs, as the VWAP reversion study (trial 6).

4. ema_cross_1m_etf: 9- and 21-minute EMAs of the 1-minute closes (carried across days). Golden
   cross (9 crosses above 21): go long; death cross: exit the long (long_only) or reverse to short
   (long_short); flat at the close, re-enter only on a fresh cross. Hypothesis: minute-scale trends
   persist. Expected: many trades a day, gross per trade about zero (the 5-minute crossover study on
   Nasdaq-100 stocks, trial 2, found 0-1 bps), net negative.

Reported per rule, ETF and variant: trades a day, gross and net bps per trade, t over days (each
day's summed net bps), win rate, annual return and Sharpe of the daily P&L, max drawdown, net bps a
day by year, and net bps per trade on trend days (the top third of |open-to-close return|) vs the
rest.
"""

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from study_data import minute_bars, t_stat  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider  # noqa: E402

VARIANTS = ("long_only", "long_short")
OR_BARS, TARGET_R = 5, 10.0
NOISE_DAYS, NOISE_STEP = 14, 30
REV_DAYS, REV_Z, REV_START, REV_LOOK, REV_HOLD = 20, 2.0, 15, 5, 5
EMA_FAST, EMA_SLOW = 9, 21
FULL_DAY = 390


@dataclass
class Bars:
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray  # forward-filled closes
    v: np.ndarray
    next_o: np.ndarray  # first open at or after each minute

    @property
    def n(self) -> int:
        return len(self.c)

    @property
    def last(self) -> float:
        return float(self.c[-1])

    @property
    def first_open(self) -> float:
        return float(self.next_o[0])


def to_bars(row: list) -> Bars | None:
    o = np.array([b[0] if b else np.nan for b in row])
    if np.isnan(o).all():
        return None
    h = np.array([b[1] if b else np.nan for b in row])
    lo = np.array([b[2] if b else np.nan for b in row])
    c = np.array([b[3] if b else np.nan for b in row])
    v = np.array([b[4] if b else 0.0 for b in row])
    for k in range(1, len(c)):
        if np.isnan(c[k]):
            c[k] = c[k - 1]
    nxt = o.copy()
    for k in range(len(nxt) - 2, -1, -1):
        if np.isnan(nxt[k]):
            nxt[k] = nxt[k + 1]
    if np.isnan(c[0]):  # no trade in the first minute: back-fill from the first open
        first = np.flatnonzero(~np.isnan(c))[0]
        c[:first] = nxt[0]
    return Bars(o, h, lo, c, v, nxt)


Trade = tuple[float, int]  # gross return, side


def orb(days: list[Bars], i: int, long_short: bool, state: dict) -> list[Trade]:
    b = days[i]
    if b.n <= OR_BARS + 1 or np.isnan(b.next_o[OR_BARS]):
        return []
    move = b.c[OR_BARS - 1] - b.first_open
    side = 1 if move > 0 else (-1 if move < 0 and long_short else 0)
    if not side:
        return []
    entry = float(b.next_o[OR_BARS])
    stop = float(np.nanmin(b.lo[:OR_BARS]) if side == 1 else np.nanmax(b.h[:OR_BARS]))
    risk = (entry - stop) * side
    if risk <= 0:
        return []
    target = entry + side * TARGET_R * risk
    for k in range(OR_BARS, b.n):
        if np.isnan(b.h[k]):
            continue
        o = b.o[k] if not np.isnan(b.o[k]) else b.c[k]
        if side == 1:
            if b.lo[k] <= stop:
                return [(min(o, stop) / entry - 1, 1)]
            if b.h[k] >= target:
                return [(max(o, target) / entry - 1, 1)]
        else:
            if b.h[k] >= stop:
                return [(1 - max(o, stop) / entry, -1)]
            if b.lo[k] <= target:
                return [(1 - min(o, target) / entry, -1)]
    return [(side * (b.last / entry - 1), side)]


def vwap(b: Bars) -> np.ndarray:
    tp = np.nan_to_num((b.h + b.lo + b.c) / 3)
    with np.errstate(divide="ignore", invalid="ignore"):
        w = np.cumsum(tp * b.v) / np.cumsum(b.v)
    return np.where(np.isnan(w), b.c, w)


def noise_momentum(days: list[Bars], i: int, long_short: bool, state: dict,
                   noise_days: int = NOISE_DAYS, step: int = NOISE_STEP) -> list[Trade]:
    if i < noise_days:
        return []
    b = days[i]
    moves = np.full((noise_days, FULL_DAY), np.nan)
    for r, p in enumerate(days[i - noise_days:i]):
        moves[r, :p.n] = np.abs(p.c / p.first_open - 1)[:FULL_DAY]
    with np.errstate(invalid="ignore"):
        sigma = np.nanmean(moves[:, :b.n], axis=0)
    prev_close = days[i - 1].last
    upper = max(b.first_open, prev_close) * (1 + sigma)
    lower = min(b.first_open, prev_close) * (1 - sigma)
    w = vwap(b)
    trades: list[Trade] = []
    side, entry = 0, 0.0
    for k in range(step - 1, b.n - 1, step):
        c, fill = b.c[k], b.next_o[k + 1]
        if np.isnan(fill):
            break
        if side == 1 and c < max(upper[k], w[k]) or side == -1 and c > min(lower[k], w[k]):
            trades.append((side * (fill / entry - 1), side))
            side = 0
        if side == 0:
            if c > upper[k]:
                side, entry = 1, fill
            elif long_short and c < lower[k]:
                side, entry = -1, fill
    if side:
        trades.append((side * (b.last / entry - 1), side))
    return trades


def five_minute_returns(b: Bars) -> np.ndarray:
    k = np.arange(REV_START + REV_LOOK, b.n, REV_LOOK)
    return b.c[k] / b.c[k - REV_LOOK] - 1


def minute_reversion(days: list[Bars], i: int, long_short: bool, state: dict) -> list[Trade]:
    if i < REV_DAYS:
        return []
    sd = float(np.std(np.concatenate([five_minute_returns(p) for p in days[i - REV_DAYS:i]])))
    b = days[i]
    trades: list[Trade] = []
    k = REV_START
    while k + 1 + REV_HOLD < b.n:
        r = b.c[k] / b.c[k - REV_LOOK] - 1
        side = 1 if r < -REV_Z * sd else (-1 if long_short and r > REV_Z * sd else 0)
        entry, exit_ = b.next_o[k + 1], b.next_o[k + 1 + REV_HOLD]
        if side and not np.isnan(entry) and not np.isnan(exit_):
            trades.append((side * (exit_ / entry - 1), side))
            k += 1 + REV_HOLD
        else:
            k += 1
    return trades


def ema_cross(days: list[Bars], i: int, long_short: bool, state: dict) -> list[Trade]:
    """EMAs carry across days in `state` (one dict per ETF and variant, days visited in order)."""
    b = days[i]
    af, as_ = 2 / (EMA_FAST + 1), 2 / (EMA_SLOW + 1)
    fast, slow, diff = state.get("fast"), state.get("slow"), state.get("diff")
    trades: list[Trade] = []
    side, entry = 0, 0.0
    for k in range(b.n):
        c = b.c[k]
        if fast is None:
            fast = slow = c
        fast += af * (c - fast)
        slow += as_ * (c - slow)
        new = fast - slow
        if diff is not None and k + 1 < b.n and not np.isnan(b.next_o[k + 1]):
            fill = b.next_o[k + 1]
            if diff <= 0 < new:  # golden cross
                if side == -1:
                    trades.append((1 - fill / entry, -1))
                    side = 0
                if side == 0:
                    side, entry = 1, fill
            elif diff >= 0 > new:  # death cross
                if side == 1:
                    trades.append((fill / entry - 1, 1))
                    side = 0
                if side == 0 and long_short:
                    side, entry = -1, fill
        diff = new
    if side:
        trades.append((side * (b.last / entry - 1), side))
    state.update(fast=fast, slow=slow, diff=diff)
    return trades


RULES: dict[str, tuple[Callable[[list[Bars], int, bool, dict], list[Trade]], dict]] = {
    "orb_etf": (orb, {"opening_range_minutes": OR_BARS, "target_r": TARGET_R, "stop": "opening range low/high"}),
    "noise_momentum_etf": (noise_momentum, {"noise_days": NOISE_DAYS, "decision_every_minutes": NOISE_STEP,
                                            "exit": "back inside max/min(band, VWAP)", "sizing": "unit (no volatility scaling)"}),
    "minute_reversion_etf": (minute_reversion, {"lookback_minutes": REV_LOOK, "z": REV_Z, "sigma_days": REV_DAYS,
                                                "hold_minutes": REV_HOLD, "first_signal": "09:45"}),
    "ema_cross_1m_etf": (ema_cross, {"fast": EMA_FAST, "slow": EMA_SLOW, "emas": "1-minute closes, carried across days"}),
}


def report(name: str, rows: list[tuple[date, list[float], list[float], float]]) -> dict[str, float]:
    """rows: per day (day, net bps per trade, gross bps per trade, |open-to-close move|)."""
    net = [x for _, ns, _, _ in rows for x in ns]
    gross = [x for _, _, gs, _ in rows for x in gs]
    daily = np.array([sum(ns) for _, ns, _, _ in rows])
    nav = np.concatenate([[1.0], np.cumprod(1 + daily / 1e4)])
    cut = np.quantile([m for *_, m in rows], 2 / 3)
    trend = [x for _, ns, _, m in rows if m >= cut for x in ns]
    other = [x for _, ns, _, m in rows if m < cut for x in ns]
    nan = float("nan")
    r = {
        "days": len(rows), "trades": len(net), "trades_per_day": len(net) / len(rows),
        "gross_bps": float(np.mean(gross)) if gross else nan, "net_bps": float(np.mean(net)) if net else nan,
        "net_bps_per_day": float(daily.mean()), "t_daily": t_stat(daily), "win_rate": float(np.mean([x > 0 for x in net])) if net else nan,
        "annual_return": float(nav[-1] ** (252 / len(daily)) - 1),
        "sharpe": float(daily.mean() / daily.std() * np.sqrt(252)) if daily.std() > 0 else nan,
        "max_drawdown": float(np.min(nav / np.maximum.accumulate(nav) - 1)),
        "trend_days_net_bps": float(np.mean(trend)) if trend else nan, "other_days_net_bps": float(np.mean(other)) if other else nan,
    }
    by_year: dict[int, list[float]] = defaultdict(list)
    for (d, *_), x in zip(rows, daily):
        by_year[d.year].append(float(x))
    r |= {f"net_bps_per_day_{y}": float(np.mean(xs)) for y, xs in by_year.items()}
    print(f"{name:>16} {r['trades_per_day']:>6.2f} {r['gross_bps']:>7.2f} {r['net_bps']:>7.2f} {r['net_bps_per_day']:>7.2f} {r['t_daily']:>6.1f} "
          f"{r['win_rate']:>5.0%} {r['annual_return']:>7.1%} {r['sharpe']:>6.2f} {r['max_drawdown']:>7.1%} | {r['trend_days_net_bps']:>7.2f} {r['other_days_net_bps']:>7.2f}")
    print(f"{'':>16} net bps a day by year: " + "  ".join(f"{y} {np.mean(xs):+.1f}" for y, xs in sorted(by_year.items())))
    return r


def load_series(provider: AlpacaHistoryProvider, start: date, end: date
                ) -> tuple[list[date], dict[str, list[tuple[date, Bars]]], dict[date, dict]]:
    """Trading days from 60 calendar days before start (warm-up for the rolling windows and EMAs),
    each ETF's 1-minute bars per day, and each day's sampled spreads."""
    loaded = provider.trading_days(start - timedelta(days=60), end)
    series: dict[str, list[tuple[date, Bars]]] = defaultdict(list)
    for d in loaded:
        bars = minute_bars(provider, d)
        for e in MINUTE_ETFS:
            if bars and bars.get(e) and (b := to_bars(bars[e])) is not None:
                series[e].append((d, b))
    spreads = {d: provider._spreads.load(SPREAD_KIND, d) or {} for d in loaded}
    return loaded, series, spreads


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    loaded, series, spreads = load_series(provider, start, end)

    print(f"ETF minute-scale rules, {start} .. {end}; bps per trade unless noted; cost = 20-day average spread per round trip\n")
    header = (f"{'':>16} {'tr/day':>6} {'gross':>7} {'net':>7} {'net/day':>7} {'t(day)':>6} {'win':>5} {'%/yr':>7} {'Sharpe':>6} {'maxDD':>7} | "
              f"{'trend':>7} {'other':>7}")
    for rule, (fn, params) in RULES.items():
        print(f"== {rule}\n{header}")
        results: dict[str, dict[str, float]] = {}
        for e, seq in series.items():
            days = [b for _, b in seq]
            for v in VARIANTS:
                state: dict = {}
                rows = []
                for i, (d, b) in enumerate(seq):
                    trades = fn(days, i, v == "long_short", state)
                    if not start <= d <= end:
                        continue
                    past = [x for p in loaded[max(loaded.index(d) - 20, 0):loaded.index(d)] if (x := spreads[p].get(e)) is not None]
                    if not past:
                        continue
                    cost = float(np.mean(past))
                    rows.append((d, [g * 1e4 - cost for g, _ in trades], [g * 1e4 for g, _ in trades], abs(b.last / b.first_open - 1)))
                results[f"{e}_{v}"] = report(f"{e} {v}", rows)
        settings = {"etfs": list(MINUTE_ETFS), "variants": list(VARIANTS), "fill": "next 1-minute bar's open", "flat": "at the close",
                    "cost": "20-day average quoted spread per round trip", "sizing": "100% of capital per trade, unlevered", **params}
        log = trials.record_trial("study", rule, start, end, settings, results)
        print(trials.describe(log) + "\n")


if __name__ == "__main__":
    main()
