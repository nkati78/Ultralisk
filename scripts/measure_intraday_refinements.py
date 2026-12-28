"""Three refinements of ultralisk_strat suggested by a day-trade diagnostic (stock trials 66-68).

    python scripts/measure_intraday_refinements.py

Declared 2026-12-18 before any backtest of them was run, at the user's request. They come from a descriptive replay
of the live strategy's day trades over 2016-04-22..2026-12-17 (not a trial; 2,226 trades, TQQQ fills at the next
minute's open, 1 bp a side, overnight approximated close to next open): band exits lost -65 bps a trade and half came
at the very next check, trades held to the close made +149; entries in the opening gap's direction made +25 bps
(t 4.4) vs +8-10 otherwise; the day leg's worst drawdown was ~20% vs ~66% for the overnight hold, and the hold made
+1 bp a night (t 0.1, sd 337 bps) after days that ended short vs +16 after flat days. Those numbers were cut from
the same span the trials are judged on, so each is expected to look better here than it will live.

Each variant changes one thing, through run_noise_backtest's hooks, against `ultralisk_strat` itself in the same
run (trial 53's engine: $10k, half-spread costs, fractional longs, whole-share shorts, hold sold from 07:00):

- 66 `ultralisk_strat_no_hold_after_short` (`close_scale`): no overnight hold on nights the day trades end short
  (the 15:59 trade only buys the short back); every other night as now. Hypothesis: a short at the close marks a
  falling day, after which the overnight drift is absent and the tail is widest. Expected: about 14% of nights
  skipped, return within 2 points a year of the baseline, worst drawdown 0-10 points smaller, Sharpe +0.02-0.1.
- 67 `ultralisk_strat_exit_buffer` (`exit_buffer=0.5`): a position exits only once price is back inside the band by
  half its sigma (long: below max(open, previous close) x (1 + sigma/2), or VWAP if that is higher; short mirrored);
  entries unchanged. Hypothesis: many band exits are whipsaws one check after entry. Expected: turnover 10-20% lower,
  return -5 to +5 points a year (fewer whipsaws vs bigger losses on real reversals), Sharpe within 0.1.
- 68 `ultralisk_strat_gap_sized` (`entry_scale`): full size for day positions entered in the direction of an
  opening gap larger than 0.3% (long after a gap up, short after a gap down), half size otherwise. Hypothesis: a gap
  carries information that the breakout confirms. Expected: return 5-15 points a year lower (half size on ~57% of
  trades that still earn), Sharpe +0-0.1, a smaller day-leg drawdown: a fail on return.

Period: the whole data span, 2016-04-01..2026-12-17 (the latest cached day), one run each. Pass (as trials 43-65),
each against the baseline: compounded annual return above the baseline's, Sharpe no more than 0.2 below it. Output
also saved to <data dir>/research/trial66_68_intraday_refinements.txt.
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
OUT = "trial66_68_intraday_refinements.txt"
GAP = 0.003
BASE = ULTRALISK_STRAT.name
VARIANTS = {66: "no_hold_after_short", 67: "exit_buffer", 68: "gap_sized"}


def no_hold_after_short(side: int) -> float:
    return 0.0 if side < 0 else 1.0


def gap_sized(gap: float, side: int) -> float:
    return 1.0 if gap * side > GAP else 0.5


HOOKS = {"": {}, "no_hold_after_short": {"close_scale": no_hold_after_short}, "exit_buffer": {"exit_buffer": 0.5},
         "gap_sized": {"entry_scale": gap_sized}}


def backtest(variant: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    strategy = replace(ULTRALISK_STRAT, name=f"{BASE}_{variant}") if variant else ULTRALISK_STRAT
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY",
                                study=StudyHooks(**HOOKS[variant]))
    return {"name": strategy.name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily), "held": sum(d.net_exposure > 0 for d in result.daily)}


def run() -> None:
    variants = ["", *VARIANTS.values()]
    with ProcessPoolExecutor(max_workers=len(variants)) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, variants)}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"], "nights_held": r["held"]}
    shown = [f"{BASE}_{v}" for v in VARIANTS.values()] + [BASE, "SPY"]
    w = 40
    print(f"{days[0]} .. {days[-1]}")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        extra = f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}  nights held {out[k]['nights_held']}" if k != "SPY" else ""
        print(line(k, out[k]) + extra)
    for trial, v in VARIANTS.items():
        name = f"{BASE}_{v}"
        ok = passes(out[name], out[BASE])
        print(f"trial {trial} {name} vs {BASE}: {'PASS' if ok else 'FAIL'}")
        settings = {"strategy": BASE, "variant": v, "initial_cash": CASH, "passed": ok, "hook": {k: str(x) for k, x in HOOKS[v].items()},
                    "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name, START, END, settings, out[name])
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
