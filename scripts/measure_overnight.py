"""Overnight drift on the index ETFs (SPY, QQQ), alone and added to noise_qqq's intraday trading.

    python scripts/measure_overnight.py [in_sample|validation|holdout]

Declared 2026-12-07 before any result was seen (stock trial 25). Hypothesis: most of the US equity
index's return is earned overnight, close to open, not during the session (Cliff, Cooper & Gulen
2008; Lou, Polk & Skouras 2019): holding through the close-to-open gap bears risk that can't be
traded away until the open, and that risk is paid for. Rules, nothing tuned:

  overnight     buy at the close (market-on-close: the day's last 1-minute close), sell at the next
                session's open (its first 1-minute open), every day; flat during the session.
  intraday      the complement, for the decomposition: buy at the open, sell at the close.
  buy_hold      hold throughout.
  noise_plus_overnight (QQQ only)  noise_qqq's intraday trading (published 14 days / 30 minutes,
                long-short, sized min(1, 2% / 14-day daily vol), as trial 14's vol_cap1) by day
                plus the overnight hold, on the same equity: they never overlap in time (noise is
                flat at the close and its first check is 10:00, after the open sale).

Costs: overnight pays half the 20-day average quoted spread at the close and a full spread at the open
(spreads are wider at the open than at the 09:45 sample), so 1.5x the spread per night; reported again
at 3x (overnight_3x). Intraday pays one spread per day; noise its own costs as in trial 14. Cash
earns nothing. Adjusted 1-minute bars: dividends show up in the overnight return on the ex-date.

Expected: overnight positive on both, with about half buy-and-hold's volatility and a higher
Sharpe; intraday near zero; overnight return below buy-and-hold's. noise_plus_overnight: Sharpe
above noise alone (1.46 in trial 14), as the two are nearly uncorrelated. Reported for everything:
return, vol, Sharpe, max drawdown, return by year, and return when scaled to SPY's volatility with
margin (study_data.at_volatility: 2x cap and 6% interest on overnight borrowing). "Beats the index"
= that scaled return above SPY buy-and-hold's over the same days.
"""

import argparse
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_etf_scalping import noise_momentum, to_bars  # noqa: E402
from study_data import at_volatility, minute_bars, nav_stats, returns_by_year  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider  # noqa: E402

OPEN_COST, STRESS = 1.5, 3.0  # spreads per overnight round trip
NOISE_DAYS, NOISE_STEP, TARGET_VOL, VOL_DAYS, VOL_CAP = 14, 30, 0.02, 14, 1.0
SPREAD_DAYS = 20


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    loaded = provider.trading_days(start - timedelta(days=60), end)
    bars = {e: [] for e in MINUTE_ETFS}  # (day, Bars)
    spreads = {}
    for d in loaded:
        day = minute_bars(provider, d)
        if not day or not all(day.get(e) for e in MINUTE_ETFS):
            continue
        spreads[d] = provider._spreads.load(SPREAD_KIND, d) or {}
        for e in MINUTE_ETFS:
            bars[e].append((d, to_bars(day[e])))
    days = [d for d, _ in bars["SPY"]]
    first = next(i for i, d in enumerate(days) if d >= start and i > max(NOISE_DAYS, VOL_DAYS, SPREAD_DAYS))
    run = range(first, len(days))
    run_days = [days[t] for t in run]
    print(f"{run_days[0]} .. {run_days[-1]}, {len(run_days)} days\n")

    def spread_bps(e: str, t: int) -> float:
        past = [x for d in days[t - SPREAD_DAYS:t] if (x := spreads[d].get(e)) is not None]
        return float(np.mean(past)) if past else 1.0

    series: dict[str, np.ndarray] = {}  # daily returns over run: day t's session plus the night after it
    overnight_exposure: dict[str, np.ndarray] = {}
    for e in MINUTE_ETFS:
        b = [x for _, x in bars[e]]
        night = np.array([b[t + 1].first_open / b[t].last - 1 if t + 1 < len(b) else 0.0 for t in run])
        session = np.array([b[t].last / b[t].first_open - 1 for t in run])
        hold = np.array([b[t + 1].last / b[t].last - 1 if t + 1 < len(b) else 0.0 for t in run])
        sp = np.array([spread_bps(e, t) / 1e4 for t in run])
        series[f"{e}_overnight"] = night - OPEN_COST * sp
        series[f"{e}_overnight_3x"] = night - STRESS * sp
        series[f"{e}_intraday"] = session - sp
        series[f"{e}_buy_hold"] = hold
        overnight_exposure |= {f"{e}_overnight": np.ones(len(run)), f"{e}_overnight_3x": np.ones(len(run)),
                               f"{e}_intraday": np.zeros(len(run)), f"{e}_buy_hold": np.ones(len(run))}
        if e == "QQQ":
            noise = []
            for t in run:
                closes = np.array([p.last for p in b[t - VOL_DAYS - 1:t]])
                size = min(VOL_CAP, TARGET_VOL / float(np.std(np.diff(closes) / closes[:-1])))
                trades = noise_momentum(b, t, True, {}, NOISE_DAYS, NOISE_STEP)
                noise.append(size * sum(g - spread_bps(e, t) / 1e4 for g, _ in trades))
            series["QQQ_noise"] = np.array(noise)
            series["QQQ_noise_plus_overnight"] = series["QQQ_noise"] + series["QQQ_overnight"]
            overnight_exposure |= {"QQQ_noise": np.zeros(len(run)), "QQQ_noise_plus_overnight": np.ones(len(run))}

    spy_vol = float(series["SPY_buy_hold"].std() * np.sqrt(252))
    results: dict[str, dict[str, float]] = {}
    print(f"{'':>26} {'annual':>7} {'vol':>6} {'Sharpe':>6} {'maxDD':>7} | {'at SPY vol':>10} {'maxDD':>7} {'scale':>5}")
    for name, r in series.items():
        s = nav_stats(np.concatenate([[1.0], np.cumprod(1 + r)]))
        v = at_volatility(r, overnight_exposure[name], spy_vol)
        results[name] = s | {f"spy_vol_{k}": x for k, x in v.items()}
        print(f"{name:>26} {s['annual_return']:>7.1%} {s['annual_vol']:>6.1%} {s['sharpe']:>6.2f} {s['max_drawdown']:>7.1%} | "
              f"{v['annual_return']:>10.1%} {v['max_drawdown']:>7.1%} {v['scale']:>5.2f}")
    corr = float(np.corrcoef(series["QQQ_noise"], series["QQQ_overnight"])[0, 1])
    print(f"\ncorrelation of QQQ noise and QQQ overnight daily returns: {corr:.2f}")
    results["QQQ_noise_plus_overnight"]["correlation_noise_overnight"] = corr

    print("\nReturn by year")
    navs = {n: np.concatenate([[1.0], np.cumprod(1 + r)]) for n, r in series.items()}
    by_year = {n: returns_by_year([run_days[0], *run_days], nav) for n, nav in navs.items()}
    years = sorted(by_year["SPY_buy_hold"])
    print(f"{'':>26} " + " ".join(f"{y:>6}" for y in years))
    for n, ys in by_year.items():
        print(f"{n:>26} " + " ".join(f"{ys.get(y, float('nan')):>6.1%}" for y in years))
        results[n] |= {f"return_{y}": v for y, v in ys.items()}

    settings = {"etfs": list(MINUTE_ETFS), "overnight": "buy at the last 1-minute close, sell at the next first 1-minute open",
                "overnight_cost_spreads": OPEN_COST, "stress_cost_spreads": STRESS, "intraday_cost_spreads": 1.0,
                "noise": {"days": NOISE_DAYS, "step": NOISE_STEP, "target_vol": TARGET_VOL, "vol_days": VOL_DAYS, "cap": VOL_CAP},
                "at_spy_vol": "study_data.at_volatility: 4x cap intraday-only, 2x overnight, 6%/yr on overnight borrowing"}
    log = trials.record_trial("study", "overnight_drift", run_days[0], run_days[-1], settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
