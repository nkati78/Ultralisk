"""TQQQ Tidewater's overnight hold sold either side of the 08:30 ET economic releases (stock trials 43-46).

    python scripts/fetch_release_dates.py                          # once: the release calendar (FRED key)
    python scripts/download_extended_hours.py --symbol TQQQ --times 08:29,08:31,16:30,17:00,17:30,18:00,18:30,19:00,19:30
    python scripts/download_extended_hours.py --symbol TQQQ --times 08:29,08:31 --days-file src/ultralisk/data/release_dates.csv
    python scripts/measure_tqqq_release_exits.py [--start 2016-04-01] [--end 2025-12-31]

Declared 2026-12-14 before any result was seen; the four variants are the user's. Trial 42 found that
selling the overnight TQQQ hold at 07:00 instead of the 09:30 open keeps the return and lowers the risk
(69.2% vs 66.1%/yr compounded, Sharpe 1.44 vs 1.32). The biggest scheduled pre-market moves come at 08:30
ET, when CPI, PPI, the jobs report, retail sales and GDP are published (src/ultralisk/data/release_dates.csv,
from FRED; the number of release mornings is printed). The question: on those mornings,
is it better to be out just before the number (no release risk) or just after it (collect the reaction,
which the announcement-premium literature, Savor & Wilson 2013, finds positive on average)?

Variants (each night: TQQQ worth 100% of equity bought at the first trade of the session's last minute,
sold the next morning as below; day leg = TQQQ Tidewater flat overnight, as trial 42):
  43 release_0829: on release mornings sell at the first trade in the 08:29 minute (none: the last trade
     from 07:00 on before 08:29); other mornings at 07:00 (trial 42's exit).
  44 release_0831: on release mornings sell at the first trade from 08:31 on; other mornings at 07:00.
  45 exit_0829:    08:29 as in 43, every morning.
  46 exit_0831:    08:31 as in 44, every morning (weekly jobless claims also come out at 08:30 on Thursdays).
No trade before 09:30 in the window: sold at the 09:30 first trade (counted as late).
Costs: half TQQQ's quoted spread at the buy (15:59 sample) and at the sale (the sample at the sale's minute:
08:29 / 08:31 / 07:00, or the latest standard sample before it), the median over the previous 20 sampled
days of the same kind: release-morning trades use only release days (sampled on every release day), other
trades only non-release days, the 07:00 and 15:59 samples all days (every 2nd trading day).

Expected (before running): 43 within 0.5 points and 0.02 Sharpe of 07:00 (on release days it only adds
07:00-08:29, a quiet stretch); 44 return 0 to +2 points above 07:00 (the release reaction pays on average)
and Sharpe within 0.05; 45 close to trial 42's 08:00 exit (69%, Sharpe 1.44, drawdown 63%); 46 a little
below 45 (adds the 08:30 jump every Thursday as well). Pass (each, per the user's judging on real return):
compounded annual return above the 07:00 exit's in the same run, Sharpe no more than 0.2 below it.
Also reported: the 09:30 exit, SPY, and the TQQQ move from the 08:29 sale to the 08:31 sale by release type.

Output also saved to <data dir>/research/trial43_46_release_exits.txt.
"""

import argparse
import io
from bisect import bisect_right
from contextlib import redirect_stdout
from datetime import date, time

import numpy as np

from overnight import OPEN, DayLeg, Minutes, Spreads, day_leg, line, load_release_days, minute_after, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.data.paths import DataPaths

SYMBOL = "TQQQ"
SAMPLES = [time(4), time(5), time(6), time(7), time(8), time(8, 29), time(8, 30), time(8, 31), time(9), time(9, 15), time(9, 29), OPEN]
SEVEN, BEFORE, AFTER = time(7), time(8, 29), time(8, 31)
VARIANTS = {  # trial: (name, release mornings' exit, other mornings' exit)
    43: ("release_0829", BEFORE, SEVEN), 44: ("release_0831", AFTER, SEVEN),
    45: ("exit_0829", BEFORE, BEFORE), 46: ("exit_0831", AFTER, AFTER),
}


def run(start: date, end: date) -> None:
    releases = load_release_days()
    release_days = set(releases)
    tqqq = Minutes(SYMBOL, start, end)
    spreads = Spreads(SYMBOL, release_days)
    leg: DayLeg = day_leg(start, end)
    days = leg.days
    print(f"{len(days)} days, {sum(d in release_days for d in days)} release mornings")

    def sale(day: date, exit_at: time) -> tuple[time, float, bool] | None:
        """(minute, price, late) of the morning sale."""
        hit = tqqq.first_trade(day, exit_at, minute_after(exit_at) if exit_at == BEFORE else OPEN)
        if hit is None and exit_at == BEFORE:
            hit = tqqq.last_close(day, BEFORE, since=SEVEN)
        if hit is not None:
            return hit[0], hit[1], False
        hit = tqqq.first_trade(day, OPEN, leg.close[day])
        return (hit[0], hit[1], exit_at < OPEN) if hit else None

    def cost(day: date, at: time, exit_at: time) -> float | None:
        sample = exit_at if exit_at in (BEFORE, AFTER) and at < OPEN else SAMPLES[bisect_right(SAMPLES, at) - 1]
        pool = "all" if sample not in (BEFORE, AFTER) else ("release" if day in release_days else "other")
        return spreads.half(day, sample, pool)

    def overnight(choose: dict[bool, time]) -> tuple[np.ndarray, dict]:
        out = np.zeros(len(days))
        late = skipped = 0
        costs = 0.0
        for i in range(1, len(days)):
            prev, day = days[i - 1], days[i]
            last = minute_after(leg.close[prev], -1)
            buy, buy_cost = tqqq.first_trade(prev, last, leg.close[prev]), spreads.half(prev, time(15, 59))
            exit_at = choose[day in release_days]
            sold = sale(day, exit_at)
            sale_cost = cost(day, sold[0], exit_at) if sold else None
            if buy is None or sold is None or buy_cost is None or sale_cost is None:
                skipped += 1
                continue
            late += sold[2]
            out[i] = sold[1] * (1 - sale_cost) / (buy[1] * (1 + buy_cost)) - 1
            costs += buy_cost + sale_cost
        return out, {"cost_per_year": costs / len(days) * 252, "nights_sold_late": late, "nights_skipped": skipped}

    results: dict[str, dict] = {}
    legs: dict[str, np.ndarray] = {}
    plans = {"07:00": (SEVEN, SEVEN), "09:30": (OPEN, OPEN)} | {v[0]: (v[1], v[2]) for v in VARIANTS.values()}
    for name, (on_release, other) in plans.items():
        legs[name], extra = overnight({True: on_release, False: other})
        results[name] = stats(days, leg.returns + legs[name], legs[name]) | extra
        print(line(name, results[name]) + f"  cost {extra['cost_per_year']:5.1%}/yr  late {extra['nights_sold_late']}  skipped {extra['nights_skipped']}")
    results["SPY"] = stats(days, leg.spy)
    print(line("SPY", results["SPY"]))
    print()
    print(year_table(results, ["07:00", "release_0829", "release_0831", "exit_0829", "exit_0831", "SPY"]))

    print("\nTQQQ from the 08:29 sale to the 08:31 sale (overnight legs' difference), mean / sd in bps:")
    jump = (1 + legs["exit_0831"]) / np.where(legs["exit_0829"] == -1, np.nan, 1 + legs["exit_0829"]) - 1
    kinds = sorted({k for names in releases.values() for k in names})
    groups = {"no release": [i for i, d in enumerate(days) if i and d not in release_days]}
    groups |= {k: [i for i, d in enumerate(days) if i and k in releases.get(d, [])] for k in kinds}
    for k, idx in groups.items():
        x = jump[idx]
        x = x[np.isfinite(x) & (x != 0)]
        if len(x):
            print(f"  {k:13} {len(x):5} mornings  mean {x.mean() * 1e4:7.1f}  sd {x.std(ddof=1) * 1e4:7.1f}")
    results["release_jump_bps"] = {k: float(np.nanmean(jump[idx]) * 1e4) for k, idx in groups.items() if idx}

    base = results["07:00"]
    print()
    for trial, (name, on_release, other) in VARIANTS.items():
        ok = passes(results[name], base)
        print(f"trial {trial} {name}: {results[name]['compounded_annual']:.1%} vs 07:00 {base['compounded_annual']:.1%}/yr, "
              f"Sharpe {results[name]['sharpe']:.2f} vs {base['sharpe']:.2f}: {'PASS' if ok else 'FAIL'}")
        settings = {"symbol": SYMBOL, "release_exit": on_release.strftime("%H:%M"), "other_exit": other.strftime("%H:%M"),
                    "baseline": "07:00", "spread_days": 20, "initial_cash": 10_000.0, "passed": ok}
        shown = {k: results[k] for k in (name, "07:00", "09:30", "SPY")} | {"release_jump_bps": results["release_jump_bps"]}
        log = trials.record_trial("study", f"tidewater_qqq_to_tqqq_{name}", days[0], days[-1], settings, shown)
    print(trials.describe(log))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    args = parser.parse_args()
    out = io.StringIO()
    with redirect_stdout(out):
        run(args.start, args.end)
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / "trial43_46_release_exits.txt").write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
