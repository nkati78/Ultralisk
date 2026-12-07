"""Volatility-managed index ETFs (SPY, QQQ), with and without the 200-day trend filter.

    python scripts/measure_vol_managed.py [in_sample|validation|holdout]

Declared 2026-12-07 before any result was seen (stock trial 26). Hypothesis (Moreira & Muir 2017):
volatility clusters but expected returns don't rise with it, so holding less when recent volatility
is high and more when it is low raises the Sharpe ratio; with margin, the higher Sharpe becomes a
higher return than buy-and-hold at the same risk. The trend filter (trial 6: Sharpe 0.97/1.08 vs
0.83/0.93, half the drawdown) is tested on top. Rules, textbook settings, nothing tuned:

  vol_capC        weight = min(C, 15% / realized vol), realized vol = annualized standard deviation
                  of the last 20 daily close-to-close returns (today's from the 15:58 price), C = 1
                  (no borrowing) or 2 (Reg T overnight margin).
  vol_trend_capC  the same, but weight 0 while the 15:58 price is below the 200-day SMA of closes.
  buy_hold        weight 1.

Trades at the close (the day's last 1-minute close), decided on the 15:58 price, only when the target
weight differs from the current one by more than 0.1 (otherwise the weight drifts with the price).
Cost: half the 20-day average quoted spread on each trade's notional. Borrowing (weight > 1) pays 6% a
year; cash earns nothing. All variants start on the 200th day so they cover the same days.

Expected: vol_cap1 Sharpe ~0.1-0.2 above buy-and-hold with lower return; vol_cap2 return above
buy-and-hold's at a similar or higher Sharpe; the trend filter cuts the max drawdown further. Reported:
return, vol, Sharpe, max drawdown, average weight, trades a year, return by year, and return at SPY's
volatility (study_data.at_volatility). "Beats the index" = return above SPY buy-and-hold's, as run
(cap 2) or at SPY's volatility.
"""

import argparse
import sys
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from study_data import MARGIN_RATE, at_volatility, minute_bars, nav_stats, returns_by_year  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider  # noqa: E402

TARGET, VOL_DAYS, SMA_DAYS, BAND = 0.15, 20, 200, 0.1
CAPS = (1.0, 2.0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    close = {e: [] for e in MINUTE_ETFS}
    decide = {e: [] for e in MINUTE_ETFS}
    spread = {e: [] for e in MINUTE_ETFS}
    days = []
    for d in provider.trading_days(date(2016, 4, 1), end):  # the 1-minute history starts here
        bars = minute_bars(provider, d)
        if bars is None or not all(bars.get(e) for e in MINUTE_ETFS):
            continue
        sampled = provider._spreads.load(SPREAD_KIND, d) or {}
        days.append(d)
        for e in MINUTE_ETFS:
            row = bars[e]
            close[e].append(next(b[3] for b in reversed(row) if b))
            decide[e].append(next(b[3] for b in reversed(row[:-1]) if b))
            spread[e].append(sampled.get(e) if sampled.get(e) is not None else np.nan)
    first = next(i for i, d in enumerate(days) if d >= start and i >= SMA_DAYS)
    run = list(range(first, len(days)))
    run_days = [days[t] for t in run]
    print(f"{run_days[0]} .. {run_days[-1]}, {len(run)} days\n")

    series: dict[str, np.ndarray] = {}
    exposure: dict[str, np.ndarray] = {}
    extra: dict[str, dict[str, float]] = {}
    for e in MINUTE_ETFS:
        c, dp, sp = np.array(close[e]), np.array(decide[e]), np.array(spread[e])
        variants = {"buy_hold": (None, False)} | {f"vol_cap{int(k)}": (k, False) for k in CAPS} | {f"vol_trend_cap{int(k)}": (k, True) for k in CAPS}
        for name, (cap, trend) in variants.items():
            w, rets, held, trades = 0.0, [], [], 0
            for t in run:
                if cap is None:
                    target = 1.0
                else:
                    hist = np.append(c[t - VOL_DAYS:t], dp[t])
                    vol = float(np.std(np.diff(hist) / hist[:-1]) * np.sqrt(252))
                    target = min(cap, TARGET / vol)
                    if trend and dp[t] < np.append(c[t - SMA_DAYS + 1:t], dp[t]).mean():
                        target = 0.0
                cost = 0.0
                if abs(target - w) > BAND or (target == 0.0 and w > 0) or t == run[0]:
                    window = sp[max(t - 20, 0):t]
                    half = (np.nanmean(window) if not np.all(np.isnan(window)) else 1.0) / 2 / 1e4
                    cost = abs(target - w) * half
                    trades += target != w
                    w = target
                nxt = c[t + 1] / c[t] - 1 if t + 1 < len(c) else 0.0
                r = w * nxt - cost - max(w - 1, 0) * MARGIN_RATE / 252
                rets.append(r)
                held.append(w)
                w = w * (1 + nxt) / (1 + r) if 1 + r > 0 else 0.0  # the weight drifts with the price
            key = f"{e}_{name}"
            series[key], exposure[key] = np.array(rets), np.array(held)
            extra[key] = {"avg_weight": float(np.mean(held)), "trades_per_year": trades / (len(run) / 252)}

    spy_vol = float(series["SPY_buy_hold"].std() * np.sqrt(252))
    results: dict[str, dict[str, float]] = {}
    print(f"{'':>22} {'annual':>7} {'vol':>6} {'Sharpe':>6} {'maxDD':>7} {'avg w':>5} {'tr/yr':>5} | {'at SPY vol':>10} {'maxDD':>7} {'scale':>5}")
    for name, r in series.items():
        s = nav_stats(np.concatenate([[1.0], np.cumprod(1 + r)]))
        v = at_volatility(r, exposure[name], spy_vol)
        results[name] = s | extra[name] | {f"spy_vol_{k}": x for k, x in v.items()}
        print(f"{name:>22} {s['annual_return']:>7.1%} {s['annual_vol']:>6.1%} {s['sharpe']:>6.2f} {s['max_drawdown']:>7.1%} "
              f"{extra[name]['avg_weight']:>5.2f} {extra[name]['trades_per_year']:>5.0f} | "
              f"{v['annual_return']:>10.1%} {v['max_drawdown']:>7.1%} {v['scale']:>5.2f}")

    print("\nReturn by year")
    by_year = {n: returns_by_year([run_days[0], *run_days], np.concatenate([[1.0], np.cumprod(1 + r)])) for n, r in series.items()}
    years = sorted(by_year["SPY_buy_hold"])
    print(f"{'':>22} " + " ".join(f"{y:>6}" for y in years))
    for n, ys in by_year.items():
        print(f"{n:>22} " + " ".join(f"{ys.get(y, float('nan')):>6.1%}" for y in years))
        results[n] |= {f"return_{y}": v for y, v in ys.items()}

    settings = {"etfs": list(MINUTE_ETFS), "target_vol": TARGET, "vol_days": VOL_DAYS, "sma_days": SMA_DAYS, "caps": list(CAPS),
                "rebalance_band": BAND, "margin_rate": MARGIN_RATE, "fill": "last 1-minute close, decided on the 15:58 price",
                "cost": "half the 20-day average spread on traded notional"}
    log = trials.record_trial("study", "vol_managed_etf", run_days[0], run_days[-1], settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
