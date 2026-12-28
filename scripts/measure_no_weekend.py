"""ultralisk_strat and ultralisk_3x without the weekend hold (stock trials 55-56).

    python scripts/measure_no_weekend.py

Declared 2026-12-16 before any result was seen, at the user's request. The overnight TQQQ hold is
skipped on nights that span a weekend: the hold bought at the session's last minute is 0 when the next
trading day is in a later ISO week (Friday -> Monday, and Thursday -> Monday or Friday -> Tuesday around
holidays); a mid-week holiday (Wednesday -> Friday) is still held. That evening the book goes flat at the
last minute as on a day without `overnight`. Everything else unchanged, run through run_noise_backtest
itself (overnight_scale = 0 on those nights), so the plain runs are trials 53 (ultralisk_strat, 07:00
sale) and 35 (ultralisk_3x, 09:30 sale): $10k, half-spread costs, fractional longs.

Trial 55 `ultralisk_strat_no_weekend` (07:00 sale), trial 56 `ultralisk_3x_no_weekend` (09:30 sale).
Two periods, separate runs: 2016-04-01..2025-12-31 (the verdict) and 2026-01-01..2026-12-15 (a check).

Hypothesis: a weekend night carries ~2.5 days of news for one night's drift; if the overnight premium is
paid per night rather than per calendar day, skipping weekends cuts risk more than return. Expected
(before running): about a fifth of nights skipped; return 5-15 points a year below plain (the overnight
leg makes most of TQQQ Tidewater's return), Sharpe within 0.1 of plain, worst drawdown a few points
smaller. Pass (as trials 43-49): on 2016-2025, compounded annual return above plain's in the same run,
Sharpe no more than 0.2 below it. Expected to fail on return.

Output also saved to <data dir>/research/trial55_56_no_weekend.txt.
"""

import io
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, timedelta

import numpy as np

from overnight import CASH, line, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_3X, ULTRALISK_STRAT

PERIODS = {"2016-2025": (date(2016, 4, 1), date(2025, 12, 31)), "2026": (date(2026, 1, 1), date(2026, 12, 15))}
OUT = "trial55_56_no_weekend.txt"


def weekend_scale(sessions: list[date]):
    """0 for a hold bought on a session whose next session is in a later ISO week, else 1."""
    following = dict(zip(sessions, sessions[1:]))
    skipped: list[date] = []

    def scale(day: date) -> float:
        nxt = following.get(day)
        if nxt and nxt.isocalendar()[:2] != day.isocalendar()[:2]:
            skipped.append(day)
            return 0.0
        return 1.0

    return scale, skipped


def run() -> None:
    provider = AlpacaHistoryProvider.from_env()
    for number, strategy in ((55, ULTRALISK_STRAT), (56, ULTRALISK_3X)):
        name = f"{strategy.name}_no_weekend"
        print(f"#### trial {number}: {name} ({'07:00' if strategy.overnight_exit else '09:30'} sale)")
        results: dict[str, dict] = {}
        for period, (start, end) in PERIODS.items():
            print(f"== {period} ({start} .. {end})")
            scale, skipped = weekend_scale(provider.trading_days(start, end + timedelta(days=10)))
            runs = {"plain": run_noise_backtest(provider, strategy, start, end, initial_cash=CASH, benchmark="SPY"),
                    "no_weekend": run_noise_backtest(provider, replace(strategy, name=name), start, end,
                                                     initial_cash=CASH, benchmark="SPY", study=StudyHooks(overnight_scale=scale))}
            days = [d.day for d in runs["plain"].daily]
            out = {k: stats(days, np.array([d.daily_return for d in r.daily])) | {"turnover": r.summary["avg_daily_turnover"]}
                   for k, r in runs.items()}
            out["SPY"] = stats(days, np.array([d.benchmark_return or 0.0 for d in runs["plain"].daily]))
            out["nights_skipped"] = len(set(skipped))
            out["nights"] = len(days)
            for k in ("plain", "no_weekend", "SPY"):
                print(line(k, out[k]))
            print(f"weekend nights skipped: {len(set(skipped))} of {len(days)}")
            print(year_table(out, ["plain", "no_weekend", "SPY"]) + "\n")
            results[period] = out
        t, b = results["2016-2025"]["no_weekend"], results["2016-2025"]["plain"]
        ok = passes(t, b)
        print(f"no weekend vs plain, 2016-2025: {t['compounded_annual']:.1%} vs {b['compounded_annual']:.1%}/yr, "
              f"Sharpe {t['sharpe']:.2f} vs {b['sharpe']:.2f}, worst DD {t['max_drawdown']:.1%} vs {b['max_drawdown']:.1%}: "
              f"{'PASS' if ok else 'FAIL'}\n")
        settings = {"strategy": strategy.name, "skip": "hold when the next session is in a later ISO week",
                    "morning_exit": str(strategy.overnight_exit or "09:30"), "initial_cash": CASH, "passed": ok}
        log = trials.record_trial("study", name, PERIODS["2016-2025"][0], PERIODS["2026"][1], settings, results)
        print(trials.describe(log) + "\n")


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
