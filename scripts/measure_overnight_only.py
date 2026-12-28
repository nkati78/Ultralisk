"""ultralisk_strat with the overnight hold only, no day trades (stock trial 62).

    python scripts/measure_overnight_only.py

Declared 2026-12-17 before any result was seen, at the user's request. `ultralisk_strat_overnight_only`: the
live strategy's overnight leg alone. Each session it buys TQQQ worth 100% of equity at the first trade of the last
minute and sells it at the first pre-market trade from 07:00 (else the open), as `ultralisk_strat`; the noise-band
day trades are switched off (run_noise_backtest `day_mode="flat"`, as trial 60's quiet days). Baseline:
`ultralisk_strat` itself in the same run (trial 53's engine: $10k, half-spread costs, fractional longs,
whole-share shorts).

Hypothesis: the day trades and the overnight hold earn separately and are nearly uncorrelated (trial 25: -0.05 on
QQQ), and the day leg carries a large share of the return (trial 57: removing only the shorts cost ~23 points a
year). Expected: overnight only 25-40%/yr compounded, Sharpe 0.9-1.2, worst drawdown about as deep as the
baseline's (the hold is the leg that carries crash risk), turnover ~2x a day vs ~3.3x. Fail.

Period: the whole data span, 2016-04-01..2026-12-15, one run (the user's rule since 2026-12-16). Pass (as trials
43-61): compounded annual return above the baseline's, Sharpe no more than 0.2 below it. Output also saved to
<data dir>/research/trial62_overnight_only.txt.
"""

import io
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

START, END = date(2016, 4, 1), date(2026, 12, 15)
OUT = "trial62_overnight_only.txt"


def run() -> None:
    provider = AlpacaHistoryProvider.from_env()
    base = ULTRALISK_STRAT
    test = replace(base, name=f"{base.name}_overnight_only")
    runs = {
        base.name: run_noise_backtest(provider, base, START, END, initial_cash=CASH, benchmark="SPY"),
        test.name: run_noise_backtest(provider, test, START, END, initial_cash=CASH, benchmark="SPY",
                                      study=StudyHooks(day_mode=lambda day: "flat")),
    }
    days = [d.day for d in runs[base.name].daily]
    rets = {k: np.array([d.daily_return for d in r.daily]) for k, r in runs.items()}
    rets["SPY"] = np.array([d.benchmark_return or 0.0 for d in runs[base.name].daily])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r.summary["avg_daily_turnover"], "fills": sum(d.fills for d in r.daily)}
    print(f"{days[0]} .. {days[-1]}, correlation of daily returns {np.corrcoef(rets[base.name], rets[test.name])[0, 1]:.2f}")
    names = [test.name, base.name, "SPY"]
    print("Year           " + "".join(f"{k:>34}" for k in names))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:34.1%}" for k in names))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:34.1%}" for k in names))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:34.2f}" for k in names))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:34.1%}" for k in names))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:34,.2f}" for k in names))
    for k in names:
        print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))
    ok = passes(out[test.name], out[base.name])
    print(f"trial 62 vs {base.name}: {'PASS' if ok else 'FAIL'}")
    settings = {"strategy": base.name, "variant": "overnight_only", "initial_cash": CASH, "passed": ok}
    log = trials.record_trial("study", test.name, START, END, settings, out)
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
