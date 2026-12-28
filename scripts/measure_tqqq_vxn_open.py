"""TQQQ Tidewater as traded live (hold sold at the 09:30 open) with trial 48's VXN-sized hold (stock trial 49).

    python scripts/measure_tqqq_vxn_open.py [--only-2026 --end-2026 2026-12-15 --out trial51_vxn_open_2026.txt]

Declared 2026-12-14 before any result was seen, at the user's request after trial 48. Trial 48 sized the
overnight TQQQ hold by VXN but sold it at 07:00, which isn't built live; this asks whether the same sizing
helps the strategy as it actually trades, so it could go live without the pre-market sale.

Rule (trial 48's, unchanged): the hold bought at the first trade of the session's last minute is
w x 100% of equity, w = min(1, median VXN close over the previous 252 days / the latest VXN close), both
known at 15:59 (the latest close is the previous trading day's). The rest stays in cash (no interest).
Sold at the next session's first trade, as live. Run through run_noise_backtest itself (overnight_scale),
so the plain run is exactly trial 35's engine: half TQQQ's 20-day average quoted spread per trade, $10k,
fractional longs. VXN from FRED (market/macro/VXNCLS.json).

Two periods, each a separate run with its own warm-up: 2016-04-01..2025-12-31 (the verdict) and
2026-01-01..2026-12-01 (end of the 1-minute cache; already seen in trials 39-41, reported as a check).

Expected (before running): w as in trial 48 (mean ~0.9, below 1 on ~47% of nights). The open sale carries
more overnight risk than 07:00 (trial 42: overnight leg vol 40% vs 35%), so the sizing should cut more:
compounded return within 3 points of plain (trial 35: 69.1%), Sharpe +0.15 to +0.3 over plain (1.35),
worst drawdown ~30-40% vs ~64%. 2026: a smaller drawdown than plain (trial 40: 28.8%), return within a few
points. Pass (as trials 43-48): on 2016-2025, compounded annual return above plain's in the same run,
Sharpe no more than 0.2 below it. Expected to miss the return bar narrowly, as trial 48 did; if so, a
decision for the user on return vs drawdown.

Output also saved to <data dir>/research/trial49_vxn_open.txt (or --out).

Trial 51 (declared 2026-12-15, before running, at the user's request): the 2026 period only, extended to
2026-12-15 (QQQ, TQQQ and SPY topped up for 2026-12-02..15; VXN to 2026-12-14), so the 09:30 versions
cover the same days as trial 52's 07:00 versions. Same rule and runs; no pass rule (a check). Expected:
close to trial 49's 2026 (plain 63.3%, VXN 48.8%) plus whatever December 2-15 adds.
"""

import argparse
import io
import json
from bisect import bisect_left
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date
from statistics import median

import numpy as np

from overnight import CASH, line, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import TIDEWATER_QQQ_TO_TQQQ

SERIES = "VXNCLS"
LOOKBACK = 252
PERIODS = {"2016-2025": (date(2016, 4, 1), date(2025, 12, 31)), "2026": (date(2026, 1, 1), date(2026, 12, 1))}


def vxn_weight():
    raw = json.loads((DataPaths().macro / f"{SERIES}.json").read_text())["observations"]
    days = sorted(date.fromisoformat(d) for d in raw)
    values = [raw[d.isoformat()] for d in days]
    used: dict[date, float] = {}

    def weight(day: date) -> float:
        """w for the hold bought at the close of `day`, from VXN closes before `day`."""
        i = bisect_left(days, day)
        used[day] = min(1.0, median(values[i - LOOKBACK:i]) / values[i - 1])
        return used[day]

    return weight, used


def run(periods: dict[str, tuple[date, date]]) -> None:
    provider = AlpacaHistoryProvider.from_env()
    strategy = TIDEWATER_QQQ_TO_TQQQ
    results: dict[str, dict] = {}
    for period, (start, end) in periods.items():
        print(f"== {period} ({start} .. {end})")
        weight, used = vxn_weight()
        runs = {"open": run_noise_backtest(provider, strategy, start, end, initial_cash=CASH, benchmark="SPY"),
                "vxn_open": run_noise_backtest(provider, replace(strategy, name="tidewater_qqq_to_tqqq_vxn"), start, end,
                                               initial_cash=CASH, benchmark="SPY", study=StudyHooks(overnight_scale=weight))}
        days = [d.day for d in runs["open"].daily]
        out = {k: stats(days, np.array([d.daily_return for d in r.daily])) | {"turnover": r.summary["avg_daily_turnover"]}
               for k, r in runs.items()}
        out["SPY"] = stats(days, np.array([d.benchmark_return or 0.0 for d in runs["open"].daily]))
        w = np.array([used[d] for d in days if d in used])
        out["weight"] = {"mean": float(w.mean()), "share_below_1": float((w < 1).mean()), "min": float(w.min())}
        for k in ("open", "vxn_open", "SPY"):
            print(line(k, out[k]))
        print(f"hold size w: mean {w.mean():.2f}, below 1 on {(w < 1).mean():.0%} of nights, min {w.min():.2f}")
        print(year_table(out, ["open", "vxn_open", "SPY"]) + "\n")
        results[period] = out

    ok = None
    if "2016-2025" in results:
        t, b = results["2016-2025"]["vxn_open"], results["2016-2025"]["open"]
        ok = passes(t, b)
        print(f"VXN-sized vs plain, 2016-2025 (09:30 sale): {t['compounded_annual']:.1%} vs {b['compounded_annual']:.1%}/yr, "
              f"Sharpe {t['sharpe']:.2f} vs {b['sharpe']:.2f}, worst DD {t['max_drawdown']:.1%} vs {b['max_drawdown']:.1%}: "
              f"{'PASS' if ok else 'FAIL'}")
    settings = {"strategy": strategy.name, "series": SERIES, "lookback": LOOKBACK, "morning_exit": "09:30",
                "initial_cash": CASH, "passed": ok}
    first, last = min(s for s, _ in periods.values()), max(e for _, e in periods.values())
    log = trials.record_trial("study", "tidewater_qqq_to_tqqq_vxn_hold_open", first, last, settings, results)
    print(trials.describe(log))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only-2026", action="store_true")
    parser.add_argument("--end-2026", type=date.fromisoformat, default=PERIODS["2026"][1])
    parser.add_argument("--out", default="trial49_vxn_open.txt")
    args = parser.parse_args()
    periods = {**PERIODS, "2026": (PERIODS["2026"][0], args.end_2026)}
    if args.only_2026:
        del periods["2016-2025"]
    out = io.StringIO()
    with redirect_stdout(out):
        run(periods)
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / args.out).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
