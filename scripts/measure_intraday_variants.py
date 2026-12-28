"""Five changes to ultralisk_strat's day trading (stock trials 57-61).

    python scripts/measure_intraday_variants.py

Declared 2026-12-16 before any result was seen, at the user's request (the overnight hold is settled; this looks
for gains in the day part). Each variant changes one thing in `ultralisk_strat` (QQQ noise bands checked every
30 minutes from 10:00, orders in TQQQ, the hold sold at 07:00) through run_noise_backtest's hooks, so the
baseline is trial 53's engine: $10k, half-spread costs, fractional longs, whole-share shorts.

- 57 `ultralisk_strat_long_only`: no intraday shorts. QQQ drifts up, so a short trades against the drift; shorts
  are also whole shares only. Expected: return 2-8 points a year below the baseline (shorts earned in 2018 and
  2022), Sharpe within 0.1. Fail.
- 58 `ultralisk_strat_trend_shorts`: shorts only when QQQ's previous close is below its 200-day average of
  closes (last 1-minute closes, cached from 2016-04, so the filter starts once 200 closes exist, about Jan 2017;
  before then shorts are allowed). Expected: within 3 points of the baseline, smaller losses in rallies. Unsure.
- 59 `ultralisk_strat_0945`: an extra check at 09:45 (decided on the 09:44 close) before the 10:00 ... 15:30
  ones. Expected: 1-5 points below; faster checks traded more breakouts that reversed (trials 14, 31). Fail.
- 60 `ultralisk_strat_skip_quiet`: no day trades when the previous VXN close is below the 25th percentile of the
  252 closes before it (quiet markets, fewer real breakouts); the overnight hold is still bought. Expected: 2-6
  points below (the day leg also earns on quiet days), Sharpe within 0.1. Fail.
- 61 `ultralisk_strat_band_exit`: exit a long below the upper band, a short above the lower band, without the
  VWAP (the rule exits at max(band, VWAP) / min(band, VWAP)). Expected: within 3 points, a little worse;
  Zarattini et al. found the VWAP exit helps.

Not run (need a new engine piece): an opening-range breakout trigger, a trailing stop, skipping FOMC afternoons (no
meeting-date data held).

Periods: 2016-04-01..2025-12-31 (the verdict) and 2026-01-01..2026-12-15 (a check), separate runs; also reported
chained over both (the user's results format: each year, compounded a year, Sharpe, worst drawdown, $10k in 2016
became), with the daily returns saved to trial57_61_daily.json. Pass (as
trials 43-56): on 2016-2025, compounded annual return above the baseline's in the same run, Sharpe no more than
0.2 below it. Output also saved to <data dir>/research/trial57_61_intraday.txt.
"""

import io
import json
from bisect import bisect_left
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date

import numpy as np

from overnight import CASH, line, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import ULTRALISK_STRAT

PERIODS = {"2016-2025": (date(2016, 4, 1), date(2025, 12, 31)), "2026": (date(2026, 1, 1), date(2026, 12, 15))}
OUT = "trial57_61_intraday.txt"
SMA_DAYS, VXN_DAYS, VXN_QUANTILE = 200, 252, 0.25


def qqq_closes(provider: AlpacaHistoryProvider) -> tuple[list[date], list[float]]:
    """QQQ's last 1-minute close each session (the daily cache holds QQQ only from 2026-12-02)."""
    days, closes = [], []
    for d in provider.trading_days(date(2015, 11, 1), PERIODS["2026"][1]):
        rows = provider.minute_rows("QQQ", d)
        last = next((r[3] for r in reversed(rows or []) if r), None)
        if last:
            days.append(d)
            closes.append(last)
    return days, closes


def trend_shorts(provider: AlpacaHistoryProvider):
    days, closes = qqq_closes(provider)

    def mode(day: date) -> str:
        i = bisect_left(days, day)  # closes before `day`
        if i < SMA_DAYS:
            return "long_short"
        return "long_short" if closes[i - 1] < sum(closes[i - SMA_DAYS:i]) / SMA_DAYS else "long_only"

    return mode


def skip_quiet():
    raw = json.loads((DataPaths().macro / "VXNCLS.json").read_text())["observations"]
    days = sorted(date.fromisoformat(d) for d in raw)
    values = [raw[d.isoformat()] for d in days]

    def mode(day: date) -> str:
        i = bisect_left(days, day)
        return "flat" if values[i - 1] < np.quantile(values[i - VXN_DAYS:i], VXN_QUANTILE) else "long_short"

    return mode


def results_table(full: dict[str, dict], days: list[date]) -> str:
    """Years as rows, strategies as columns, then a year compounded, Sharpe, worst drawdown, $10k grown."""
    names = list(full)
    rows = [f"{days[0]} .. {days[-1]}", "Year           " + "".join(f"{k:>14}" for k in names)]
    for y in sorted(full[names[0]]["by_year"]):
        rows.append(f"{y}           " + "".join(f"{full[k]['by_year'][y]:14.1%}" for k in names))
    rows.append("A year         " + "".join(f"{full[k]['compounded_annual']:14.1%}" for k in names))
    rows.append("Sharpe         " + "".join(f"{full[k]['sharpe']:14.2f}" for k in names))
    rows.append("Worst drawdown " + "".join(f"{full[k]['max_drawdown']:14.0%}" for k in names))
    rows.append("$10k became    " + "".join(f"{full[k]['ten_k']:14,.0f}" for k in names))
    return "\n".join(rows) + "\n"


def run() -> None:
    provider = AlpacaHistoryProvider.from_env()
    base = ULTRALISK_STRAT
    variants = {
        57: ("long_only", {"day_mode": lambda day: "long_only"}),
        58: ("trend_shorts", {"day_mode": trend_shorts(provider)}),
        59: ("0945", {"checks": lambda n: [14] + noise.check_minutes(n, 30)}),
        60: ("skip_quiet", {"day_mode": skip_quiet()}),
        61: ("band_exit", {"vwap_exit": False}),
    }
    results: dict[str, dict[str, dict]] = {}
    chained: dict[str, list[float]] = {}
    all_days: list[date] = []
    for period, (start, end) in PERIODS.items():
        print(f"== {period} ({start} .. {end})")
        runs = {"baseline": run_noise_backtest(provider, base, start, end, initial_cash=CASH, benchmark="SPY")}
        for number, (suffix, hooks) in variants.items():
            runs[suffix] = run_noise_backtest(provider, replace(base, name=f"{base.name}_{suffix}"), start, end,
                                              initial_cash=CASH, benchmark="SPY", study=StudyHooks(**hooks))
        days = [d.day for d in runs["baseline"].daily]
        out = {k: stats(days, np.array([d.daily_return for d in r.daily])) | {"turnover": r.summary["avg_daily_turnover"],
                                                                            "fills": sum(d.fills for d in r.daily)}
               for k, r in runs.items()}
        out["SPY"] = stats(days, np.array([d.benchmark_return or 0.0 for d in runs["baseline"].daily]))
        all_days += days
        for k, r in runs.items():
            chained.setdefault(k, []).extend(d.daily_return for d in r.daily)
        chained.setdefault("SPY", []).extend(d.benchmark_return or 0.0 for d in runs["baseline"].daily)
        for k in out:
            print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))
        print(year_table(out, list(out)) + "\n")
        results[period] = out
    full = {k: stats(all_days, np.array(v)) | {"ten_k": 10_000 * float(np.prod(1 + np.array(v)))} for k, v in chained.items()}
    results["2016-2026"] = full
    print(results_table(full, all_days))
    (DataPaths().research / "trial57_61_daily.json").write_text(
        json.dumps({"days": [d.isoformat() for d in all_days]} | chained), encoding="utf-8")
    for number, (suffix, _) in variants.items():
        t, b = results["2016-2025"][suffix], results["2016-2025"]["baseline"]
        ok = passes(t, b)
        print(f"trial {number} {suffix} vs baseline, 2016-2025: {t['compounded_annual']:.1%} vs {b['compounded_annual']:.1%}/yr, "
              f"Sharpe {t['sharpe']:.2f} vs {b['sharpe']:.2f}, worst DD {t['max_drawdown']:.1%} vs {b['max_drawdown']:.1%}: "
              f"{'PASS' if ok else 'FAIL'}")
        settings = {"strategy": base.name, "variant": suffix, "initial_cash": CASH, "passed": ok}
        mine = {p: {k: r[k] for k in ("baseline", suffix, "SPY")} for p, r in results.items()}
        log = trials.record_trial("study", f"{base.name}_{suffix}", PERIODS["2016-2025"][0], PERIODS["2026"][1], settings, mine)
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
