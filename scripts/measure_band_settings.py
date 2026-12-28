"""Band width and band history for `ultralisk_strat` (stock trials 71-77)

    python scripts/measure_band_settings.py

Declared 2026-12-21 before any backtest of them was run, at the user's request. Two settings of the noise bands, one
change each against `ultralisk_strat` (30-minute checks, 14-day bands, VWAP exit, TQQQ orders, hold sold from 07:00):

Band width (`run_noise_backtest(band_scale=)`: the noise per minute, so both bands' distance from their anchors, is
multiplied by m, for entries and exits alike):
- 71 `ultralisk_strat_band_080`: m = 0.8.
- 72 `ultralisk_strat_band_120`: m = 1.2.
- 73 `ultralisk_strat_band_150`: m = 1.5.

Band history (`band_days`, sessions averaged for the noise per minute; position size still from 14-day volatility):
- 74 `ultralisk_strat_days_07`: 7 sessions.
- 75 `ultralisk_strat_days_10`: 10 sessions.
- 76 `ultralisk_strat_days_20`: 20 sessions.
- 77 `ultralisk_strat_days_30`: 30 sessions.

Same engine and settings as trials 66-70 ($10k, half-spread costs, fractional longs, whole-share shorts), each run over
2016-04-01..2026-12-18 (the latest cached day). The 30-session variant needs 30 sessions before its first trade, so
every column is reported over the days all runs traded (from its first day), with `ultralisk_strat` re-run alongside
as the baseline and SPY over the same days.

Hypotheses. Width: the published band (m = 1) is not tuned for TQQQ orders; narrower bands enter earlier but trade more
false breakouts (trials 63-65: more whipsaw costs more than earlier entry gains), wider bands trade fewer of them but
enter later and miss part of each trend. History: fewer sessions track a change in volatility sooner but give a noisier
band; more sessions give a steadier band that lags. Expected (compounded a year; baseline ~71%): 0.8 55-68% (fails),
1.2 66-77%, 1.5 55-70%, 7 sessions 60-72%, 10 sessions 66-75%, 20 sessions 64-74%, 30 sessions 58-72%; no setting
more than ~6 points above the baseline. Pass (each, as trials 43-70): compounded annual return above the baseline's,
Sharpe no more than 0.2 below it. Robustness (as trials 69-70): a passing value is a live candidate only if a tested
neighbour in its own list (0.8, 1.0, 1.2, 1.5 / 7, 10, 14, 20, 30) other than the baseline also passes; 0.8 has no
such neighbour, so a pass there stays unconfirmed. Output also saved to
<data dir>/research/trial71_77_band_settings.txt.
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

START, END = date(2016, 4, 1), date(2026, 12, 18)
OUT = "trial71_77_band_settings.txt"
BASE = ULTRALISK_STRAT.name
# trial -> (variant, band_scale, band_days)
TRIALS = {71: ("band_080", 0.8, 14), 72: ("band_120", 1.2, 14), 73: ("band_150", 1.5, 14),
          74: ("days_07", 1.0, 7), 75: ("days_10", 1.0, 10), 76: ("days_20", 1.0, 20), 77: ("days_30", 1.0, 30)}
RUNS = {"": (1.0, 14)} | {v: (m, n) for v, m, n in TRIALS.values()}
FAMILIES = [["band_080", "", "band_120", "band_150"], ["days_07", "days_10", "", "days_20", "days_30"]]


def backtest(variant: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    scale, days = RUNS[variant]
    strategy = replace(ULTRALISK_STRAT, name=f"{BASE}_{variant}", band_days=days) if variant else ULTRALISK_STRAT
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY",
                                study=StudyHooks(band_scale=scale))
    return {"name": strategy.name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def name(variant: str) -> str:
    return f"{BASE}_{variant}" if variant else BASE


def run() -> None:
    with ProcessPoolExecutor(max_workers=len(RUNS)) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, RUNS)}
    first = max(r["days"][0] for r in runs.values())
    days = [d for d in runs[BASE]["days"] if d >= first]
    rets = {}
    for k, r in runs.items():
        kept = [(d, x) for d, x in zip(r["days"], r["rets"]) if d >= first]
        assert [d for d, _ in kept] == days, k
        rets[k] = np.array([x for _, x in kept])
    rets["SPY"] = np.array([x for d, x in zip(runs[BASE]["days"], runs[BASE]["spy"]) if d >= first])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [name(v) for v, _, _ in TRIALS.values()] + [BASE, "SPY"]
    w = 26
    print(f"{days[0]} .. {days[-1]} (days every run traded)")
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
    ok = {v: passes(out[name(v)], out[BASE]) for v, _, _ in TRIALS.values()}
    for trial, (v, scale, n) in TRIALS.items():
        family = next(f for f in FAMILIES if v in f)
        i = family.index(v)
        neighbours = [family[j] for j in (i - 1, i + 1) if 0 <= j < len(family) and family[j]]
        robust = ok[v] and any(ok[x] for x in neighbours)
        verdict = "PASS" if ok[v] else "FAIL"
        if ok[v]:
            verdict += ", robust (a neighbour passes)" if robust else (", unconfirmed (no tested neighbour)" if not neighbours else ", not robust (no neighbour passes)")
        print(f"trial {trial} {name(v)} vs {BASE}: {verdict}")
        settings = {"strategy": BASE, "variant": v, "initial_cash": CASH, "passed": ok[v], "robust": robust,
                    "hook": {"band_scale": scale, "band_days": n}, "compared_from": str(days[0]),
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
