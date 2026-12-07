"""Noise-boundary momentum beyond QQQ: the same rule on 15 more ETFs and on the most liquid stocks.

    python scripts/measure_noise_basket.py [in_sample|validation|holdout]

Declared 2026-12-07 before any result was seen (stock trial 27). Hypothesis: noise_qqq's edge comes
from intraday trend persistence that market-wide forces create (option dealers hedging short gamma,
trend followers and leveraged ETFs rebalancing into the close), not from something peculiar to QQQ.
If so, the same rule, unchanged, works on other liquid ETFs and on large liquid stocks, and an
equal-weighted book of many such streams has a higher Sharpe than QQQ alone.

Rule: exactly trial 14's QQQ vol_cap1 (`noise_momentum` in measure_etf_scalping.py): 14-day noise
bands, checks every 30 minutes, long-short, exit inside max/min(band, VWAP), flat at the close, sized
min(1, 2% / the asset's 14-day daily vol); cost = the asset's 20-day average quoted spread per round
trip (sampled at 09:45, 12:45, 15:45). Nothing tuned per asset.

Universes:
  etfs    SPY, QQQ and BASKET_ETFS (IWM, DIA, TLT, GLD, EFA, EEM and the nine sector SPDRs).
  stocks  each day, the 20 SPX/NDX members passing Rebound's screens (price >= $5, 20-day ADV >= $50M,
          spread <= 5 bps) with the highest 20-day dollar volume, chosen on the previous day's data
          (point in time; a stock's price-break days are skipped).
Each book holds an equal share of equity in each asset tradable that day (1/N of them), so its daily
return is the mean of the assets' sized returns.

Expected: positive on the US equity index ETFs (SPY, QQQ, IWM, DIA) at Sharpe 0.5-1.5; weaker on
sectors (0-0.8); TLT and GLD unclear; EFA and EEM near zero or negative (their markets are closed
during US hours, so their intraday moves are mostly US-driven noise). Stocks: positive gross but
smaller after costs per stock (Sharpe ~0.3 each, more idiosyncratic jumps); the stock book Sharpe
0.8-1.5. Pass, fixed now: the etf book's Sharpe > 1.46 (QQQ alone, trial 14) and at least 10 of the
15 BASKET_ETFS net positive. Reported: per asset Sharpe, t, net bps a day, years positive; per book
the same plus return, max drawdown, return by year, correlation with QQQ alone, and return at SPY's
volatility (study_data.at_volatility: intraday only, so up to 4x with no interest).
"""

import argparse
import sys
from collections import deque
from datetime import timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_etf_scalping import Bars, noise_momentum, to_bars  # noqa: E402
from study_data import at_volatility, load_daily, minute_bars, nav_stats, returns_by_year, t_stat  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import BASKET_ETFS, MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider, load_price_breaks  # noqa: E402

NOISE_DAYS, NOISE_STEP, TARGET_VOL, VOL_DAYS, VOL_CAP = 14, 30, 0.02, 14, 1.0
SPREAD_DAYS, TOP_STOCKS = 20, 20
ETFS = (*MINUTE_ETFS, *BASKET_ETFS)
PASS_SHARPE, PASS_POSITIVE = 1.46, 10


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())
    provider = AlpacaHistoryProvider.from_env()

    # The stock universe per day, chosen on the previous day's daily data.
    data = load_daily(provider, end)
    top: dict = {}
    for t in range(1, len(data.days)):
        if data.days[t] < start - timedelta(days=60):
            continue
        mask, _ = data.screened(provider, t - 1)
        with np.errstate(invalid="ignore"):
            adv = np.where(mask, np.nanmean(data.C[t - 20:t] * data.V[t - 20:t], axis=0), -np.inf)
        best = np.argsort(-adv)[:TOP_STOCKS]
        top[data.days[t]] = {data.ticker[j] for j in best if np.isfinite(adv[j])}
    stocks = sorted(set().union(*top.values()))
    breaks = load_price_breaks()
    print(f"{len(stocks)} stocks were ever among the top {TOP_STOCKS}")

    history: dict[str, deque[Bars]] = {s: deque(maxlen=max(NOISE_DAYS, VOL_DAYS) + 2) for s in (*ETFS, *stocks)}
    spread_hist: dict[str, deque[float]] = {s: deque(maxlen=SPREAD_DAYS) for s in history}
    daily: dict[str, dict] = {s: {} for s in history}  # symbol -> {day: sized net return}
    spy_close: dict = {}
    for d in provider.trading_days(start - timedelta(days=60), end):
        bars = minute_bars(provider, d)
        if not bars:
            continue
        sampled = provider._spreads.load(SPREAD_KIND, d) or {}
        for s in history:
            row = bars.get(s)
            b = to_bars(row) if row else None
            if b is None or d in breaks.get(s, []):
                history[s].clear()  # a gap or a price break: the noise history restarts
                continue
            h = history[s]
            h.append(b)
            if s == "SPY":
                spy_close[d] = b.last
            tradable = s in ETFS or s in top.get(d, set())
            if tradable and d >= start and len(h) > max(NOISE_DAYS, VOL_DAYS) and spread_hist[s]:
                days = list(h)
                i = len(days) - 1
                closes = np.array([p.last for p in days[i - VOL_DAYS - 1:i]])
                vol = float(np.std(np.diff(closes) / closes[:-1]))
                size = min(VOL_CAP, TARGET_VOL / vol) if vol > 0 else VOL_CAP
                cost = float(np.mean(spread_hist[s])) / 1e4
                trades = noise_momentum(days, i, True, {}, NOISE_DAYS, NOISE_STEP)
                daily[s][d] = size * sum(g - cost for g, _ in trades)
            if (x := sampled.get(s)) is not None:
                spread_hist[s].append(x)
        if d.day == 1 or d == end:
            print(f"  {d}", flush=True)

    all_days = sorted({d for s in daily for d in daily[s]})
    results: dict[str, dict[str, float]] = {}

    def describe(name: str, days: list, r: np.ndarray, show: bool = True) -> dict[str, float]:
        years: dict[int, float] = {}
        for d, x in zip(days, r):
            years[d.year] = years.get(d.year, 0.0) + x
        out = nav_stats(np.concatenate([[1.0], np.cumprod(1 + r)])) | {
            "net_bps_per_day": float(r.mean() * 1e4), "t": t_stat(r), "years_positive": int(sum(v > 0 for v in years.values())), "years": len(years)}
        if show:
            print(f"{name:>10} {out['sharpe']:>6.2f} {out['t']:>5.1f} {out['net_bps_per_day']:>+7.2f} {out['annual_return']:>7.1%} "
                  f"{out['max_drawdown']:>7.1%} {out['years_positive']:>3}/{out['years']}")
        return out

    print(f"\nNoise momentum per asset, {all_days[0]} .. {all_days[-1]}, net of costs, vol-sized cap 1")
    print(f"{'':>10} {'Sharpe':>6} {'t':>5} {'bps/day':>7} {'annual':>7} {'maxDD':>7} {'yrs+':>5}")
    for s in ETFS:
        ds = sorted(daily[s])
        results[s] = describe(s, ds, np.array([daily[s][d] for d in ds]))
    stock_results = {s: describe(s, sorted(daily[s]), np.array([daily[s][d] for d in sorted(daily[s])]), show=False)
                     for s in stocks if len(daily[s]) >= 60}
    sharpes = np.array([r["sharpe"] for r in stock_results.values()])
    print(f"\n{len(stock_results)} stocks traded on 60+ days: median Sharpe {np.median(sharpes):.2f}, "
          f"{np.mean(sharpes > 0):.0%} positive; most traded:")
    for s in sorted(stock_results, key=lambda s: -len(daily[s]))[:10]:
        r = stock_results[s]
        print(f"{s:>10} {r['sharpe']:>6.2f} {r['t']:>5.1f} {r['net_bps_per_day']:>+7.2f}  ({len(daily[s])} days)")
    results["stocks_summary"] = {"stocks": len(stock_results), "median_sharpe": float(np.median(sharpes)),
                                 "share_positive": float(np.mean(sharpes > 0))}

    def book(symbols: list[str]) -> np.ndarray:
        return np.array([np.mean(xs) if (xs := [daily[s][d] for s in symbols if d in daily[s]]) else 0.0 for d in all_days])

    books = {"QQQ": np.array([daily["QQQ"].get(d, 0.0) for d in all_days]), "etf_book": book(list(ETFS)),
             "index_book": book(["SPY", "QQQ", "IWM", "DIA"]), "stock_book": book(stocks)}
    books["etf_plus_stock_book"] = (books["etf_book"] + books["stock_book"]) / 2
    closes = np.array([spy_close[d] for d in sorted(spy_close) if d >= all_days[0] - timedelta(days=7)])
    spy_vol = float(np.std(closes[1:] / closes[:-1] - 1) * np.sqrt(252))
    print(f"\nBooks (equal weight across the assets tradable each day); SPY buy-and-hold vol {spy_vol:.1%}")
    print(f"{'':>20} {'Sharpe':>6} {'t':>5} {'bps/day':>7} {'annual':>7} {'maxDD':>7} {'yrs+':>5} | {'corr QQQ':>8} {'at SPY vol':>10} {'maxDD':>7} {'scale':>5}")
    for name, r in books.items():
        out = describe(name, all_days, r, show=False)
        v = at_volatility(r, np.zeros(len(r)), spy_vol)
        corr = float(np.corrcoef(r, books["QQQ"])[0, 1])
        results[name] = out | {"corr_qqq": corr} | {f"spy_vol_{k}": x for k, x in v.items()}
        print(f"{name:>20} {out['sharpe']:>6.2f} {out['t']:>5.1f} {out['net_bps_per_day']:>+7.2f} {out['annual_return']:>7.1%} "
              f"{out['max_drawdown']:>7.1%} {out['years_positive']:>3}/{out['years']} | {corr:>8.2f} {v['annual_return']:>10.1%} "
              f"{v['max_drawdown']:>7.1%} {v['scale']:>5.2f}")

    print("\nReturn by year")
    by_year = {n: returns_by_year([all_days[0], *all_days], np.concatenate([[1.0], np.cumprod(1 + r)])) for n, r in books.items()}
    years = sorted(by_year["etf_book"])
    print(f"{'':>20} " + " ".join(f"{y:>6}" for y in years))
    for n, ys in by_year.items():
        print(f"{n:>20} " + " ".join(f"{ys.get(y, float('nan')):>6.1%}" for y in years))
        results[n] |= {f"return_{y}": v for y, v in ys.items()}

    positive = sum(results[s]["net_bps_per_day"] > 0 for s in BASKET_ETFS)
    passed = results["etf_book"]["sharpe"] > PASS_SHARPE and positive >= PASS_POSITIVE
    print(f"\nPass criterion: {'PASSED' if passed else 'FAILED'} (etf book Sharpe {results['etf_book']['sharpe']:.2f} vs {PASS_SHARPE}; "
          f"{positive}/{len(BASKET_ETFS)} basket ETFs net positive, need {PASS_POSITIVE})")
    settings = {"etfs": list(ETFS), "top_stocks": TOP_STOCKS, "stock_screens": "Rebound's, previous day; top 20-day dollar volume",
                "noise": {"days": NOISE_DAYS, "step": NOISE_STEP, "target_vol": TARGET_VOL, "vol_days": VOL_DAYS, "cap": VOL_CAP},
                "cost": "20-day average spread per round trip", "books": "equal weight across assets tradable that day",
                "pass": {"etf_book_sharpe_above": PASS_SHARPE, "basket_etfs_positive_at_least": PASS_POSITIVE}, "passed": bool(passed)}
    log = trials.record_trial("study", "noise_momentum_basket", all_days[0], all_days[-1], settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
