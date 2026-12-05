"""Validation of noise-boundary momentum: one look at 2025 with the rule fixed in advance.

    python scripts/measure_noise_validation.py [validation|holdout]

Declared 2026-12-05, after the in-sample robustness check (trial 14) passed and before any 2025
result was seen. Judged on one rule only:

  PRIMARY: QQQ long_short, 14-day band window, checks every 30 minutes, volatility-sized
  (min(1, 2% / 14-day daily volatility): no leverage), costs = the ETF's 20-day average spread.
  Pass: net return positive and Sharpe > 0.5 over the period. One year is noisy (a true Sharpe of
  1.3 gives a one-year Sharpe below 0.5 about a fifth of the time), so this is a sanity check, not
  proof; a fail means the rule does not go further.

Reported alongside, not judged: SPY and QQQ, long_only and long_short, with unit sizing,
volatility sizing capped at 1 and at 4, and SPY/QQQ buy-and-hold over the same days. Expected
for the primary: positive, Sharpe 0.5-1.5. Logged as one "study".
"""

import argparse
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_etf_scalping import VARIANTS, load_series, noise_momentum  # noqa: E402
from measure_noise_robustness import BASE, SIZINGS, TARGET_VOL, VOL_DAYS, stats  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import AlpacaHistoryProvider  # noqa: E402

PRIMARY = ("QQQ", "long_short", "vol_cap1")
MIN_SHARPE = 0.5


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="validation", choices=["validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    loaded, series, spreads = load_series(provider, start, end)
    index = {d: k for k, d in enumerate(loaded)}

    results: dict[str, dict[str, float]] = {}
    print(f"Noise-boundary momentum, {args.period} {start} .. {end}; {BASE[0]}-day bands, checks every {BASE[1]} minutes; net of costs\n")
    print(f"{'':>28} {'%/yr':>7} {'Sharpe':>6} {'t':>5} {'maxDD':>7} {'net bps/day':>11}")
    for e, seq in series.items():
        bars = [b for _, b in seq]
        held = [(d, b) for d, b in seq if start <= d <= end]
        hold = np.array([b.last / p.last - 1 for (_, p), (_, b) in zip(held, held[1:])]) * 1e4
        results[f"{e}_buy_hold"] = stats([d for d, _ in held[1:]], hold)
        for v in VARIANTS:
            for name, cap in SIZINGS.items():
                days, daily = [], []
                for i, (d, b) in enumerate(seq):
                    if not start <= d <= end:
                        continue
                    past = [x for p in loaded[max(index[d] - 20, 0):index[d]] if (x := spreads[p].get(e)) is not None]
                    cost = float(np.mean(past))
                    size = 1.0
                    if cap is not None:
                        closes = np.array([p.last for p in bars[i - VOL_DAYS - 1:i]])
                        size = min(cap, TARGET_VOL / float(np.std(np.diff(closes) / closes[:-1])))
                    trades = noise_momentum(bars, i, v == "long_short", {}, *BASE)
                    days.append(d)
                    daily.append(size * sum(g * 1e4 - cost for g, _ in trades))
                results[f"{e}_{v}_{name}"] = stats(days, np.array(daily))
        for key in [k for k in results if k.startswith(e)]:
            r = results[key]
            mark = "  <- primary" if key == "_".join(PRIMARY) else ""
            print(f"{key:>28} {r['annual_return']:>7.1%} {r['sharpe']:>6.2f} {r['t']:>5.1f} {r['max_drawdown']:>7.1%} {r['net_bps_per_day']:>11.2f}{mark}")
        print()

    p = results["_".join(PRIMARY)]
    passed = bool(p["net_bps_per_day"] > 0 and p["sharpe"] > MIN_SHARPE)
    print(f"Primary {'PASSED' if passed else 'FAILED'}: Sharpe {p['sharpe']:.2f} (needs > {MIN_SHARPE}), {p['annual_return']:.1%} a year")
    settings = {"band_days": BASE[0], "check_minutes": BASE[1], "target_vol": TARGET_VOL, "vol_days": VOL_DAYS, "sizings": SIZINGS,
                "primary": "_".join(PRIMARY), "pass": f"net positive and Sharpe > {MIN_SHARPE}", "passed": passed}
    log = trials.record_trial("study", "noise_momentum_validation", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
