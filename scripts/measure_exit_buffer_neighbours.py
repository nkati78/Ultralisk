"""Neighbours of trial 67's exit buffer: is 0.5 a lucky value or a broad effect? (stock trials 69-70)

    python scripts/measure_exit_buffer_neighbours.py

Declared 2026-12-18 before any backtest of them was run, at the user's request, after trial 67
(`ultralisk_strat_exit_buffer`, buffer 0.5) passed with 79.7% a year vs the baseline's 71.4%. That buffer was the
only value tried and was chosen from a diagnostic on the same span, so a pass could be a lucky pick. This runs the
two neighbours, changing nothing else (`run_noise_backtest(exit_buffer=)`: a position exits only once price is back
inside its band by that fraction of the band's sigma; entries unchanged):

- 69 `ultralisk_strat_exit_buffer_025`: buffer 0.25.
- 70 `ultralisk_strat_exit_buffer_075`: buffer 0.75.

Trial 67's 0.5 is re-run alongside (deterministic, not a new trial) with `ultralisk_strat` as the baseline, same
engine and settings as trials 66-68 ($10k, half-spread costs, fractional longs, whole-share shorts, hold sold from
07:00), same span 2016-04-01..2026-12-17, so the four columns are comparable.

Hypothesis: whipsaw exits one check after entry are a structural cost of the 30-minute rule, so any moderate buffer
removes some of them. Expected: 0.25 between the baseline and 0.5 (75-79% a year, turnover ~3.0x); 0.75 near 0.5
or a little below (74-80%, turnover ~2.7x, bigger losses on real reversals). Pass (each, as trials 43-68):
compounded annual return above the baseline's, Sharpe no more than 0.2 below it. Robustness verdict: if both pass,
the buffer effect is broad and 0.5 is a candidate for live; if either fails, 0.5 is treated as a lucky pick and not
adopted. Output also saved to <data dir>/research/trial69_70_exit_buffer_neighbours.txt.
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
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 17)
OUT = "trial69_70_exit_buffer_neighbours.txt"
BASE = ULTRALISK_STRAT.name
TRIALS = {69: ("exit_buffer_025", 0.25), 70: ("exit_buffer_075", 0.75)}
BUFFERS = {"": 0.0, "exit_buffer_025": 0.25, "exit_buffer": 0.5, "exit_buffer_075": 0.75}


def backtest(variant: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    strategy = replace(ULTRALISK_STRAT, name=f"{BASE}_{variant}") if variant else ULTRALISK_STRAT
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY",
                                study=StudyHooks(exit_buffer=BUFFERS[variant]))
    return {"name": strategy.name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=len(BUFFERS)) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, BUFFERS)}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [f"{BASE}_{v}" for v in ("exit_buffer_025", "exit_buffer", "exit_buffer_075")] + [BASE, "SPY"]
    w = 34
    print(f"{days[0]} .. {days[-1]}")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        extra = f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""
        print(line(k, out[k]) + extra)
    verdicts = []
    for trial, (v, buffer) in TRIALS.items():
        name = f"{BASE}_{v}"
        ok = passes(out[name], out[BASE])
        verdicts.append(ok)
        print(f"trial {trial} {name} vs {BASE}: {'PASS' if ok else 'FAIL'}")
        settings = {"strategy": BASE, "variant": v, "initial_cash": CASH, "passed": ok, "hook": {"exit_buffer": buffer},
                    "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name, START, END, settings, out[name])
    print(f"robustness: {'BROAD (both neighbours pass)' if all(verdicts) else 'NOT BROAD (a neighbour fails)'}")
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
