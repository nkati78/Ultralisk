"""Tidewater with the overnight hold sold in pre-market instead of at the open (stock trial 32).

    python scripts/measure_premarket_exit.py [--start 2016-04-01] [--end 2025-12-31]

Needs scripts/download_extended_hours.py first.

Declared 2026-12-08 before any result was seen. Observation (2016-2025, descriptive): QQQ's
close-to-open return is +12.7%/yr at 13.6% vol, of which after-hours (16:00-20:00) +3.0%/yr,
20:00-04:00 +9.4%/yr and pre-market (04:00-09:30) only +0.3%/yr at 8.5% vol. Hypothesis: the
pre-market move is noise (news is priced by 04:00 through futures; pre-market adds volatility, not
drift), so selling the hold during pre-market keeps the drift and drops variance, raising Sharpe,
as long as the wider pre-market spread doesn't eat the gain.

Rules: Tidewater's intraday leg unchanged (noise_qqq through run_noise_backtest, flat overnight,
$100k), plus 100% of equity long QQQ bought at the first trade of the 15:59 minute, sold at the
first trade at or after the exit time T (if none before 09:30: the 09:30 first trade). Daily return
= intraday return + the overnight leg's return that morning. Costs: half the quoted spread at the
buy (15:59 sample) and at the sale (the latest sample time at or before the sale), each the median
of the previous 20 sampled days (sampled every 2nd trading day, last SIP quote in a 60 s window, 2 s
at 09:30 and 15:59). Variants T: 04:00, 06:00, 07:00, 08:00, 09:00, 09:15, 09:29, and 09:30 (the
baseline: Tidewater as traded, with the open's real spread instead of the backtest's 09:45 one).

Expected: 09:30 near trial 28 (24%/yr, Sharpe ~1.5), a little lower for the open's wider spread.
04:00-06:00 worse (pre-market spreads of several bps in the early years cost more than the drift
they keep); 08:00-09:15 Sharpe +0.05 to +0.15 over 09:30 at about the same return. Pass: the best
pre-market variant's Sharpe at least 0.05 above 09:30's with annual return no more than 1%/yr below.
"""

import argparse
import gzip
import json
import math
import sys
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from statistics import mean, median, stdev

sys.path.insert(0, str(Path(__file__).parent))
from study_data import returns_by_year  # noqa: E402

import numpy as np  # noqa: E402

from ultralisk.backtest import trials  # noqa: E402
from ultralisk.backtest.runner import run_noise_backtest  # noqa: E402
from ultralisk.data.alpaca import EASTERN  # noqa: E402
from ultralisk.data.alpaca_history import AlpacaHistoryProvider  # noqa: E402
from ultralisk.data.paths import DataPaths  # noqa: E402
from ultralisk.strategies import NOISE_QQQ  # noqa: E402

EXITS = [time(4), time(6), time(7), time(8), time(9), time(9, 15), time(9, 29), time(9, 30)]
SAMPLES = [time(4), time(5), time(6), time(7), time(8), time(8, 30), time(9), time(9, 15), time(9, 29), time(9, 30)]
SPREAD_DAYS = 20


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    args = parser.parse_args()
    folder = DataPaths().stock_market / "extended"

    bars: dict[date, list[tuple[time, float]]] = defaultdict(list)  # (minute, open) per ET day
    for year in range(args.start.year - 1, args.end.year + 1):
        path = folder / f"QQQ_{year}.json.gz"
        if path.exists():
            for t, o, *_ in json.load(gzip.open(path, "rt")):
                dt = datetime.fromisoformat(t).astimezone(EASTERN)
                bars[dt.date()].append((dt.time(), o))
    spreads = json.loads((folder / "QQQ_spreads.json").read_text())
    sampled_days = sorted(date.fromisoformat(d) for d in spreads)

    def half_spread(day: date, at: time) -> float | None:
        """Half the median quoted spread (fraction) at `at` over the previous SPREAD_DAYS sampled days."""
        i = bisect_right(sampled_days, day) - 1
        values = [s for d in sampled_days[max(0, i - SPREAD_DAYS + 1):i + 1] if (s := spreads[d.isoformat()].get(at.strftime("%H:%M"))) is not None]
        return median(values) / 2 / 10_000 if values else None

    def first_trade(day: date, at: time, before: time) -> tuple[time, float] | None:
        return next(((t, o) for t, o in bars[day] if at <= t < before), None)

    provider = AlpacaHistoryProvider.from_env()
    intraday = run_noise_backtest(provider, NOISE_QQQ, args.start, args.end, initial_cash=100_000.0, benchmark="SPY")
    days = [d.day for d in intraday.daily]
    intraday_ret = np.array([d.daily_return for d in intraday.daily])
    spy = np.array([d.benchmark_return or 0.0 for d in intraday.daily])

    results: dict[str, dict] = {}
    for exit_at in EXITS:
        overnight = np.zeros(len(days))
        late = costs = 0
        for i in range(1, len(days)):
            prev, day = days[i - 1], days[i]
            buy = first_trade(prev, time(15, 59), time(16))
            buy_cost = half_spread(prev, time(15, 59))
            sale = first_trade(day, exit_at, time(9, 30)) if exit_at < time(9, 30) else None
            if sale is None:
                late += exit_at < time(9, 30)
                sale = first_trade(day, time(9, 30), time(16))
            if buy is None or sale is None or buy_cost is None:
                continue
            sale_cost = half_spread(day, SAMPLES[bisect_right(SAMPLES, sale[0]) - 1])
            if sale_cost is None:
                continue
            overnight[i] = sale[1] * (1 - sale_cost) / (buy[1] * (1 + buy_cost)) - 1
            costs += buy_cost + sale_cost
        rets = intraday_ret + overnight
        nav = np.cumprod(1 + rets)
        peak = np.maximum.accumulate(nav)
        name = exit_at.strftime("%H:%M")
        results[name] = {
            "annual_return": float(rets.mean() * 252), "annual_vol": float(rets.std(ddof=1) * math.sqrt(252)),
            "sharpe": float(rets.mean() / rets.std(ddof=1) * math.sqrt(252)), "max_drawdown": float((nav / peak - 1).min()),
            "overnight_annual_return": float(overnight.mean() * 252), "overnight_vol": float(overnight.std(ddof=1) * math.sqrt(252)),
            "cost_per_year": costs / len(days) * 252, "nights_sold_late": late,
            "by_year": returns_by_year(days, nav),
        }
        r = results[name]
        print(f"{name}  {r['annual_return']:6.1%}/yr  vol {r['annual_vol']:5.1%}  Sharpe {r['sharpe']:.2f}  maxDD {r['max_drawdown']:6.1%}"
              f"  overnight {r['overnight_annual_return']:5.1%}/yr vol {r['overnight_vol']:5.1%}  cost {r['cost_per_year']:5.1%}/yr  late {late}")
    spy_nav = np.cumprod(1 + spy)
    results["SPY"] = {"annual_return": float(spy.mean() * 252), "sharpe": float(spy.mean() / spy.std(ddof=1) * math.sqrt(252)), "by_year": returns_by_year(days, spy_nav)}
    print(f"SPY    {results['SPY']['annual_return']:6.1%}/yr  Sharpe {results['SPY']['sharpe']:.2f}")
    print("by year:", {k: {y: round(v, 3) for y, v in r["by_year"].items()} for k, r in results.items()})

    base = results["09:30"]
    best = max((k for k in results if k not in ("09:30", "SPY")), key=lambda k: results[k]["sharpe"])
    passed = results[best]["sharpe"] >= base["sharpe"] + 0.05 and results[best]["annual_return"] >= base["annual_return"] - 0.01
    print(f"best pre-market exit {best}: {'PASS' if passed else 'FAIL'}")
    settings = {"exits": [e.strftime("%H:%M") for e in EXITS], "spread_days": SPREAD_DAYS, "initial_cash": 100_000, "best": best, "passed": passed}
    log = trials.record_trial("study", "tidewater_premarket_exit", days[0], days[-1], settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
