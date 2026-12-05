"""Robustness of noise-boundary momentum (trial 11) to its settings, sizing and costs.

    python scripts/measure_noise_robustness.py [in_sample|validation|holdout]

Declared 2026-12-05, after trial 11 and before any of these variations was seen. Same rule, data,
fills and costs as `noise_momentum_etf` in measure_etf_scalping.py, varied:

  band window: 10, 14 (published), 20 days of average |move from the open| per minute
  check interval: every 15, 30 (published), 60 minutes
  sizing at 14 days / 30 minutes: unit (trial 11); volatility-scaled as in the paper, size =
    min(cap, 2% / standard deviation of the ETF's daily returns over the previous 14 days), with
    cap 1 (no leverage) and cap 4 (the paper's; intraday margin)
  costs at 14 days / 30 minutes: 2x the spread (slippage beyond the quoted spread)

Pass criterion, fixed now: QQQ long_short Sharpe > 0.7 with t > 2 in at least 7 of the 9 window x
interval cells, and SPY long_short net positive in all 9; and Sharpe > 0.7 on QQQ at 2x costs. If it
passes, validation uses the published 14 days / 30 minutes, whichever cell scores best here (picking
the best cell would fit noise). Expected: passes; 15-minute checks trade more and do no better
after costs; volatility sizing capped at 1 changes little (daily volatility is mostly below 2%, so
the size is mostly the cap), capped at 4 scales return about 2x at a similar Sharpe.

Logged as one "study". Reported per ETF and variant: Sharpe, t over days and net bps a day per
cell; years positive; annual return and max drawdown for the sizing and cost variants.
"""

import argparse
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_etf_scalping import VARIANTS, load_series, noise_momentum  # noqa: E402
from study_data import t_stat  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import AlpacaHistoryProvider  # noqa: E402

WINDOWS = (10, 14, 20)
STEPS = (15, 30, 60)
BASE = (14, 30)
TARGET_VOL, VOL_DAYS = 0.02, 14
SIZINGS = {"unit": None, "vol_cap1": 1.0, "vol_cap4": 4.0}


def stats(days: list, daily: np.ndarray) -> dict[str, float]:
    nav = np.concatenate([[1.0], np.cumprod(1 + daily / 1e4)])
    years: dict[int, float] = {}
    for d, x in zip(days, daily):
        years[d.year] = years.get(d.year, 0.0) + x
    return {"net_bps_per_day": float(daily.mean()), "t": t_stat(daily),
            "sharpe": float(daily.mean() / daily.std() * np.sqrt(252)) if daily.std() > 0 else float("nan"),
            "annual_return": float(nav[-1] ** (252 / len(daily)) - 1), "max_drawdown": float(np.min(nav / np.maximum.accumulate(nav) - 1)),
            "years_positive": int(sum(x > 0 for x in years.values())), "years": len(years)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    loaded, series, spreads = load_series(provider, start, end)
    index = {d: k for k, d in enumerate(loaded)}

    def run(e: str, long_short: bool, window: int, step: int, cap: float | None, cost_mult: float) -> dict[str, float]:
        seq = series[e]
        bars = [b for _, b in seq]
        days, daily = [], []
        for i, (d, b) in enumerate(seq):
            if not start <= d <= end or i <= VOL_DAYS:
                continue
            past = [x for p in loaded[max(index[d] - 20, 0):index[d]] if (x := spreads[p].get(e)) is not None]
            if not past:
                continue
            cost = cost_mult * float(np.mean(past))
            size = 1.0
            if cap is not None:
                closes = np.array([p.last for p in bars[i - VOL_DAYS - 1:i]])
                size = min(cap, TARGET_VOL / float(np.std(np.diff(closes) / closes[:-1])))
            trades = noise_momentum(bars, i, long_short, {}, window, step)
            days.append(d)
            daily.append(size * sum(g * 1e4 - cost for g, _ in trades))
        return stats(days, np.array(daily))

    results: dict[str, dict[str, float]] = {}
    print(f"Noise-boundary momentum robustness, {start} .. {end}; net of costs\n")
    for e in series:
        for v in VARIANTS:
            ls = v == "long_short"
            print(f"== {e} {v}: Sharpe / t / net bps a day   (rows: band window days; columns: check every N minutes)")
            print(f"{'':>6}" + "".join(f"{s:>22}" for s in STEPS))
            for w in WINDOWS:
                cells = []
                for s in STEPS:
                    r = run(e, ls, w, s, None, 1.0)
                    results[f"{e}_{v}_w{w}_s{s}"] = r
                    cells.append(f"{r['sharpe']:>6.2f} {r['t']:>5.1f} {r['net_bps_per_day']:>+6.2f}{'*' if (w, s) == BASE else ' '}")
                print(f"{w:>6}" + "".join(f"{c:>22}" for c in cells))
            for name, cap in SIZINGS.items():
                r = run(e, ls, *BASE, cap, 1.0)
                results[f"{e}_{v}_{name}"] = r
                print(f"  {name:>9}: {r['annual_return']:>6.1%} a year, Sharpe {r['sharpe']:.2f}, max DD {r['max_drawdown']:.1%}, "
                      f"positive {r['years_positive']}/{r['years']} years")
            r = run(e, ls, *BASE, None, 2.0)
            results[f"{e}_{v}_cost2x"] = r
            print(f"  {'2x cost':>9}: {r['annual_return']:>6.1%} a year, Sharpe {r['sharpe']:.2f}, t {r['t']:.1f}\n")

    qqq = [results[f"QQQ_long_short_w{w}_s{s}"] for w in WINDOWS for s in STEPS]
    spy = [results[f"SPY_long_short_w{w}_s{s}"] for w in WINDOWS for s in STEPS]
    passed = (sum(r["sharpe"] > 0.7 and r["t"] > 2 for r in qqq) >= 7 and all(r["net_bps_per_day"] > 0 for r in spy)
              and results["QQQ_long_short_cost2x"]["sharpe"] > 0.7)
    print(f"Pass criterion: {'PASSED' if passed else 'FAILED'} "
          f"(QQQ cells with Sharpe > 0.7 and t > 2: {sum(r['sharpe'] > 0.7 and r['t'] > 2 for r in qqq)}/9; "
          f"SPY cells net positive: {sum(r['net_bps_per_day'] > 0 for r in spy)}/9; QQQ 2x cost Sharpe {results['QQQ_long_short_cost2x']['sharpe']:.2f})")
    settings = {"windows": list(WINDOWS), "steps": list(STEPS), "base": list(BASE), "target_vol": TARGET_VOL, "vol_days": VOL_DAYS,
                "sizings": {k: v for k, v in SIZINGS.items()}, "cost_multipliers": [1, 2], "passed": bool(passed)}
    log = trials.record_trial("study", "noise_momentum_robustness", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
