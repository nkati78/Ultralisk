"""ultralisk_strategy checking every 5, 10 or 15 minutes instead of 30 (stock trials 63-65).

    python scripts/measure_check_intervals.py

Declared 2026-12-18 before any result was seen, at the user's request. Three variants of the live strategy that
change only `check_minutes` (the noise-band checks: decide on the close of the minute before each check, fill at
the next minute's first trade): 63 `ultralisk_strategy_5min` (checks 09:35, 09:40 ... 15:55), 64
`ultralisk_strategy_10min` (09:40 ... 15:50), 65 `ultralisk_strategy_15min` (09:45 ... 15:45). Everything else as
`ultralisk_strategy`: QQQ decisions, TQQQ orders, size min(1, 2% / 14-day vol), 100% of equity held overnight and
sold from 07:00. Baseline: `ultralisk_strategy` (30 minutes) in the same run of `run_noise_backtest` (trial 53's
engine: $10k, half-spread costs, fractional longs, whole-share shorts).

Hypothesis: checking more often catches breakouts earlier but also trades more of those that reverse, and each
extra round trip in TQQQ pays its spread (~1-2 bps vs QQQ's ~0.5). Trial 31 (`tidewater_5m`, the 1x rule on QQQ,
2016-2024) lost 3.5 points a year and 0.27 of Sharpe at 5 minutes, with turnover 577% vs 330% a day; trial 14 found
15-minute checks worse than 30 on QQQ in all band windows. Expected: all three below the baseline, worse the more
often it checks: 5 minutes 15-30 points a year below, 10 minutes 8-20, 15 minutes 3-12; Sharpe 0.1-0.4 lower;
turnover ~2x / 1.5x / 1.3x the baseline's. Fail, all three.

Period: the whole data span, 2016-04-01..2026-12-17 (the latest cached day), one run each (the user's rule since
2026-12-16). Pass (as trials 43-62), each against the baseline: compounded annual return above the baseline's,
Sharpe no more than 0.2 below it. Output also saved to <data dir>/research/trial63_65_check_intervals.txt.
"""

import io
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date

import numpy as np

from overnight import CASH, line, passes, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRATEGY

START, END = date(2016, 4, 1), date(2026, 12, 17)
OUT = "trial63_65_check_intervals.txt"
VARIANTS = {63: 5, 64: 10, 65: 15}


def strategy(minutes: int):
    base = ULTRALISK_STRATEGY
    return base if minutes == base.check_minutes else replace(base, name=f"{base.name}_{minutes}min", check_minutes=minutes)


def backtest(minutes: int) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy(minutes), START, END, initial_cash=CASH, benchmark="SPY")
    return {
        "days": [d.day for d in result.daily],
        "rets": [d.daily_return for d in result.daily],
        "spy": [d.benchmark_return or 0.0 for d in result.daily],
        "turnover": result.summary["avg_daily_turnover"],
        "fills": sum(d.fills for d in result.daily),
    }


def run() -> None:
    minutes = [ULTRALISK_STRATEGY.check_minutes, *VARIANTS.values()]
    with ProcessPoolExecutor(max_workers=len(minutes)) as pool:
        runs = dict(zip(minutes, pool.map(backtest, minutes)))
    base = runs[ULTRALISK_STRATEGY.check_minutes]
    days = base["days"]
    assert all(r["days"] == days for r in runs.values())
    names = {m: strategy(m).name for m in minutes}
    rets = {names[m]: np.array(r["rets"]) for m, r in runs.items()}
    rets["SPY"] = np.array(base["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for m, r in runs.items():
        out[names[m]] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [names[m] for m in sorted(VARIANTS.values())] + [names[ULTRALISK_STRATEGY.check_minutes], "SPY"]
    print(f"{days[0]} .. {days[-1]}")
    print("Year           " + "".join(f"{k:>28}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:28.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:28.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:28.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:28.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:28,.2f}" for k in shown))
    for k in shown:
        print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))
    base_name = names[ULTRALISK_STRATEGY.check_minutes]
    for trial, m in VARIANTS.items():
        ok = passes(out[names[m]], out[base_name])
        print(f"trial {trial} {names[m]} vs {base_name}: {'PASS' if ok else 'FAIL'}")
        settings = {"strategy": base_name, "variant": f"check_minutes_{m}", "initial_cash": CASH, "passed": ok,
                    "baseline": {k: out[base_name][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", names[m], START, END, settings, out[names[m]])
    print(trials.describe(log))


def main() -> None:
    out = io.StringIO()
    with redirect_stdout(out):
        run()
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / OUT).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
