"""Intraday ranking of liquid stocks by distance below their own VWAP: edge per trade.

    python scripts/measure_vwap_rank.py [in_sample|validation|holdout]

Declared 2026-12-04 before any result was seen. Every 30 minutes from 10:00 to 30 minutes before
the close, rank the screened universe (S&P 500 / Nasdaq-100 members passing price >= $5, 20-day
dollar volume >= $50M and 20-day spread <= 5 bps, as of the previous close) by the last 1-minute
close divided by the day's VWAP so far, minus 1 (VWAP: typical price (high + low + close) / 3
weighted by volume, since the open). Buy the 10 lowest (furthest below VWAP), equal weight, at the
next minute's open; sell 30 minutes later at that minute's open (the day's last close for the
final window).

Hypothesis: stocks pushed furthest below their day's average traded price by order flow rebound
within half an hour (short-term liquidity reversal). Expected: a small positive excess over the
average screened stock (1-2 bps per trade before costs), below the ~3 bps round-trip cost, so
negative net, like the EMA crossover study.

Each 30-minute holding is counted as a round trip paying the stock's 20-day average quoted spread
(conservative: a name still in the bottom 10 at the next decision would really be kept; the share
of such repeats is reported). Reported: gross and net bps per trade, excess over the equal-weight
average of the screened universe over the same 30 minutes, t over days (each day's mean), by year,
by decision time. Logged as one "study".
"""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from study_data import load_daily, minute_bars, t_stat  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import AlpacaHistoryProvider  # noqa: E402

PICKS = 10
STEP = 30  # minutes between decisions, and the holding time
FIRST = 30  # first decision at 10:00


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    data = load_daily(provider, end)
    run = [t for t, d in enumerate(data.days) if start <= d <= end and t >= 20]

    daily_gross, daily_net, daily_excess = [], [], []
    by_year: dict[int, list[float]] = defaultdict(list)
    by_slot: dict[int, list[float]] = defaultdict(list)  # minutes after the open -> excess bps per window
    trades, repeats = 0, 0
    days_used = []
    for i, t in enumerate(run):
        bars = minute_bars(provider, data.days[t])
        if bars is None:
            continue
        screened, spread = data.screened(provider, t - 1)
        cols = [j for j in np.flatnonzero(screened) if bars.get(data.ticker[j])]
        syms = [data.ticker[j] for j in cols]
        if len(syms) < 50:
            continue
        n = max(len(bars[s]) for s in syms)
        cost = np.array([spread[j] for j in cols])
        O = np.full((len(syms), n), np.nan)
        H, L, Cl, V = O.copy(), O.copy(), O.copy(), np.zeros((len(syms), n))
        for a, s in enumerate(syms):
            for k, b in enumerate(bars[s]):
                if b:
                    O[a, k], H[a, k], L[a, k], Cl[a, k], V[a, k] = b
        tp = np.nan_to_num((H + L + Cl) / 3)
        with np.errstate(divide="ignore", invalid="ignore"):
            vwap = np.cumsum(tp * V, axis=1) / np.cumsum(V, axis=1)
        # Last close at or before each minute, and the first open at or after it.
        last_c = Cl.copy()
        for k in range(1, n):
            gap = np.isnan(last_c[:, k])
            last_c[gap, k] = last_c[gap, k - 1]
        next_o = O.copy()
        for k in range(n - 2, -1, -1):
            gap = np.isnan(next_o[:, k])
            next_o[gap, k] = next_o[gap, k + 1]
        day_close = last_c[:, -1]

        g_day, n_day, x_day = [], [], []
        previous: set[int] = set()
        for k in range(FIRST, n - STEP + 1, STEP):
            entry = next_o[:, k]
            exit_ = next_o[:, k + STEP] if k + STEP < n else day_close
            with np.errstate(divide="ignore", invalid="ignore"):
                dev = last_c[:, k - 1] / vwap[:, k - 1] - 1
                ret = exit_ / entry - 1
            ok = ~np.isnan(dev) & ~np.isnan(ret) & ~np.isnan(cost)
            if ok.sum() < 50:
                continue
            idx = np.flatnonzero(ok)
            picks = idx[np.argsort(dev[idx])[:PICKS]]
            avg = float(np.mean(ret[idx]))
            for a in picks:
                g = ret[a] * 1e4
                g_day.append(g)
                n_day.append(g - cost[a])
                x_day.append(g - avg * 1e4)
                by_slot[k].append(g - avg * 1e4)
            trades += len(picks)
            repeats += len(previous & set(picks.tolist()))
            previous = set(picks.tolist())
        if g_day:
            days_used.append(data.days[t])
            daily_gross.append(float(np.mean(g_day)))
            daily_net.append(float(np.mean(n_day)))
            daily_excess.append(float(np.mean(x_day)))
            by_year[data.days[t].year].append(float(np.mean(n_day)))
        if i % 250 == 0:
            print(f"  {data.days[t]}", flush=True)

    r = {
        "days": len(days_used), "trades": trades, "gross_bps": float(np.mean(daily_gross)), "gross_t": t_stat(daily_gross),
        "excess_bps": float(np.mean(daily_excess)), "excess_t": t_stat(daily_excess),
        "net_bps": float(np.mean(daily_net)), "net_t": t_stat(daily_net), "repeat_share": repeats / trades if trades else float("nan"),
        **{f"net_bps_{y}": float(np.mean(xs)) for y, xs in by_year.items()},
        **{f"excess_bps_{k}min": float(np.mean(xs)) for k, xs in sorted(by_slot.items())},
    }
    print(f"\nVWAP ranking, {days_used[0]} .. {days_used[-1]}, {r['days']} days, {trades} trades; bps per 30-minute trade, t over days")
    print(f"gross {r['gross_bps']:+.2f} (t {r['gross_t']:.1f})  excess vs universe {r['excess_bps']:+.2f} (t {r['excess_t']:.1f})  "
          f"net {r['net_bps']:+.2f} (t {r['net_t']:.1f})  repeats {r['repeat_share']:.0%}")
    print("net by year: " + "  ".join(f"{y} {np.mean(xs):+.1f}" for y, xs in sorted(by_year.items())))
    print("excess by decision time (minutes after the open): " + "  ".join(f"{k} {np.mean(xs):+.1f}" for k, xs in sorted(by_slot.items())))

    settings = {"picks": PICKS, "step_minutes": STEP, "first_decision": "10:00", "universe": "SPX+NDX screened (previous close)",
                "fill": "next 1-minute open", "cost": "20-day average quoted spread per round trip, every window"}
    log = trials.record_trial("study", "vwap_rank_stocks", start, end, settings, {"vwap_rank": r})
    print(trials.describe(log))


if __name__ == "__main__":
    main()
