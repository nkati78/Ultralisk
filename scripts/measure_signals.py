"""Information coefficient of 10 pre-declared price/volume signals, on full daily history.

    python scripts/measure_signals.py [in_sample|validation|holdout]

Declared 2026-12-04, with the expected IC (EXPECTED_IC, from the literature, for large caps at a
1-month horizon) written down before any result was seen. Unlike measure_ic.py this reads the
whole daily cache, so signals can use up to 252 days of history (the pipeline's 60-day window
would rule out 12-month momentum, 52-week highs and 200-day averages).

Signal at day t's close; IC = Spearman rank correlation with the return from t's close to the
close h trading days later (forward returns stay inside the period). t-stats use non-overlapping
days (every h-th day). Universes: "liquid" = S&P 500 / Nasdaq-100 members (that day) with
price >= $5 and 20-day dollar volume >= $50M; "screened" also needs a 20-day average quoted
spread <= 5 bps (Rebound's screens). A stock needs the signal's full window of closes.
Logged to the research trial log as one "study" holding all 10 hypotheses.
"""

import argparse
import math
from collections import defaultdict
from datetime import date, timedelta
from statistics import mean, stdev

import numpy as np

from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import BENCHMARK, SPREAD_KIND, AlpacaHistoryProvider, _load

HORIZONS = (5, 21)
MIN_PRICE, MIN_ADV, MAX_SPREAD = 5.0, 50_000_000.0, 5.0

# Expected 1-month rank IC, declared before measuring (large-cap estimates from the literature).
EXPECTED_IC = {
    "mom_12_1": 0.020,        # Jegadeesh & Titman (1993); weaker in large caps since 2000
    "mom_6_1": 0.015,         # same effect, shorter formation window
    "resid_mom_12_1": 0.030,  # Blitz, Huij & Martens (2011): momentum net of market beta, steadier
    "smooth_mom": 0.025,      # Da, Gurun & Warachka (2014) "frog in the pan": gradual trends persist
    "high_52w": 0.020,        # George & Hwang (2004): anchoring to the 52-week high
    "trend_sma200": 0.015,    # time-series trend: price above its 200-day average
    "low_vol": 0.005,         # low-volatility anomaly: mainly risk-adjusted; raw-return IC near 0
    "low_beta": 0.000,        # betting against beta: raw returns flat, Sharpe higher
    "anti_lottery": 0.020,    # Bali, Cakici & Whitelaw (2011): low max daily return beats lottery stocks
    "volume_shock": 0.010,    # Gervais, Kaniel & Mingelgrin (2001): high-volume return premium
}
WINDOW = 252  # longest history any signal needs


def zscore(x: np.ndarray) -> np.ndarray:
    return (x - np.nanmean(x)) / np.nanstd(x)


def signals_at(t: int, C: np.ndarray, V: np.ndarray, R: np.ndarray, m: np.ndarray) -> dict[str, np.ndarray]:
    """All signals at close t (index into the day axis), one value per symbol, NaN if not enough data."""
    full = ~np.isnan(C[t - WINDOW:t + 1]).any(axis=0)
    out: dict[str, np.ndarray] = {}
    mom = C[t - 21] / C[t - 252] - 1
    out["mom_12_1"] = mom
    out["mom_6_1"] = C[t - 21] / C[t - 126] - 1

    form = R[t - 251:t - 20]  # daily log returns over the 12-1 formation window
    mk = m[t - 251:t - 20]
    mc = mk - mk.mean()
    beta = (mc @ np.nan_to_num(form - form.mean(axis=0))) / (mc @ mc)
    # Return net of the market's contribution (beta x SPY), keeping the stock's own drift, per unit of its noise.
    resid = form - np.outer(mk, beta)
    out["resid_mom_12_1"] = resid.mean(axis=0) / resid.std(axis=0)

    up = (form > 0).mean(axis=0) - (form < 0).mean(axis=0)
    out["smooth_mom"] = zscore(np.where(full, mom, np.nan)) + zscore(np.where(full, up, np.nan))
    out["high_52w"] = C[t] / np.max(C[t - 251:t + 1], axis=0)
    out["trend_sma200"] = C[t] / C[t - 199:t + 1].mean(axis=0) - 1
    out["low_vol"] = -R[t - 59:t + 1].std(axis=0)

    yr, myr = R[t - 251:t + 1], m[t - 251:t + 1]
    mcy = myr - myr.mean()
    out["low_beta"] = -(mcy @ np.nan_to_num(yr - yr.mean(axis=0))) / (mcy @ mcy)
    out["anti_lottery"] = -R[t - 20:t + 1].max(axis=0)
    out["volume_shock"] = np.log(V[t - 4:t + 1].mean(axis=0) / V[t - 64:t - 4].mean(axis=0))
    return {k: np.where(full, v, np.nan) for k, v in out.items()}


def spearman(x: np.ndarray, y: np.ndarray) -> float:
    rx, ry = x.argsort().argsort().astype(float), y.argsort().argsort().astype(float)
    rx -= rx.mean()
    ry -= ry.mean()
    return float(rx @ ry / math.sqrt((rx @ rx) * (ry @ ry)))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    all_days = provider.trading_days(date(2015, 1, 1), end)
    daily = {d: b for d in all_days if (b := _load(provider._cache / "daily" / f"{d.isoformat()}.json.gz"))}
    days = sorted(daily)
    symbols = sorted({s for b in daily.values() for s in b})
    col = {s: i for i, s in enumerate(symbols)}
    C = np.full((len(days), len(symbols)), np.nan)
    V = np.full((len(days), len(symbols)), np.nan)
    for i, d in enumerate(days):
        for s, (c, v) in daily[d].items():
            C[i, col[s]], V[i, col[s]] = c, v
    with np.errstate(divide="ignore", invalid="ignore"):
        R = np.log(C[1:] / C[:-1])
    R = np.vstack([np.full(len(symbols), np.nan), R])
    m = R[:, col[BENCHMARK]]
    dollar = C * V

    spread_cache: dict[date, dict[str, float | None]] = {}

    def avg_spread(i: int) -> np.ndarray:
        vals: dict[str, list[float]] = defaultdict(list)
        for d in days[i - 19:i + 1]:
            if d not in spread_cache:
                spread_cache[d] = provider._spreads.load(SPREAD_KIND, d) or {}
            for s, x in spread_cache[d].items():
                if x is not None:
                    vals[s].append(x)
        out = np.full(len(symbols), np.nan)
        for s, xs in vals.items():
            if s in col:
                out[col[s]] = mean(xs)
        return out

    in_period = [i for i, d in enumerate(days) if start <= d <= end and i >= WINDOW]
    last = max(in_period)
    ics: dict[tuple[str, str, int], list[tuple[int, date, float]]] = defaultdict(list)
    for n, t in enumerate(in_period):
        d = days[t]
        members = {s for ix in ("SPX", "NDX") for s in provider.index_constituents(ix, d)}
        liquid = np.zeros(len(symbols), dtype=bool)
        liquid[[col[s] for s in members if s in col]] = True
        with np.errstate(invalid="ignore"):
            liquid &= (C[t] >= MIN_PRICE) & (np.nanmean(dollar[t - 19:t + 1], axis=0) >= MIN_ADV)
        with np.errstate(invalid="ignore"):
            screened = liquid & (avg_spread(t) <= MAX_SPREAD)
        with np.errstate(divide="ignore", invalid="ignore"):
            sig = signals_at(t, C, V, R, m)
        for h in HORIZONS:
            if t + h > last:
                continue
            fwd = C[t + h] / C[t] - 1
            for name, x in sig.items():
                for group, mask in (("liquid", liquid), ("screened", screened)):
                    ok = mask & ~np.isnan(x) & ~np.isnan(fwd)
                    if ok.sum() >= 20:
                        ics[(name, group, h)].append((n, d, spearman(x[ok], fwd[ok])))
        if n % 250 == 0:
            print(f"  {d} ({n + 1}/{len(in_period)} days)", flush=True)

    def summary(rows: list[tuple[int, date, float]], h: int) -> dict[str, float]:
        independent = [ic for n, _, ic in rows if n % h == 0]
        years = defaultdict(list)
        for _, d, ic in rows:
            years[d.year].append(ic)
        yearly = {y: mean(v) for y, v in years.items()}
        return {
            "mean_ic": mean(ic for _, _, ic in rows),
            "t": mean(independent) / (stdev(independent) / math.sqrt(len(independent))),
            "years_positive": sum(v > 0 for v in yearly.values()) / len(yearly),
            "days": len(rows),
            **{f"ic_{y}": v for y, v in sorted(yearly.items())},
        }

    results: dict[str, dict[str, float]] = {}
    print(f"\nRank IC, {days[in_period[0]]} .. {days[last]} (signals need {WINDOW} days of history)")
    print(f"{'signal':>15} {'expected':>8} | {'liquid h=5':>10} {'t':>5} | {'liquid h=21':>11} {'t':>5} {'yrs>0':>5} | {'screened h=21':>13} {'t':>5}")
    for name in EXPECTED_IC:
        r5 = summary(ics[(name, "liquid", 5)], 5)
        r21 = summary(ics[(name, "liquid", 21)], 21)
        s21 = summary(ics[(name, "screened", 21)], 21)
        results[name] = {"expected_ic": EXPECTED_IC[name], "liquid_h5": r5, "liquid_h21": r21, "screened_h21": s21}
        print(f"{name:>15} {EXPECTED_IC[name]:>8.3f} | {r5['mean_ic']:>10.4f} {r5['t']:>5.1f} | {r21['mean_ic']:>11.4f} {r21['t']:>5.1f} "
              f"{r21['years_positive']:>5.0%} | {s21['mean_ic']:>13.4f} {s21['t']:>5.1f}")

    years = sorted({k[3:] for r in results.values() for k in r["liquid_h21"] if k.startswith("ic_")})
    print("\nLiquid universe, h=21 IC by year")
    print(f"{'signal':>15} " + " ".join(f"{y:>6}" for y in years))
    for name, r in results.items():
        print(f"{name:>15} " + " ".join(f"{r['liquid_h21'].get('ic_' + y, float('nan')):>6.3f}" for y in years))

    settings = {"hypotheses": len(EXPECTED_IC), "horizons": list(HORIZONS), "universe": "SPX+NDX",
                "min_price": MIN_PRICE, "min_adv_usd": MIN_ADV, "max_spread_bps": MAX_SPREAD, "window": WINDOW}
    log = trials.record_trial("study", "price_signals_10", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
