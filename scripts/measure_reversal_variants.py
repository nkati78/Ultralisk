"""Variants of Rebound's 5-day reversal signal: residual, intraday vs overnight, volume-conditioned.

    python scripts/measure_reversal_variants.py [in_sample|validation|holdout]

Declared 2026-12-05, after the Rebound diagnostics (trials 16-19: even gross and trading once a
day, Rebound trails SPY, so the signal itself is too weak) and before any of these was measured.
Signals at day t's close, scored so that higher = buy:

1. reversal_5d (baseline): -(5-day return). Measured IC 0.019 at h=5 on 2021-12..2024-12.
   Expected here (2016-2024): 0.015-0.020.
2. resid_reversal_5d: -(5-day return - beta x SPY's 5-day return), beta from the previous 60 daily
   returns. Blitz, Huij, Lansdorp & Verbeek (2013): reversal on residual returns is stronger and
   steadier, because raw reversal partly bets on the market (high-beta names fall most in a selloff).
   Expected IC 0.025.
3. resid_reversal_5d_scaled: the same, divided by the 60-day residual volatility (their version:
   a move is large relative to the stock's own noise). Expected IC 0.025.
4. intraday_reversal_5d: -(sum of the last 5 open-to-close log returns). The reversal is expected to
   live in the trading-session moves, driven by liquidity demand (Lou, Polk & Skouras 2019; Berkman
   et al. 2012). Expected IC 0.025.
5. overnight_reversal_5d: -(sum of the last 5 close-to-open log returns). Overnight returns tend to
   continue rather than reverse (same papers). Expected IC -0.010 to 0.
6. reversal_5d split by abnormal volume (5-day average volume / the previous 60 days'), at each
   day's median: moves on low volume (no news, liquidity) reverse, moves on high volume (news)
   reverse less or continue (Conrad, Hameed & Niden 1994). Expected IC 0.025 in the low half,
   0.005-0.010 in the high half.

Opens: the first 5-minute bar's open, scaled onto the adjusted daily closes. IC = Spearman rank
correlation with the return from t's close to the close h days later (h = 1, 5), forward returns
inside the period; t-stats over non-overlapping days. Universes: "screened" = Rebound's (SPX/NDX
members that day, price >= $5, 20-day ADV >= $50M, 20-day spread <= 5 bps), "liquid" = without the
spread screen. Also, for a long-only book: the 5-day forward return of the 10 and 50 top-scored
names minus the universe average (bps).

Decision rule, fixed now: a variant is carried into a Rebound backtest only if, in the screened
universe at h=5, its IC beats the baseline's by at least 0.005 and has t > 2. If 6's low half
passes the same bar, a volume filter is tried. Logged as one "study".
"""

import argparse
import math
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from study_data import MAX_SPREAD, MIN_ADV, MIN_PRICE, load_daily  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider  # noqa: E402

HORIZONS = (1, 5)
LOOKBACK, BETA_DAYS, VOL_BASE = 5, 60, 60
TOPS = (10, 50)
EXPECTED_IC = {
    "reversal_5d": 0.0175, "resid_reversal_5d": 0.025, "resid_reversal_5d_scaled": 0.025,
    "intraday_reversal_5d": 0.025, "overnight_reversal_5d": -0.005,
    "reversal_5d_low_volume": 0.025, "reversal_5d_high_volume": 0.0075,
}
MARGIN, MIN_T = 0.005, 2.0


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
    data = load_daily(provider, end)
    C, V, O, days = data.C, data.V, data.O, data.days
    with np.errstate(divide="ignore", invalid="ignore"):
        R = np.vstack([np.full(C.shape[1], np.nan), C[1:] / C[:-1] - 1])
        overnight = np.vstack([np.full(C.shape[1], np.nan), np.log(O[1:] / C[:-1])])
        intraday = np.log(C / O)
    m = R[:, data.col[BENCHMARK]]
    dollar = C * V

    first = BETA_DAYS + VOL_BASE + LOOKBACK
    in_period = [t for t, d in enumerate(days) if start <= d <= end and t >= first]
    last = max(in_period)
    ics: dict[tuple[str, str, int], list[tuple[int, int, float]]] = defaultdict(list)
    tops: dict[tuple[str, int], list[tuple[int, float]]] = defaultdict(list)
    for n, t in enumerate(in_period):
        d = days[t]
        members = {s for ix in ("SPX", "NDX") for s in provider.index_constituents(ix, d)}
        liquid = np.zeros(C.shape[1], dtype=bool)
        liquid[[j for s in members if (j := data.on(s, t)) is not None]] = True
        with np.errstate(invalid="ignore"):
            liquid &= (C[t] >= MIN_PRICE) & (np.nanmean(dollar[t - 19:t + 1], axis=0) >= MIN_ADV)
            screened = liquid & (np.nanmean(data.S[t - 19:t + 1], axis=0) <= MAX_SPREAD)

        with np.errstate(divide="ignore", invalid="ignore"):
            r5 = C[t] / C[t - LOOKBACK] - 1
            mr5 = C[t, data.col[BENCHMARK]] / C[t - LOOKBACK, data.col[BENCHMARK]] - 1
            win, mw = R[t - BETA_DAYS + 1:t + 1], m[t - BETA_DAYS + 1:t + 1]
            mc = mw - mw.mean()
            beta = (mc @ np.nan_to_num(win - np.nanmean(win, axis=0))) / (mc @ mc)
            beta = np.where(np.isnan(win).any(axis=0), np.nan, beta)
            resid = r5 - beta * mr5
            resid_vol = np.std(win - np.outer(mw, beta), axis=0)
            shock = np.nanmean(V[t - LOOKBACK + 1:t + 1], axis=0) / np.nanmean(V[t - LOOKBACK - VOL_BASE + 1:t - LOOKBACK + 1], axis=0)
        sig = {
            "reversal_5d": -r5,
            "resid_reversal_5d": -resid,
            "resid_reversal_5d_scaled": -resid / resid_vol,
            "intraday_reversal_5d": -intraday[t - LOOKBACK + 1:t + 1].sum(axis=0),  # NaN if any day lacks an open
            "overnight_reversal_5d": -overnight[t - LOOKBACK + 1:t + 1].sum(axis=0),
        }
        for h in HORIZONS:
            if t + h > last:
                continue
            fwd = C[t + h] / C[t] - 1
            for group, mask in (("liquid", liquid), ("screened", screened)):
                base_ok = mask & ~np.isnan(fwd)
                for name, x in sig.items():
                    ok = base_ok & np.isfinite(x)
                    if ok.sum() >= 20:
                        ics[(name, group, h)].append((n, t, spearman(x[ok], fwd[ok])))
                    if group == "screened" and h == 5 and ok.sum() >= 100:
                        order = np.argsort(-x[ok])
                        for k in TOPS:
                            tops[(name, k)].append((n, float((fwd[ok][order[:k]].mean() - fwd[ok].mean()) * 1e4)))
                ok = base_ok & np.isfinite(sig["reversal_5d"]) & np.isfinite(shock)
                if ok.sum() >= 40:
                    cut = np.median(shock[ok])
                    for half, sel in (("reversal_5d_low_volume", shock <= cut), ("reversal_5d_high_volume", shock > cut)):
                        k = ok & sel
                        ics[(half, group, h)].append((n, t, spearman(sig["reversal_5d"][k], fwd[k])))
        if n % 250 == 0:
            print(f"  {d} ({n + 1}/{len(in_period)} days)", flush=True)

    def summary(rows: list[tuple[int, int, float]], h: int) -> dict[str, float]:
        independent = [ic for n, _, ic in rows if n % h == 0]
        years: dict[int, list[float]] = defaultdict(list)
        for _, t, ic in rows:
            years[days[t].year].append(ic)
        yearly = {y: mean(v) for y, v in years.items()}
        return {"mean_ic": mean(ic for *_, ic in rows), "t": mean(independent) / (stdev(independent) / math.sqrt(len(independent))),
                "years_positive": sum(v > 0 for v in yearly.values()), "years": len(yearly), "days": len(rows),
                **{f"ic_{y}": v for y, v in sorted(yearly.items())}}

    def top_summary(rows: list[tuple[int, float]]) -> dict[str, float]:
        independent = [x for n, x in rows if n % 5 == 0]
        return {"excess_bps_5d": mean(x for _, x in rows), "t": mean(independent) / (stdev(independent) / math.sqrt(len(independent)))}

    results: dict[str, dict] = {}
    print(f"\nRank IC, {days[in_period[0]]} .. {days[last]}; top-N = 5-day return of the N best-scored screened names minus the screened average")
    print(f"{'signal':>26} {'expect':>6} | {'scr h=1':>7} {'t':>5} | {'scr h=5':>7} {'t':>5} {'yrs>0':>5} | {'liq h=5':>7} {'t':>5} | "
          f"{'top10 bps':>9} {'t':>5} {'top50 bps':>9} {'t':>5}")
    for name, expected in EXPECTED_IC.items():
        r = {"expected_ic": expected}
        for group in ("screened", "liquid"):
            for h in HORIZONS:
                r[f"{group}_h{h}"] = summary(ics[(name, group, h)], h)
        for k in TOPS:
            if tops[(name, k)]:
                r[f"top{k}"] = top_summary(tops[(name, k)])
        results[name] = r
        s1, s5, l5 = r["screened_h1"], r["screened_h5"], r["liquid_h5"]
        top = "".join(f" {r[f'top{k}']['excess_bps_5d']:>9.1f} {r[f'top{k}']['t']:>5.1f}" for k in TOPS if f"top{k}" in r)
        print(f"{name:>26} {expected:>6.3f} | {s1['mean_ic']:>7.4f} {s1['t']:>5.1f} | {s5['mean_ic']:>7.4f} {s5['t']:>5.1f} "
              f"{s5['years_positive']:>2}/{s5['years']:<2} | {l5['mean_ic']:>7.4f} {l5['t']:>5.1f} |{top}")

    years = sorted({k[3:] for r in results.values() for k in r["screened_h5"] if k.startswith("ic_")})
    print("\nScreened universe, h=5 IC by year")
    print(f"{'signal':>26} " + " ".join(f"{y:>6}" for y in years))
    for name, r in results.items():
        print(f"{name:>26} " + " ".join(f"{r['screened_h5'].get('ic_' + y, float('nan')):>6.3f}" for y in years))

    base = results["reversal_5d"]["screened_h5"]["mean_ic"]
    carried = [n for n, r in results.items() if n not in ("reversal_5d", "reversal_5d_high_volume")
               and r["screened_h5"]["mean_ic"] >= base + MARGIN and r["screened_h5"]["t"] > MIN_T]
    print(f"\nCarried into a Rebound backtest (screened h=5 IC >= baseline {base:.4f} + {MARGIN} with t > {MIN_T}): {carried or 'none'}")
    settings = {"hypotheses": 6, "horizons": list(HORIZONS), "lookback_days": LOOKBACK, "beta_days": BETA_DAYS, "volume_base_days": VOL_BASE,
                "universe": "SPX+NDX", "min_price": MIN_PRICE, "min_adv_usd": MIN_ADV, "max_spread_bps": MAX_SPREAD, "tops": list(TOPS),
                "rule": f"screened h=5 IC >= baseline + {MARGIN} and t > {MIN_T}", "carried": carried}
    log = trials.record_trial("study", "reversal_variants", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
