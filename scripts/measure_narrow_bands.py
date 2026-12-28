"""Narrower noise bands for `ultralisk_strat` (stock trials 99-100)

    python scripts/measure_narrow_bands.py

Declared 2026-12-23 before any backtest of them was run, at the user's request (after a day when QQQ climbed ~1% from
the open without reaching the upper band). One change against `ultralisk_strat`: the noise per minute, so both bands'
distance from their anchors, is multiplied by m (`run_noise_backtest(band_scale=)`, entries and exits alike), as in
trials 71-73:
- 99 `ultralisk_strat_band_075`: m = 0.75.
- 100 `ultralisk_strat_band_050`: m = 0.5.

Trial 71's m = 0.8 is re-run alongside for reference (not a new trial), with `ultralisk_strat` (m = 1) as the baseline
and SPY over the same days. Same engine and settings as trials 71-77 ($10k, half-spread costs, no broker fee,
fractional longs, whole-share shorts), 2016-04-01..2026-12-22 (the latest cached day).

Hypothesis: narrower bands enter slow trends earlier but trade many more false breakouts, each stopped out at a later
check for a loss (trial 71: m = 0.8 lost 2.6 points a year at 3.47x turnover vs 3.29x). Expected (compounded a year;
baseline ~71%): 0.75 58-70%, turnover ~3.5-3.7x; 0.5 35-60%, turnover ~4.5-5.5x. Both fail. Pass (each, as trials
43-98): compounded annual return above the baseline's, Sharpe no more than 0.2 below it. Robustness: a passing value is
a live candidate only if a neighbour (0.5, 0.75, 0.8) also passes. Output also saved to
<data dir>/research/trial99_100_narrow_bands.txt.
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

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial99_100_narrow_bands.txt"
BASE = ULTRALISK_STRAT.name
TRIALS = {99: ("band_075", 0.75), 100: ("band_050", 0.5)}  # trial -> (variant, band_scale)
RUNS = {"": 1.0, "band_080": 0.8} | {v: m for v, m in TRIALS.values()}
ORDER = ["band_050", "band_075", "band_080"]


def name(variant: str) -> str:
    return f"{BASE}_{variant}" if variant else BASE


def backtest(variant: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    strategy = replace(ULTRALISK_STRAT, name=name(variant)) if variant else ULTRALISK_STRAT
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY",
                                study=StudyHooks(band_scale=RUNS[variant]))
    return {"name": strategy.name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=len(RUNS)) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, RUNS)}
    days = runs[BASE]["days"]
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    for k, r in runs.items():
        assert r["days"] == days, k
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [name(v) for v in ORDER] + [BASE, "SPY"]
    w = 26
    print(f"{days[0]} .. {days[-1]}")
    print("Year           " + "".join(f"{k.replace(BASE + '_', ''):>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        extra = f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""
        print(line(k, out[k]) + extra)
    ok = {v: passes(out[name(v)], out[BASE]) for v in ORDER}
    for trial, (v, scale) in TRIALS.items():
        i = ORDER.index(v)
        robust = ok[v] and any(ok[ORDER[j]] for j in (i - 1, i + 1) if 0 <= j < len(ORDER))
        verdict = "PASS" + (", robust (a neighbour passes)" if robust else ", not robust") if ok[v] else "FAIL"
        print(f"trial {trial} {name(v)} vs {BASE}: {verdict}")
        settings = {"strategy": BASE, "variant": v, "initial_cash": CASH, "fee": "none", "passed": ok[v], "robust": robust,
                    "hook": {"band_scale": scale},
                    "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name(v), START, END, settings, out[name(v)])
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
