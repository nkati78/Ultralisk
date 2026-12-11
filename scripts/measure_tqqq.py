"""Trials 34-35 (declared 2026-12-11, before running): Tidewater on TQQQ, the 3x daily-levered QQQ fund.

Question (the user's): does trading TQQQ instead of QQQ make Tidewater better? Two versions, each its
own trial, both through `run_noise_backtest` at $10k, half-spread costs (TQQQ's own sampled spreads),
2016-04-01..2025-12-31 (in-sample and the 2025 validation year), against regular Tidewater over the
same days, run here as the reference (same parameters as trials 28/30/33, not a new trial).

- Trial 34, `tidewater_tqqq`: the rule run on TQQQ itself. Bands come from TQQQ's own moves from the
  open (about 3x QQQ's), so the signals are nearly the same as on QQQ; the day size is 2% / TQQQ's
  volatility (about a third of QQQ's size, but QQQ's cap at 100% binds on calm days and TQQQ's rarely
  does, so day risk is similar or a little higher); the overnight hold is 100% of equity in TQQQ, about
  3x QQQ overnight.
- Trial 35, `tidewater_qqq_to_tqqq`: decisions and sizes exactly as Tidewater on QQQ, but every order
  is in TQQQ: about 3x everything, day trades and overnight hold.

Hypothesis: leverage multiplies return and risk alike, so Sharpe can't rise; TQQQ adds wider spreads
(about 1 bp vs QQQ's 0.3), its 0.84%/yr fee, and decay from daily rebalancing in choppy markets, so
Sharpe should fall. Expected: trial 34 30-40%/yr, Sharpe 1.2-1.4, worst drawdown 50-65% (overnight
gaps at 3x, 2020 and 2022); trial 35 45-60%/yr, Sharpe 1.1-1.4, worst drawdown 60-70%.
Pass (each; revised 2026-12-11 before any run, at the user's word that real return is what matters): annual return above Tidewater's over the same days, with Sharpe no more than 0.2 below Tidewater's (SHARPE_MARGIN).
Expected: trial 35 passes on return but may miss the Sharpe margin; trial 34 is closer to Tidewater's
Sharpe.

Reported per year (compounded return): each trial, SPY, QQQ, TQQQ held, and regular Tidewater; then the
whole period's annual return, Sharpe and worst drawdown. Output also saved to
<data dir>/research/trial34_35_tqqq.txt.

    python scripts/measure_tqqq.py
"""

import math
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from statistics import mean, stdev

from ultralisk.backtest import trials
from ultralisk.backtest.runner import DailyRecord, run_noise_backtest
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline.noise import NoiseMomentum
from ultralisk.strategies import TIDEWATER, TIDEWATER_QQQ_TO_TQQQ, TIDEWATER_TQQQ

START, END = date(2016, 4, 1), date(2025, 12, 31)
CASH = 10_000.0
TRADING_DAYS = 252
SHARPE_MARGIN = 0.2  # how far below Tidewater's Sharpe a higher-return version may fall and still pass


def held_returns(provider: AlpacaHistoryProvider, symbol: str, days: list[date]) -> dict[date, float]:
    """Close-to-close return of holding `symbol`, from its last 1-minute close each day."""
    out: dict[date, float] = {}
    prev = None
    for d in days:
        rows = provider.minute_rows(symbol, d) or []
        closes = [r[3] for r in rows if r]
        close = closes[-1] if closes else None
        out[d] = close / prev - 1 if close and prev else 0.0
        prev = close or prev
    return out


def compound(rets: list[float]) -> float:
    return math.prod(1 + r for r in rets) - 1


def sharpe(rets: list[float]) -> float:
    return mean(rets) / stdev(rets) * math.sqrt(TRADING_DAYS) if len(rets) > 1 and stdev(rets) else 0.0


def drawdown(rets: list[float]) -> float:
    nav = peak = 1.0
    worst = 0.0
    for r in rets:
        nav *= 1 + r
        peak = max(peak, nav)
        worst = min(worst, nav / peak - 1)
    return worst


def report(title: str, trial: list[DailyRecord], columns: dict[str, dict[date, float]]) -> list[str]:
    """Per-year table: the trial, then each comparison column, over the trial's days."""
    days = [d.day for d in trial]
    series = {"Trial": {d.day: d.daily_return for d in trial}} | columns
    by_year: dict[int, list[date]] = defaultdict(list)
    for d in days:
        by_year[d.year].append(d)
    names = list(series)
    lines = [title, f"{'Year':<8}" + "".join(f"{n:>12}" for n in names)]
    for year, ds in sorted(by_year.items()):
        lines.append(f"{year:<8}" + "".join(f"{compound([series[n][d] for d in ds]):>12.1%}" for n in names))
    years = len(days) / TRADING_DAYS
    full = {n: [series[n][d] for d in days] for n in names}
    lines.append(f"{'a year':<8}" + "".join(f"{(1 + compound(full[n])) ** (1 / years) - 1:>12.1%}" for n in names))
    lines.append(f"{'Sharpe':<8}" + "".join(f"{sharpe(full[n]):>12.2f}" for n in names))
    lines.append(f"{'worst DD':<8}" + "".join(f"{drawdown(full[n]):>12.1%}" for n in names))
    return lines


def run(numbered: list[tuple[int, NoiseMomentum]], held: list[str], filename: str, margin_rate: float = 0.0) -> None:
    """Run regular Tidewater as the reference, then each numbered trial; print and save the
    per-year tables (trial, SPY, each fund in `held` held, Tidewater) and log each trial."""
    provider = AlpacaHistoryProvider.from_env()
    reference = run_noise_backtest(provider, TIDEWATER, START, END, initial_cash=CASH, benchmark=BENCHMARK)
    days = [d.day for d in reference.daily]
    columns = {"SPY": {d.day: d.benchmark_return or 0.0 for d in reference.daily}}
    columns |= {(s if s == "QQQ" else f"{s} held"): held_returns(provider, s, days) for s in held}
    tidewater = {d.day: d.daily_return for d in reference.daily}
    columns["Tidewater"] = tidewater

    out: list[str] = []
    for number, strategy in numbered:
        result = run_noise_backtest(provider, strategy, START, END, initial_cash=CASH, benchmark=BENCHMARK, margin_rate=margin_rate)
        same = [d for d in result.daily if d.day in tidewater]
        out += report(f"Trial {number}: {strategy.name} ({strategy.description})", same, columns)
        trial_sharpe = sharpe([d.daily_return for d in same])
        reference_sharpe = sharpe([tidewater[d.day] for d in same])
        years = len(same) / TRADING_DAYS
        trial_return = (1 + compound([d.daily_return for d in same])) ** (1 / years) - 1
        reference_return = (1 + compound([tidewater[d.day] for d in same])) ** (1 / years) - 1
        verdict = "PASS" if trial_return > reference_return and trial_sharpe >= reference_sharpe - SHARPE_MARGIN else "FAIL"
        out.append(
            f"Pass rule: return {trial_return:.1%} vs Tidewater {reference_return:.1%} a year, "
            f"Sharpe {trial_sharpe:.2f} vs {reference_sharpe:.2f} (may be up to {SHARPE_MARGIN} lower) -> {verdict}"
        )
        out.append(f"Turnover {result.summary['avg_daily_turnover']:.2f}x equity a day (Tidewater {reference.summary['avg_daily_turnover']:.2f}x)")
        out.append("")
        settings = {
            "bars": "1-minute", "initial_cash": CASH, "cost_bps": None, "benchmark": BENCHMARK,
            "margin_rate": margin_rate, "script": f"scripts/{Path(sys.argv[0]).name}",
        }
        log = trials.record_trial("backtest", strategy, START, END, settings, result.summary)
        out.append(trials.describe(log))
        out.append("")

    text = "\n".join(out)
    print(text)
    folder = DataPaths().research
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(text, encoding="utf-8")


def main() -> None:
    run([(34, TIDEWATER_TQQQ), (35, TIDEWATER_QQQ_TO_TQQQ)], ["QQQ", "TQQQ"], "trial34_35_tqqq.txt")


if __name__ == "__main__":
    main()
