"""TQQQ Tidewater with the overnight TQQQ hold sold in pre-market instead of at the open (stock trial 42).

    python scripts/download_extended_hours.py --symbol TQQQ   # once, first
    python scripts/measure_tqqq_premarket.py [--start 2016-04-01] [--end 2025-12-31]

Declared 2026-12-14 before any result was seen. Trial 32 found that selling plain Tidewater's QQQ hold
at 07:00 ET instead of the 09:30 open kept the return (24.3% vs 24.0%/yr) and raised Sharpe (1.68 vs
1.51) and cut the worst drawdown (21% vs 26%): QQQ's pre-market move (04:00-09:30) has almost no drift
(+0.3%/yr) but 8.5% vol, so holding through it adds risk without return. TQQQ Tidewater (trial 35, the
live strategy since 2026-12-14) holds 100% of equity in TQQQ overnight, about 3x QQQ, so the same
pre-market noise is tripled. Hypothesis: selling at 07:00 helps TQQQ Tidewater at least as much,
provided TQQQ's pre-market spreads (wider than QQQ's) don't eat the gain.

Rules, as trial 32 with TQQQ for the overnight leg: the day leg is TQQQ Tidewater flat overnight
(QQQ decisions, TQQQ orders, through run_noise_backtest at $10k, half-spread costs); plus 100% of
equity long TQQQ bought at the first trade of the 15:59 minute and sold at the first TQQQ trade at or
after the exit time T (none before 09:30: the 09:30 first trade). Daily return = day return + the
overnight leg's return that morning. Costs: half TQQQ's quoted spread at the buy (15:59 sample) and
at the sale (the latest sample time at or before it), each the median of the previous 20 sampled days
(every 2nd trading day, last SIP quote in a 60 s window, 2 s at 09:30 and 15:59).

The tested exit is 07:00, fixed in advance from trial 32 (not the best of a new grid). The other times
(04:00, 06:00, 08:00, 09:00, 09:15, 09:29) are reported for description only; 09:30 is the baseline
(TQQQ Tidewater as traded, with the open's real spread).

Expected: 09:30 near trial 35 (69%/yr compounded, Sharpe 1.35, worst drawdown 64%), a little lower for
the open's wider spread; 07:00 about the same return, Sharpe +0.1 to +0.2, worst drawdown 5-10 points
smaller. Pass (judged on real return, per the user): 07:00's compounded annual return no more than 2
points below 09:30's, and its Sharpe at least 0.05 higher.

Output also saved to <data dir>/research/trial42_tqqq_premarket.txt.
"""

import argparse
import gzip
import io
import json
import math
from bisect import bisect_right
from collections import defaultdict
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, time
from statistics import median

import numpy as np

from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca import EASTERN
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import TIDEWATER_QQQ_TO_TQQQ

SYMBOL = "TQQQ"
TESTED, BASELINE = time(7), time(9, 30)
EXITS = [time(4), time(6), time(7), time(8), time(9), time(9, 15), time(9, 29), time(9, 30)]
SAMPLES = [time(4), time(5), time(6), time(7), time(8), time(8, 30), time(9), time(9, 15), time(9, 29), time(9, 30)]
SPREAD_DAYS = 20
CASH = 10_000.0
RETURN_MARGIN, SHARPE_GAIN = 0.02, 0.05


def by_year(days: list[date], nav: np.ndarray) -> dict[int, float]:
    out: dict[int, float] = {}
    for k in range(1, len(nav)):
        out[days[k].year] = (1 + out.get(days[k].year, 0.0)) * nav[k] / nav[k - 1] - 1
    return out


def run(start: date, end: date) -> None:
    folder = DataPaths().stock_market / "extended"
    bars: dict[date, list[tuple[time, float]]] = defaultdict(list)  # (minute, open) per ET day
    for year in range(start.year - 1, end.year + 1):
        path = folder / f"{SYMBOL}_{year}.json.gz"
        if path.exists():
            for t, o, *_ in json.load(gzip.open(path, "rt")):
                dt = datetime.fromisoformat(t).astimezone(EASTERN)
                bars[dt.date()].append((dt.time(), o))
    spreads = json.loads((folder / f"{SYMBOL}_spreads.json").read_text())
    sampled_days = sorted(date.fromisoformat(d) for d in spreads)

    def half_spread(day: date, at: time) -> float | None:
        """Half the median quoted spread (fraction) at `at` over the previous SPREAD_DAYS sampled days."""
        i = bisect_right(sampled_days, day) - 1
        values = [s for d in sampled_days[max(0, i - SPREAD_DAYS + 1):i + 1] if (s := spreads[d.isoformat()].get(at.strftime("%H:%M"))) is not None]
        return median(values) / 2 / 10_000 if values else None

    def first_trade(day: date, at: time, before: time) -> tuple[time, float] | None:
        return next(((t, o) for t, o in bars[day] if at <= t < before), None)

    day_leg = replace(TIDEWATER_QQQ_TO_TQQQ, name="tidewater_qqq_to_tqqq_flat", overnight=0.0)
    intraday = run_noise_backtest(AlpacaHistoryProvider.from_env(), day_leg, start, end, initial_cash=CASH, benchmark="SPY")
    days = [d.day for d in intraday.daily]
    intraday_ret = np.array([d.daily_return for d in intraday.daily])
    spy = np.array([d.benchmark_return or 0.0 for d in intraday.daily])
    years = len(days) / 252

    results: dict[str, dict] = {}
    for exit_at in EXITS:
        overnight = np.zeros(len(days))
        late = skipped = 0
        costs = 0.0
        for i in range(1, len(days)):
            prev, day = days[i - 1], days[i]
            buy = first_trade(prev, time(15, 59), time(16))
            buy_cost = half_spread(prev, time(15, 59))
            sale = first_trade(day, exit_at, BASELINE) if exit_at < BASELINE else None
            if sale is None:
                late += exit_at < BASELINE
                sale = first_trade(day, BASELINE, time(16))
            sale_cost = half_spread(day, SAMPLES[bisect_right(SAMPLES, sale[0]) - 1]) if sale else None
            if buy is None or sale is None or buy_cost is None or sale_cost is None:
                skipped += 1
                continue
            overnight[i] = sale[1] * (1 - sale_cost) / (buy[1] * (1 + buy_cost)) - 1
            costs += buy_cost + sale_cost
        rets = intraday_ret + overnight
        nav = np.cumprod(1 + rets)
        peak = np.maximum.accumulate(nav)
        name = exit_at.strftime("%H:%M")
        results[name] = {
            "annual_return": float(rets.mean() * 252), "compounded_annual": float(nav[-1] ** (1 / years) - 1),
            "annual_vol": float(rets.std(ddof=1) * math.sqrt(252)), "sharpe": float(rets.mean() / rets.std(ddof=1) * math.sqrt(252)),
            "max_drawdown": float((nav / peak - 1).min()), "overnight_vol": float(overnight.std(ddof=1) * math.sqrt(252)),
            "cost_per_year": costs / len(days) * 252, "nights_sold_late": late, "nights_skipped": skipped,
            "by_year": by_year(days, nav),
        }
        r = results[name]
        print(f"{name}  {r['compounded_annual']:6.1%}/yr  vol {r['annual_vol']:5.1%}  Sharpe {r['sharpe']:.2f}  worst DD {r['max_drawdown']:6.1%}"
              f"  overnight vol {r['overnight_vol']:5.1%}  cost {r['cost_per_year']:5.1%}/yr  late {late}  skipped {skipped}")
    spy_nav = np.cumprod(1 + spy)
    results["SPY"] = {"annual_return": float(spy.mean() * 252), "compounded_annual": float(spy_nav[-1] ** (1 / years) - 1),
                      "sharpe": float(spy.mean() / spy.std(ddof=1) * math.sqrt(252)), "by_year": by_year(days, spy_nav)}
    print(f"SPY    {results['SPY']['compounded_annual']:6.1%}/yr  Sharpe {results['SPY']['sharpe']:.2f}")

    shown = ["07:00", "09:30", "SPY"]
    print("\nby year     " + "".join(f"{k:>9}" for k in shown))
    for y in sorted(results["SPY"]["by_year"]):
        print(f"{y}        " + "".join(f"{results[k]['by_year'][y]:9.1%}" for k in shown))

    tested, base = results[TESTED.strftime("%H:%M")], results[BASELINE.strftime("%H:%M")]
    passed = tested["compounded_annual"] >= base["compounded_annual"] - RETURN_MARGIN and tested["sharpe"] >= base["sharpe"] + SHARPE_GAIN
    print(f"\n07:00 vs 09:30: {tested['compounded_annual']:.1%} vs {base['compounded_annual']:.1%}/yr, Sharpe {tested['sharpe']:.2f} vs {base['sharpe']:.2f}: "
          f"{'PASS' if passed else 'FAIL'}")
    settings = {"symbol": SYMBOL, "tested_exit": "07:00", "exits": [e.strftime("%H:%M") for e in EXITS], "spread_days": SPREAD_DAYS,
                "initial_cash": CASH, "return_margin": RETURN_MARGIN, "sharpe_gain": SHARPE_GAIN, "passed": passed}
    log = trials.record_trial("study", "tidewater_qqq_to_tqqq_premarket_exit", days[0], days[-1], settings, results)
    print(trials.describe(log))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    args = parser.parse_args()
    out = io.StringIO()
    with redirect_stdout(out):
        run(args.start, args.end)
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / "trial42_tqqq_premarket.txt").write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
