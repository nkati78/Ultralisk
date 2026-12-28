"""`ultralisk_strat` with limit orders for the day trades (stock trials 101-103)

    python scripts/measure_limit_orders.py

Declared 2026-12-26 before running, at the user's request (live day-trade fills land 0-5.5 bps from the mid;
could a limit order save the half-spread?). `ultralisk_strat` through `run_noise_backtest`, 2016-04-01..2026-12-24,
$10k, half-spread costs, no broker fee, against the plain run (market orders) in the same script.

Trials 101-103 (`ultralisk_strat_limit_1min`, `_limit_2min`, `_limit_5min`, hook `limit_window` = 1, 2, 5): every
check's order (entries, exits, reversals; not the 15:59 buy or the 07:00 sale) is a TQQQ limit at TQQQ's last
trade of the decision minute. If the next minute opens at or better than the limit, it fills there like a market
order, paying the half-spread. Otherwise it rests: it fills at the limit with no spread cost in the first of the
next N minutes whose low (buy) or high (sell) goes strictly through the limit (a trade at the limit alone isn't
counted, since the queue ahead of it is unknown), else it goes to market at the first trade N minutes after the
check, paying the half-spread. Hypothesis: the saved half-spread (~1 bp a trade, worth ~11 points a year by trial
84 if every trade saved it) is outweighed by adverse selection: the orders that don't fill are breakouts that
keep running, which then fill later and worse (trial 90: a 1-minute delay cost 3.7 points a year). Expected
(compounded a year, plain ~71%): 1 minute -2 to +3 points, 2 minutes -3 to +3, 5 minutes -6 to +2; limits resting
and filled on 30-50% of orders. Pass as 43-100: compounded annual return above the plain run's, Sharpe no more
than 0.2 below it; a passing window is a live candidate only if an adjacent tested window also passes.
Minute bars can't show quotes, so a rested fill at the limit may be optimistic on queue position and pessimistic
on price improvement; trades through the limit are the conservative test.
Output also saved to <data dir>/research/trial101_103_limit_orders.txt.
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

START, END = date(2016, 4, 1), date(2026, 12, 24)
OUT = "trial101_103_limit_orders.txt"
BASE = ULTRALISK_STRAT.name
VARIANTS = {f"{BASE}_limit_1min": {"limit_window": 1}, f"{BASE}_limit_2min": {"limit_window": 2},
            f"{BASE}_limit_5min": {"limit_window": 5}}
TRIAL = dict(zip(VARIANTS, [101, 102, 103]))


def backtest(name: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), ULTRALISK_STRAT, START, END, initial_cash=CASH,
                                benchmark="SPY", study=StudyHooks(**VARIANTS.get(name, {})))
    return {"name": name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily],
            "turnover": result.summary["avg_daily_turnover"], "fills": sum(d.fills for d in result.daily),
            "limits": {k: v for k, v in result.summary.items() if k.startswith("limit_")}}


def run() -> None:
    with ProcessPoolExecutor(max_workers=5) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [*VARIANTS, BASE])}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]} | r["limits"]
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
        if "limit_rested" in out[k]:
            n = out[k]["limit_marketable"] + out[k]["limit_rested"] + out[k]["limit_to_market"]
            extra += (f"  check orders {n:.0f}: marketable {out[k]['limit_marketable'] / n:.1%}, rested and filled "
                      f"{out[k]['limit_rested'] / n:.1%}, to market {out[k]['limit_to_market'] / n:.1%}")
        print(line(k, out[k]) + extra)
    base = out[BASE]
    for name, hook in VARIANTS.items():
        gap = out[name]["compounded_annual"] - base["compounded_annual"]
        verdict = "PASS" if gap > 0 and out[name]["sharpe"] >= base["sharpe"] - 0.2 else "FAIL"
        print(f"trial {TRIAL[name]} {name}: {gap:+.1%} a year vs {BASE}: {verdict}")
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
