"""Check times shifted within the half hour for `ultralisk_strat` (stock trials 78-82)

    python scripts/measure_check_offsets.py

Declared 2026-12-21 before any backtest of them was run, at the user's request (first asked for +5 minutes; all five
offsets run so the half-hour grid's every phase is seen). `ultralisk_strat` checks at 10:00, 10:30 ... 15:30 ET
(12:30 last on early closes). Each variant moves every check later by the same number of minutes, nothing else
changed (`run_noise_backtest(checks=)`; the decision is still on the close of the minute before the check, the fill
the first trade after it, flat or into the hold at the session's last minute):
- 78 `ultralisk_strat_checks_05`: 10:05, 10:35 ... 15:35.
- 79 `ultralisk_strat_checks_10`: 10:10 ... 15:40.
- 80 `ultralisk_strat_checks_15`: 10:15 ... 15:45.
- 81 `ultralisk_strat_checks_20`: 10:20 ... 15:50.
- 82 `ultralisk_strat_checks_25`: 10:25 ... 15:55.

Same engine and settings as trials 66-77 ($10k, half-spread costs, fractional longs, whole-share shorts, hold sold from
07:00), each run over 2016-04-01..2026-12-18, with `ultralisk_strat` re-run alongside as the baseline (offset 0) and
SPY over the same days.

Hypothesis: the half-hour grid is arbitrary, so the phase of the checks should not matter much; the noise bands widen
smoothly through the day. Possible structural effects: scheduled 10:00 ET releases (ISM, consumer sentiment) move
prices just before the 10:00 check, and later offsets push the last check toward the close, where trend days tend to
continue (late-day momentum) but less time is left to earn. Expected: every offset within ~5 points a year of the
baseline (~71%), with no offset ahead of it in most years; +20 and +25 slightly lower (the first check later, the last
nearer the close). Pass (each, as trials 43-77): compounded annual return above the baseline's, Sharpe no more than
0.2 below it. Robustness: a passing offset is a live candidate only if an adjacent offset (0, 5, 10, 15, 20, 25) other
than the baseline also passes; if offsets pass and fail in no order, the phase is treated as noise and the live times
stay. Output also saved to <data dir>/research/trial78_82_check_offsets.txt.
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
from ultralisk.pipeline import noise
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 18)
OUT = "trial78_82_check_offsets.txt"
BASE = ULTRALISK_STRAT.name
TRIALS = {78: 5, 79: 10, 80: 15, 81: 20, 82: 25}
OFFSETS = [0, *TRIALS.values()]


def name(offset: int) -> str:
    return f"{BASE}_checks_{offset:02d}" if offset else BASE


def backtest(offset: int) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    strategy = replace(ULTRALISK_STRAT, name=name(offset)) if offset else ULTRALISK_STRAT
    checks = (lambda n: [k + offset for k in noise.check_minutes(n, strategy.check_minutes)]) if offset else None
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY",
                                study=StudyHooks(checks=checks))
    return {"name": strategy.name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=len(OFFSETS)) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, OFFSETS)}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [name(o) for o in TRIALS.values()] + [BASE, "SPY"]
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
    ok = {o: passes(out[name(o)], out[BASE]) for o in TRIALS.values()}
    for trial, o in TRIALS.items():
        neighbours = [x for x in (o - 5, o + 5) if x in ok]
        robust = ok[o] and any(ok[x] for x in neighbours)
        verdict = "PASS" if ok[o] else "FAIL"
        if ok[o]:
            verdict += ", robust (a neighbour passes)" if robust else ", not robust (no neighbour passes)"
        print(f"trial {trial} {name(o)} vs {BASE}: {verdict}")
        settings = {"strategy": BASE, "variant": f"checks_{o:02d}", "initial_cash": CASH, "passed": ok[o], "robust": robust,
                    "hook": {"check_offset_minutes": o},
                    "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name(o), START, END, settings, out[name(o)])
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
