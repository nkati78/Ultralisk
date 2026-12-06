"""Intraday momentum on index ETFs (SPY, QQQ): does the first half-hour predict the last?

    python scripts/measure_intraday_momentum.py [in_sample|validation|holdout]

Hypothesis, declared 2026-12-04 before any result was seen (Gao, Han, Li & Zhou 2018, "Market
intraday momentum", SPY 1993-2013): the return from the previous close to 10:00 (the first
half-hour, overnight included) predicts the return over the last half-hour, positively. Their
explanation: traders who rebalance late in the day (hedging gamma, late-informed traders) push in
the morning's direction. They found an R^2 of about 1.6% and a timing return of about 6.7% a year
(~2.6 bps a day). Expected here: a positive slope, weaker than published (the effect has been
public since 2018), about +1 bp a day gross; stronger on days with a big first half-hour.

Rules, from the 1-minute bars (market/stocks/bars1): r_first = close at 10:00 / previous day's last
close - 1. Decide at the close of the bar ending 30 minutes before the close (15:30; 12:30 on early
closes), enter at the next bar's open, exit at the day's last 1-minute close (a market-on-close
order). "long_short": long if r_first > 0, short if < 0. "long_only": long if r_first > 0, else
flat (the account can't short). Cost per round trip: the ETF's average quoted spread over the 20
days before (two half-spreads, the backtest's cost model; sampled 3 times a day). t-stats over days
(one trade a day, independent). Also reported: the regression slope of the last half-hour on
r_first and on the half-hour before the last (r_12, the paper's second predictor), and the rule by
tercile of |r_first|. Logged to the research trial log as one "study".
"""

import argparse
import math
from collections import defaultdict
from statistics import mean, stdev

import numpy as np

from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import MINUTE_BARS_DIR, MINUTE_ETFS, AlpacaHistoryProvider, _load
from ultralisk.pipeline.strategy import ADV_DAYS

FIRST_BARS = 30  # 09:30-10:00
LAST_BARS = 30  # the last half-hour


def last_close(row: list, end: int) -> float | None:
    """Close of the last bar with a trade among bars [0, end)."""
    return next((b[3] for b in reversed(row[:end]) if b), None)


def first_open(row: list, start: int) -> float | None:
    return next((b[0] for b in row[start:] if b), None)


def t_stat(xs: list[float]) -> float:
    return mean(xs) / (stdev(xs) / math.sqrt(len(xs))) if len(xs) > 1 and stdev(xs) > 0 else float("nan")


def ols_t(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Slope, its t-stat and R^2 of y on x (with intercept)."""
    xc, yc = x - x.mean(), y - y.mean()
    slope = float(xc @ yc / (xc @ xc))
    resid = yc - slope * xc
    se = math.sqrt(float(resid @ resid) / (len(x) - 2) / float(xc @ xc))
    return slope, slope / se, 1 - float(resid @ resid) / float(yc @ yc)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    days = provider.trading_days(start, end)
    rows: dict[str, list[tuple]] = defaultdict(list)  # etf -> (day, r_first, r_12, r_last, cost_bps)
    previous = None
    for day in days:
        bars = _load(provider._cache / MINUTE_BARS_DIR / f"{day.isoformat()}.json.gz")
        if bars is None:
            previous = None
            continue
        for etf in MINUTE_ETFS:
            row = bars.get(etf)
            prev_row = previous.get(etf) if previous else None
            if not row or not prev_row:
                continue
            n = len(row)
            prev_close = last_close(prev_row, len(prev_row))
            at_10 = last_close(row, FIRST_BARS)
            decide = last_close(row, n - LAST_BARS)
            before = last_close(row, n - 2 * LAST_BARS)
            entry = first_open(row, n - LAST_BARS)
            exit_ = last_close(row, n)
            if None in (prev_close, at_10, decide, before, entry, exit_):
                continue
            cost = provider.spreads([etf], provider.previous_trading_day(day), ADV_DAYS)[etf]
            if not cost:
                continue
            rows[etf].append((day, at_10 / prev_close - 1, decide / before - 1, exit_ / entry - 1, mean(cost)))
        previous = bars

    results: dict[str, dict[str, float]] = {}
    print(f"Intraday momentum, {start} .. {end}; bps per day; cost = 20-day average spread per round trip\n")
    for etf in MINUTE_ETFS:
        data = rows[etf]
        if len(data) < 30:
            print(f"{etf}: only {len(data)} days")
            continue
        r1 = np.array([r[1] for r in data])
        r12 = np.array([r[2] for r in data])
        rl = np.array([r[3] for r in data])
        cost = np.array([r[4] for r in data])
        slope1, t1, r2_1 = ols_t(r1, rl)
        slope12, t12, _ = ols_t(r12, rl)
        res: dict[str, float] = {"days": len(data), "cost_bps": float(cost.mean()), "slope_first": slope1, "t_first": t1, "r2_first": r2_1,
                                 "slope_r12": slope12, "t_r12": t12, "hold_last_half_hour_bps": float(rl.mean() * 1e4)}
        print(f"{etf}: {len(data)} days, {data[0][0]} .. {data[-1][0]}")
        print(f"  last half-hour on r_first: slope {slope1:.4f} (t {t1:.1f}), R^2 {r2_1:.2%}; on r_12: slope {slope12:.4f} (t {t12:.1f})")
        print(f"  average round-trip cost {cost.mean():.2f} bps")
        print(f"  always long the last half-hour: {rl.mean() * 1e4:+.2f} bps/day")
        print(f"  {'rule':>10} {'trades':>6} {'gross':>7} {'t':>5} {'net':>7} {'t':>5} {'hit':>5} {'net %/yr':>8} {'Sharpe':>6}")
        for rule in ("long_short", "long_only"):
            pos = np.sign(r1) if rule == "long_short" else (r1 > 0).astype(float)
            traded = pos != 0
            gross = pos * rl * 1e4
            net = gross - cost * traded
            daily = list(net)
            hit = float((gross[traded] > 0).mean())
            sharpe = mean(daily) / stdev(daily) * math.sqrt(252)
            res |= {f"{rule}_gross_bps": float(gross.mean()), f"{rule}_gross_t": t_stat(list(gross)),
                    f"{rule}_net_bps": float(net.mean()), f"{rule}_net_t": t_stat(daily), f"{rule}_hit": hit,
                    f"{rule}_net_annual": float(net.mean()) * 252 / 1e4, f"{rule}_sharpe": sharpe}
            print(f"  {rule:>10} {int(traded.sum()):>6} {gross.mean():>7.2f} {t_stat(list(gross)):>5.1f} {net.mean():>7.2f} "
                  f"{t_stat(daily):>5.1f} {hit:>5.0%} {net.mean() * 252 / 100:>7.1f}% {sharpe:>6.2f}")

        cuts = np.quantile(np.abs(r1), [1 / 3, 2 / 3])
        tercile = np.digitize(np.abs(r1), cuts)
        print("  long_short gross by |r_first| tercile: " + "  ".join(
            f"{name} {np.mean(np.sign(r1[tercile == k]) * rl[tercile == k]) * 1e4:+.2f} (t {t_stat(list(np.sign(r1[tercile == k]) * rl[tercile == k] * 1e4)):.1f})"
            for k, name in enumerate(("small", "mid", "big"))))
        for k, name in enumerate(("small", "mid", "big")):
            res[f"long_short_gross_bps_{name}_first"] = float(np.mean(np.sign(r1[tercile == k]) * rl[tercile == k]) * 1e4)

        by_year: dict[int, list[float]] = defaultdict(list)
        for (day, *_), g in zip(data, np.sign(r1) * rl * 1e4):
            by_year[day.year].append(float(g))
        print("  long_short gross bps by year: " + "  ".join(f"{y} {mean(v):+.1f}" for y, v in sorted(by_year.items())))
        res |= {f"long_short_gross_bps_{y}": mean(v) for y, v in by_year.items()}
        results[etf] = res
        print()

    settings = {"etfs": list(MINUTE_ETFS), "first_bars": FIRST_BARS, "last_bars": LAST_BARS, "cost": "20-day average quoted spread per round trip",
                "rules": ["long_short", "long_only"]}
    log = trials.record_trial("study", "intraday_momentum_etf", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
