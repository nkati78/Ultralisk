"""Daily timing rules on the index ETFs (SPY, QQQ): RSI(2) pullbacks and a 200-day trend filter.

    python scripts/measure_etf_timing.py [in_sample|validation|holdout]

Declared 2026-12-04 before any result was seen. Two rules, textbook settings, none tuned, each run
on SPY and on QQQ:

  rsi2_pullback  (Connors) while the price is above its 200-day SMA, buy when RSI(2) < 10; sell
                 when the price closes above its 5-day SMA or RSI(2) > 70. Hypothesis: sharp
                 short dips in an index in a long-term uptrend are overreactions that revert.
                 Expected: high win rate, small gains per trade, in the market ~20-30% of days,
                 a Sharpe near or above buy-and-hold with far lower return.
  trend_sma200   hold the ETF while its price is above its 200-day SMA, else cash. Hypothesis:
                 big drawdowns happen below the line. Expected: return slightly below
                 buy-and-hold, much smaller max drawdown, Sharpe a little higher.

Daily closes are each day's last 1-minute close (market/stocks/bars1; QQQ is not in the daily cache).
Decisions use the closes through the previous day plus the 15:58 price (the second-to-last
1-minute close) as today's provisional close; trades fill at the day's last 1-minute close
(market-on-close). Cash earns nothing. Cost: half the ETF's 20-day average quoted spread on each
buy and sell. Compared with buy-and-hold of the same ETF and with SPY. Logged as one "study".
"""

import argparse
import sys
from datetime import date

import numpy as np

from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from study_data import minute_bars, nav_stats, returns_by_year, wilder_rsi  # noqa: E402

SMA_TREND, SMA_EXIT = 200, 5
RSI_DAYS, BUY_BELOW, SELL_ABOVE = 2, 10.0, 70.0
RULES = ("rsi2_pullback", "trend_sma200")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    days = provider.trading_days(date(2016, 4, 1), end)  # the 1-minute history starts here
    close = {e: [] for e in MINUTE_ETFS}
    decide = {e: [] for e in MINUTE_ETFS}
    spread = {e: [] for e in MINUTE_ETFS}
    kept = []
    for d in days:
        bars = minute_bars(provider, d)
        if bars is None or not all(bars.get(e) for e in MINUTE_ETFS):
            continue
        sampled = provider._spreads.load(SPREAD_KIND, d) or {}
        kept.append(d)
        for e in MINUTE_ETFS:
            row = bars[e]
            close[e].append(next(b[3] for b in reversed(row) if b))
            decide[e].append(next(b[3] for b in reversed(row[:-1]) if b))
            spread[e].append(sampled.get(e) if sampled.get(e) is not None else np.nan)
    days = kept
    first = next(i for i, d in enumerate(days) if d >= start and i >= SMA_TREND)
    run = list(range(first, len(days)))
    print(f"{days[first]} .. {days[-1]}, {len(run)} days")

    results: dict[str, dict[str, float]] = {}
    navs: dict[str, np.ndarray] = {}
    for e in MINUTE_ETFS:
        c = np.array(close[e])
        dp = np.array(decide[e])
        sp = np.array(spread[e])
        navs[f"{e}_buy_hold"] = c[run] / c[run[0]]
        for rule in RULES:
            cash, shares, entry_value = 1.0, 0.0, 0.0
            nav, in_market, trades, switches = [], [], [], 0
            for t in run:
                hist = np.append(c[t - SMA_TREND:t], dp[t])
                above = hist[-1] > hist[-SMA_TREND:].mean()
                half = (np.nanmean(sp[max(t - 20, 0):t]) if not np.all(np.isnan(sp[max(t - 20, 0):t])) else 1.0) / 2 / 1e4
                if rule == "trend_sma200":
                    want = above
                else:
                    rsi = wilder_rsi(hist[-(RSI_DAYS * 10 + 1):, None], RSI_DAYS)[-1, 0]
                    if shares:
                        want = not (hist[-1] > hist[-SMA_EXIT:].mean() or rsi > SELL_ABOVE)
                    else:
                        want = above and rsi < BUY_BELOW
                if want and not shares:
                    entry_value = cash
                    shares = cash * (1 - half) / c[t]
                    cash = 0.0
                    switches += 1
                elif not want and shares:
                    cash = shares * c[t] * (1 - half)
                    trades.append(cash / entry_value - 1)
                    shares = 0.0
                    switches += 1
                nav.append(cash + shares * c[t])
                in_market.append(shares > 0)
            if shares:  # open at the end: valued at the last close
                trades.append(shares * c[run[-1]] / entry_value - 1)
            nav_arr = np.array(nav)
            navs[f"{e}_{rule}"] = nav_arr
            years = len(run) / 252
            results[f"{e}_{rule}"] = {
                **nav_stats(nav_arr), "trades": len(trades), "trades_per_year": len(trades) / years,
                "switches_per_year": switches / years, "win_rate": float(np.mean([x > 0 for x in trades])) if trades else float("nan"),
                "avg_trade": float(np.mean(trades)) if trades else float("nan"), "time_in_market": float(np.mean(in_market)),
            }
    for e in MINUTE_ETFS:
        results[f"{e}_buy_hold"] = nav_stats(navs[f"{e}_buy_hold"])

    run_days = [days[t] for t in run]
    print(f"\n{'':>22} {'annual':>7} {'vol':>6} {'Sharpe':>6} {'maxDD':>7} {'trades/yr':>9} {'win':>5} {'avg trade':>9} {'in mkt':>6}")
    for name, r in results.items():
        extra = (f"{r['trades_per_year']:>9.1f} {r['win_rate']:>5.0%} {r['avg_trade']:>9.2%} {r['time_in_market']:>6.0%}"
                 if "trades" in r else "")
        print(f"{name:>22} {r['annual_return']:>7.1%} {r['annual_vol']:>6.1%} {r['sharpe']:>6.2f} {r['max_drawdown']:>7.1%} {extra}")
    by_year = {name: returns_by_year(run_days, nav) for name, nav in navs.items()}
    years_list = sorted(by_year[f"{MINUTE_ETFS[0]}_buy_hold"])
    print("\nReturn by year")
    print(f"{'':>22} " + " ".join(f"{y:>6}" for y in years_list))
    for name, ys in by_year.items():
        print(f"{name:>22} " + " ".join(f"{ys[y]:>6.1%}" for y in years_list))
        results[name] |= {f"return_{y}": v for y, v in ys.items()}

    settings = {"etfs": list(MINUTE_ETFS), "rules": list(RULES), "sma_trend": SMA_TREND, "sma_exit": SMA_EXIT, "rsi_days": RSI_DAYS,
                "buy_below": BUY_BELOW, "sell_above": SELL_ABOVE, "fill": "last 1-minute close, decided on the 15:58 price",
                "cost": "half the 20-day average spread per side"}
    log = trials.record_trial("study", "etf_daily_timing", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
