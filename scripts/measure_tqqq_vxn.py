"""TQQQ Tidewater with the overnight hold shrunk when the Nasdaq-100's expected volatility is high (stock trial 48).

    python scripts/download_fred.py                 # VXNCLS, once
    python scripts/measure_tqqq_vxn.py [--start 2016-04-01] [--end 2025-12-31] [--out trial48_vxn.txt]

Declared 2026-12-14 before any result was seen; the idea (shrink or skip the hold when VXN is high) is the
user's, the exact rule was fixed here before running. VXN is the Nasdaq-100's VIX: the 30-day volatility
priced into its options. The overnight TQQQ hold carries about 3x QQQ's overnight gap risk, and gaps are
largest when expected volatility is high. Volatility-managed portfolios (Moreira & Muir 2017) hold less
when volatility is high and find a higher Sharpe, because expected return doesn't rise as fast as risk.
Hypothesis: shrinking the hold in proportion to VXN lowers its risk by more than its return.

Rule: the hold bought one minute before the close is w x 100% of equity instead of 100%, with
w = min(1, median VXN close over the previous 252 days / the latest VXN close), both known at 15:59
(the latest close is the previous trading day's: today's VXN close comes after 16:00). Scaling by VXN's
own past year rather than a fixed level avoids choosing a number after seeing the data. Morning exit:
07:00 (trial 42's), the rest of the equity in cash overnight (no interest). Costs: half TQQQ's quoted
spread on the w traded, as trial 42. Day leg = TQQQ Tidewater flat overnight, unchanged.

Expected (before running): w below 1 on about half the nights (VXN above its 1-year median), down to
~0.4 in 2020 and 2022; compounded return 5-15 points below the plain 07:00 exit (69%) because the hold is
smaller on average and high-volatility nights also carry the biggest rebounds; Sharpe +0.05 to +0.15;
worst drawdown 10+ points smaller. Pass (as trials 43-47, the user judging on real return): compounded
annual return above the plain 07:00 exit's in the same run, Sharpe no more than 0.2 below it. Expected
to fail that on return while improving risk; a result to weigh, not a rule to adopt on its own.

Output also saved to <data dir>/research/trial48_vxn.txt (or --out).

Trial 50 (declared 2026-12-15, before running): this script unchanged over 2026-01-01..2026-12-01
(--out trial50_vxn_2026.txt), after topping up TQQQ's extended-hours bars and spreads for 2026, to put the
07:00 exits next to trial 49's 2026 check of the 09:30 versions (plain 63.3%, VXN-sized 48.8%). Expected:
07:00 within ~10 points of 09:30's 63.3% (2026 had fewer large overnight drops than 2022), VXN-sized below
plain as in trial 49's 2026 (w below 1 on ~70% of nights). A check, not a new verdict: no pass rule.

Trial 52 (declared 2026-12-15, before running, at the user's request): trial 50 again over
2026-01-01..2026-12-15 (--out trial52_vxn_2026.txt), with trial 51 covering the 09:30 versions on the same
days. Expected: close to trial 50 (07:00 68.0%, VXN 52.1%) plus whatever December 2-15 adds. No pass rule.
"""

import argparse
import io
import json
from bisect import bisect_left
from contextlib import redirect_stdout
from datetime import date, time
from statistics import median

import numpy as np

from overnight import OPEN, Minutes, Spreads, day_leg, line, minute_after, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.data.paths import DataPaths

SYMBOL, SERIES = "TQQQ", "VXNCLS"
SEVEN = time(7)
LOOKBACK = 252


def run(start: date, end: date) -> None:
    raw = json.loads((DataPaths().macro / f"{SERIES}.json").read_text())["observations"]
    vxn_days = sorted(date.fromisoformat(d) for d in raw)
    vxn = [raw[d.isoformat()] for d in vxn_days]
    tqqq = Minutes(SYMBOL, start, end)
    spreads = Spreads(SYMBOL, set())
    leg = day_leg(start, end)
    days = leg.days

    def weight(day: date) -> float | None:
        """w for the hold bought at the close of `day`, from VXN closes before `day`."""
        i = bisect_left(vxn_days, day)
        if i < LOOKBACK:
            return None
        return min(1.0, median(vxn[i - LOOKBACK:i]) / vxn[i - 1])

    results: dict[str, dict] = {}
    weights = np.full(len(days), np.nan)
    for name, scaled in [("07:00", False), ("vxn_07:00", True)]:
        overnight = np.zeros(len(days))
        skipped = 0
        costs = 0.0
        for i in range(1, len(days)):
            prev, day = days[i - 1], days[i]
            buy = tqqq.first_trade(prev, minute_after(leg.close[prev], -1), leg.close[prev])
            sold = tqqq.first_trade(day, SEVEN, OPEN) or tqqq.first_trade(day, OPEN, leg.close[day])
            buy_cost = spreads.half(prev, time(15, 59))
            sale_cost = spreads.half(day, SEVEN if sold and sold[0] < OPEN else OPEN)
            w = weight(prev) if scaled else 1.0
            if buy is None or sold is None or buy_cost is None or sale_cost is None or w is None:
                skipped += 1
                continue
            if scaled:
                weights[i] = w
            overnight[i] = w * (sold[1] * (1 - sale_cost) / (buy[1] * (1 + buy_cost)) - 1)
            costs += w * (buy_cost + sale_cost)
        results[name] = stats(days, leg.returns + overnight, overnight) | {
            "nights_skipped": skipped, "cost_per_year": costs / len(days) * 252}
        print(line(name, results[name]) + f"  cost {results[name]['cost_per_year']:5.1%}/yr  skipped {skipped}")
    results["SPY"] = stats(days, leg.spy)
    print(line("SPY", results["SPY"]))

    w = weights[np.isfinite(weights)]
    print(f"\nhold size w: mean {w.mean():.2f}, below 1 on {(w < 1).mean():.0%} of nights, min {w.min():.2f}")
    print("by year (mean w): " + "  ".join(f"{y} {np.nanmean([weights[i] for i, d in enumerate(days) if d.year == y]):.2f}"
                                          for y in sorted({d.year for d in days})))
    results["weight"] = {"mean": float(w.mean()), "share_below_1": float((w < 1).mean()), "min": float(w.min())}
    print()
    print(year_table(results, ["07:00", "vxn_07:00", "SPY"]))

    ok = passes(results["vxn_07:00"], results["07:00"])
    t, b = results["vxn_07:00"], results["07:00"]
    print(f"\nVXN-scaled vs plain (07:00 exit): {t['compounded_annual']:.1%} vs {b['compounded_annual']:.1%}/yr, Sharpe {t['sharpe']:.2f} vs {b['sharpe']:.2f}: "
          f"{'PASS' if ok else 'FAIL'}")
    settings = {"symbol": SYMBOL, "series": SERIES, "lookback": LOOKBACK, "morning_exit": "07:00", "spread_days": 20,
                "initial_cash": 10_000.0, "passed": ok}
    log = trials.record_trial("study", "tidewater_qqq_to_tqqq_vxn_hold", days[0], days[-1], settings, results)
    print(trials.describe(log))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    parser.add_argument("--out", default="trial48_vxn.txt")
    args = parser.parse_args()
    out = io.StringIO()
    with redirect_stdout(out):
        run(args.start, args.end)
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / args.out).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
