"""`ultralisk_strat` with slower fills and with whole-share longs (stock trials 90-93)

    python scripts/measure_fill_delay.py

Declared 2026-12-22 before running, at the user's request (robustness tests after the first two real-money days;
the user's tests 4 and 7). `ultralisk_strat` through `run_noise_backtest`, 2016-04-01..2026-12-22, $10k, half-spread
costs, no broker fee (the user's rule: fees only for broker or live-vs-backtest questions), against the plain run
in the same script.

Trials 90-92 (`ultralisk_strat_delay_1min`, `_delay_2min`, `_delay_5min`, hook `fill_delay`): every check's order
fills 1, 2 or 5 minutes later than the backtest assumes (the first trade of the minute after the check, plus the
delay), still decided on the close of the minute before the check; the 15:59 trade and the 07:00 sale are
unchanged. Question: how much of the edge depends on filling within a minute of the decision (live fills take
seconds, but a slow broker, a restart or a retry could add minutes)? Breakout entries chase moving prices, so a
delay should cost. Expected (compounded a year, plain ~71%): 1 minute 1-4 points lower, 2 minutes 2-7, 5 minutes
5-15. A cost measurement, no pass rule.

Trial 93 (`ultralisk_strat_whole_shares`, hook `fractional=False`): longs (day trades and the overnight hold) in
whole shares, as the live broker trades; shorts were whole shares already. Expected within 0.5 points a year of the
plain run: rounding down leaves under one share in cash. The cache's prices are split-adjusted (TQQQ ~$2-3 in
2016 vs ~$54 today) and the book grows to millions, so the backtest understates rounding at a real $10k account
(1 share of ~184, ~0.3% of equity), where it is still small. A check, no pass rule.
Output also saved to <data dir>/research/trial90_93_fills.txt.
"""

import io
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import date

import numpy as np

from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial90_93_fills.txt"
BASE = ULTRALISK_STRAT.name
VARIANTS = {f"{BASE}_delay_1min": {"study": StudyHooks(fill_delay=1)}, f"{BASE}_delay_2min": {"study": StudyHooks(fill_delay=2)},
            f"{BASE}_delay_5min": {"study": StudyHooks(fill_delay=5)}, f"{BASE}_whole_shares": {"fractional": False}}
TRIAL = dict(zip(VARIANTS, [90, 91, 92, 93]))


def backtest(name: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), ULTRALISK_STRAT, START, END, initial_cash=CASH,
                                benchmark="SPY", **VARIANTS.get(name, {}))
    return {"name": name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily],
            "turnover": result.summary["avg_daily_turnover"], "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=5) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [*VARIANTS, BASE])}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [*VARIANTS, BASE, "SPY"]
    w = 30
    print(f"{days[0]} .. {days[-1]}; half-spread costs, no broker fee")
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
    base = out[BASE]
    for name, hook in VARIANTS.items():
        gap = out[name]["compounded_annual"] - base["compounded_annual"]
        print(f"trial {TRIAL[name]} {name}: {gap:+.1%} a year vs {BASE}")
        settings = {"strategy": BASE, "variant": name.removeprefix(BASE + "_"), "initial_cash": CASH, "hook": hook,
                    "fee": "none",
                    "baseline": {k: base[k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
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
