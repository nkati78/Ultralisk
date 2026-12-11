"""Trials 39-41 (declared 2026-12-11, before running): the 2026 holdout, opened once, for the three
Tidewater candidates together, plus the excluded Oct-Nov 2026 shown separately.

Question (the user's): how did Tidewater and its leveraged versions do in 2026? Each runs through
`run_noise_backtest` at $10k, half-spread costs (the traded fund's own spreads), 2026-01-01..2026-12-01
(the end of the 1-minute cache), parameters unchanged since their trials:

- Trial 39, `tidewater` (trials 28/30/33).
- Trial 40, `tidewater_qqq_to_tqqq`, TQQQ Tidewater (trial 35), the strategy paper trading from 2026-12-14.
- Trial 41, `tidewater_margin2x`, 2x Tidewater (trial 38), 6%/yr interest on overnight borrowing.

The holdout (2026-01-01..2026-09-30) is opened once for all candidates; nothing is tuned on it.
Hypothesis: the edge found in 2016-2025 persists. Pass rules, judged on the holdout months only:
- Trial 39: return above SPY's over the same days (as validation trial 30).
- Trials 40-41: return above Tidewater's over the same days, with Sharpe no more than 0.2 below it
  (as trials 34-38).
Expected: Tidewater 10-30% annualised and above SPY; the leveraged versions roughly 2x / 3x its return
with Sharpe 0.1-0.3 lower. Nine months is short: one bad month can decide it, so a fail is weak
evidence either way.

Reported: per month (compounded) for each trial vs SPY, QQQ and TQQQ held; the holdout and Oct-Nov
separately; and the growth of $10,000 from 2016-04-22 through 2026-12-01, chaining the 2016-2025
results of trials 33/35/38 (yearly compounded returns, as reported) with this run. Output also saved to
<data dir>/research/trial39_41_2026.txt.

    python scripts/measure_2026.py
"""

import math
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

from measure_tqqq import compound, drawdown, held_returns, sharpe

from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import TIDEWATER, TIDEWATER_MARGIN_2X, TIDEWATER_QQQ_TO_TQQQ

START, END = date(2026, 1, 1), date(2026, 12, 1)
HOLDOUT_END = date(2026, 9, 30)
CASH = 10_000.0
SHARPE_MARGIN = 0.2
TRIALS = [(39, "Tidewater", TIDEWATER, 0.0), (40, "TQQQ Tidewater", TIDEWATER_QQQ_TO_TQQQ, 0.0), (41, "2x Tidewater", TIDEWATER_MARGIN_2X, 0.06)]
GROWTH_2016_2025 = {"Tidewater": 9.15, "TQQQ Tidewater": 160.69, "2x Tidewater": 36.39, "SPY": 3.81, "QQQ": 6.06, "TQQQ held": 26.10}  # $10k multiples, 2016-04-22..2025-12-31


def annual(rets: list[float]) -> float:
    return (1 + compound(rets)) ** (252 / len(rets)) - 1 if rets else 0.0


def main() -> None:
    provider = AlpacaHistoryProvider.from_env()
    results = {}
    for number, label, strategy, rate in TRIALS:
        results[label] = run_noise_backtest(provider, strategy, START, END, initial_cash=CASH, benchmark=BENCHMARK, margin_rate=rate)
    days = [d.day for d in results["Tidewater"].daily]
    series = {label: {d.day: d.daily_return for d in r.daily} for label, r in results.items()}
    series["SPY"] = {d.day: d.benchmark_return or 0.0 for d in results["Tidewater"].daily}
    series["QQQ"] = held_returns(provider, "QQQ", days)
    series["TQQQ held"] = held_returns(provider, "TQQQ", days)
    names = list(series)

    out = [f"2026-01-01..{END}: {len(days)} sessions, $10k, half-spread costs", ""]
    by_month: dict[str, list[date]] = defaultdict(list)
    for d in days:
        by_month[f"{d:%Y-%m}"].append(d)
    out.append(f"{'Month':<10}" + "".join(f"{n:>16}" for n in names))
    for month, ds in sorted(by_month.items()):
        out.append(f"{month:<10}" + "".join(f"{compound([series[n].get(d, 0.0) for d in ds]):>16.1%}" for n in names))
    for title, ds in [("Holdout Jan-Sep", [d for d in days if d <= HOLDOUT_END]), ("Oct-Nov (excluded)", [d for d in days if d > HOLDOUT_END]), ("2026 to date", days)]:
        out += ["", title]
        out.append(f"{'total':<10}" + "".join(f"{compound([series[n].get(d, 0.0) for d in ds]):>16.1%}" for n in names))
        out.append(f"{'a year':<10}" + "".join(f"{annual([series[n].get(d, 0.0) for d in ds]):>16.1%}" for n in names))
        out.append(f"{'Sharpe':<10}" + "".join(f"{sharpe([series[n].get(d, 0.0) for d in ds]):>16.2f}" for n in names))
        out.append(f"{'worst DD':<10}" + "".join(f"{drawdown([series[n].get(d, 0.0) for d in ds]):>16.1%}" for n in names))

    holdout = [d for d in days if d <= HOLDOUT_END]
    hold = {n: [series[n].get(d, 0.0) for d in holdout] for n in names}
    out.append("")
    for number, label, strategy, rate in TRIALS:
        if label == "Tidewater":
            ok = compound(hold[label]) > compound(hold["SPY"])
            rule = f"return {compound(hold[label]):.1%} vs SPY {compound(hold['SPY']):.1%}"
        else:
            ok = compound(hold[label]) > compound(hold["Tidewater"]) and sharpe(hold[label]) >= sharpe(hold["Tidewater"]) - SHARPE_MARGIN
            rule = f"return {compound(hold[label]):.1%} vs Tidewater {compound(hold['Tidewater']):.1%}, Sharpe {sharpe(hold[label]):.2f} vs {sharpe(hold['Tidewater']):.2f}"
        out.append(f"Trial {number} {label} (holdout): {rule} -> {'PASS' if ok else 'FAIL'}")
        settings = {"bars": "1-minute", "initial_cash": CASH, "cost_bps": None, "benchmark": BENCHMARK, "margin_rate": rate, "script": f"scripts/{Path(sys.argv[0]).name}"}
        out.append(trials.describe(trials.record_trial("backtest", strategy, START, END, settings, results[label].summary)))

    out += ["", "Growth of $10,000, 2016-04-22..2026-12-01 (2016-2025 multiple x 2026 to date)"]
    for n, multiple in sorted(GROWTH_2016_2025.items(), key=lambda kv: -kv[1] * (1 + compound([series[kv[0]].get(d, 0.0) for d in days]))):
        end = CASH * multiple * (1 + compound([series[n].get(d, 0.0) for d in days]))
        out.append(f"{n:<16}{end:>14,.0f}{end / CASH:>10.1f}x")

    text = "\n".join(out)
    print(text)
    folder = DataPaths().research
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "trial39_41_2026.txt").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
