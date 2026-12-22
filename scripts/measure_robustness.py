"""`ultralisk_strat`: what a normal bad stretch looks like, and the edge under worse fills (stock trials 84-88)

    python scripts/measure_robustness.py

Declared 2026-12-22 before running, at the user's request, after the first two real-money days lost 4.75%
($10,000 -> $9,524.9872: a -4.0% night, then a short that reversed). Both parts use `ultralisk_strat` through
`run_noise_backtest`, 2016-04-01..2026-12-22, $10k, half-spread costs plus TradeStation's clearing fee at 0.5527 bps a
trade (trial 83's figure; every result below is "as traded live" unless it says plain).

Part 1 (trials 84-87), cost stress. Extra slippage of 1, 2, 3 and 5 bps on every fill, the 07:00 sale included, on top
of the half-spread and the fee (`fee_bps` = 0.5527 + extra): 84 `ultralisk_strat_slip_1bp`, 85 `_slip_2bp`,
86 `_slip_3bp`, 87 `_slip_5bp`. The fee-only run and the plain run (no fee) are shown alongside, not new trials. Live
slippage so far (fill vs decision price, 5 fills 12/21-12/22: -6.46, 0, +1.22, +7.81, -1.94 bps) averages +0.13
bps, but five fills say little; the backtest already pays half the spread (~1 bp on TQQQ) and the move from the
decision minute's close to the next minute's open. Expected: each extra bp costs 7-9 points a year compounded
(3.3x equity traded a day x 252 = ~8.3% of equity a year per bp), so +5 bps ends at 20-30% a year; SPY's ~14% is
reached near +6 to +7 bps. A cost measurement: no pass rule; the answer is how many bps of extra cost the edge over
SPY survives.

Part 2 (trial 88 `ultralisk_strat_bootstrap`, a diagnostic), on the fee-only run's daily returns:
  a. history: calendar months (share negative, worst, 5th percentile), every drawdown deeper than 20% (depth, start,
     trough, days to recover), the longest time below a previous high, and how often a 2-day return was as bad as
     the live -4.75%;
  b. a stationary block bootstrap (mean block 10 trading days, keeping volatility clustering), 10,000 one-year paths
     of 252 days, seed 0: percentiles of the year's return and its worst drawdown, chances of a losing year and of
     drawdowns past 30% and 50%.
Expected: 25-35% of months negative; a 2-day loss of 4.75% or worse in 6-10% of 2-day windows (daily vol ~2.7%);
bootstrap median year 55-70%, 5th percentile -20% to 0%, a losing year 5-10% of the time, median worst drawdown
25-35%, 95th percentile 45-60%. No pass rule: it says whether the live start is unusual.
Output also saved to <data dir>/research/trial84_88_robustness.txt.
"""

import io
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import date

import numpy as np

from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial84_88_robustness.txt"
BASE = ULTRALISK_STRAT.name
FEE_BPS = 0.003 / 54.2799 * 10_000  # trial 83
EXTRA = [1.0, 2.0, 3.0, 5.0]
LIVE_TWO_DAYS = 9524.9872 / 10_000 - 1
PATHS, YEAR, BLOCK, SEED = 10_000, 252, 10, 0


def name(extra: float | None) -> str:
    return f"{BASE}_plain" if extra is None else f"{BASE}_fee" if extra == 0 else f"{BASE}_slip_{extra:.0f}bp"


def backtest(extra: float | None) -> dict:
    """One run, in its own process; extra None = no fee at all (the plain run)."""
    fee = 0.0 if extra is None else FEE_BPS + extra
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), ULTRALISK_STRAT, START, END, initial_cash=CASH,
                                benchmark="SPY", fee_bps=fee)
    return {"name": name(extra), "extra": extra, "fee_bps": fee, "days": [d.day for d in result.daily],
            "rets": [d.daily_return for d in result.daily], "spy": [d.benchmark_return or 0.0 for d in result.daily],
            "turnover": result.summary["avg_daily_turnover"]}


def drawdowns(days: list[date], rets: np.ndarray, deeper: float) -> tuple[list[tuple], int]:
    """Drawdowns deeper than `deeper` (depth, start, trough, trading days from trough back to the old high or None),
    and the longest stretch in trading days below a previous high."""
    nav = np.cumprod(1 + rets)
    peak, peak_k, trough_k, out, longest = nav[0], 0, 0, [], 0
    for k in range(1, len(nav)):
        if nav[k] >= peak:
            if (nav[trough_k] / peak - 1) < -deeper:
                out.append((nav[trough_k] / peak - 1, days[peak_k], days[trough_k], k - trough_k))
            longest = max(longest, k - peak_k)
            peak, peak_k, trough_k = nav[k], k, k
        elif nav[k] < nav[trough_k] or trough_k == peak_k:
            trough_k = k
    if (nav[trough_k] / peak - 1) < -deeper:
        out.append((nav[trough_k] / peak - 1, days[peak_k], days[trough_k], None))
    return out, max(longest, len(nav) - 1 - peak_k)


def bootstrap(rets: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Stationary bootstrap: each day starts a new block with chance 1/BLOCK, else continues the previous day's."""
    rng = np.random.default_rng(SEED)
    n = len(rets)
    idx = np.empty((PATHS, YEAR), dtype=np.int64)
    idx[:, 0] = rng.integers(0, n, PATHS)
    restart = rng.random((PATHS, YEAR)) < 1 / BLOCK
    fresh = rng.integers(0, n, (PATHS, YEAR))
    for t in range(1, YEAR):
        idx[:, t] = np.where(restart[:, t], fresh[:, t], (idx[:, t - 1] + 1) % n)
    nav = np.cumprod(1 + rets[idx], axis=1)
    year = nav[:, -1] - 1
    worst = (nav / np.maximum.accumulate(np.maximum(nav, 1.0), axis=1) - 1).min(axis=1)
    return year, worst


def run() -> None:
    with ProcessPoolExecutor(max_workers=6) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [None, 0.0, *EXTRA])}
    fee = name(0.0)
    days = runs[fee]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[fee]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}

    print(f"{days[0]} .. {days[-1]}; clearing fee {FEE_BPS:.4f} bps a trade on every run but plain")
    print("\nPart 1: extra slippage per fill (bps)")
    shown = [name(None), fee] + [name(x) for x in EXTRA] + ["SPY"]
    w = 24
    print("Year           " + "".join(f"{k.replace(BASE + '_', ''):>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        print(line(k.replace(BASE + "_", ""), out[k]) + (f"  turnover {runs[k]['turnover']:.2f}x" if k in runs else ""))
    xs = [0.0] + EXTRA
    ann = [out[name(x)]["compounded_annual"] for x in xs]
    slope = np.polyfit(xs, ann, 1)[0]
    spy = out["SPY"]["compounded_annual"]
    cross = next((a + (b - a) * (spy - ra) / (rb - ra) for a, b, ra, rb in zip(xs, xs[1:], ann, ann[1:]) if rb < spy <= ra), None)
    print(f"each extra bp: {slope:.1%} a year (fitted); SPY's {spy:.1%} reached at "
          + (f"+{cross:.1f} bps" if cross is not None else "more than +5 bps (extrapolated "
             f"+{(spy - ann[0]) / slope:.1f} bps)"))
    for x in EXTRA:
        k = name(x)
        settings = {"strategy": BASE, "variant": f"slip_{x:.0f}bp", "initial_cash": CASH,
                    "hook": {"fee_bps": runs[k]["fee_bps"], "clearing_fee_bps": FEE_BPS, "extra_bps": x},
                    "baseline": {kk: out[fee][kk] for kk in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        trials.record_trial("study", k, START, END, settings, out[k] | {"turnover": runs[k]["turnover"]})

    r = rets[fee]
    print(f"\nPart 2a: history of the fee-only run ({len(r)} days)")
    month_keys = sorted({(d.year, d.month) for d in days})
    months = np.array([np.prod([1 + x for d, x in zip(days, r) if (d.year, d.month) == m]) - 1 for m in month_keys])
    print(f"months: {len(months)}, negative {np.mean(months < 0):.1%}, worst {months.min():.1%} "
          f"({month_keys[int(months.argmin())]}), 5th pct {np.percentile(months, 5):.1%}, median {np.median(months):.1%}")
    two = (1 + r[1:]) * (1 + r[:-1]) - 1
    worse = float(np.mean(two <= LIVE_TWO_DAYS))
    print(f"2-day returns <= live {LIVE_TWO_DAYS:.2%}: {worse:.1%} of {len(two)} windows (about every "
          f"{1 / worse:.0f} trading days)" if worse else "2-day returns: none as bad as live")
    print(f"days <= -4.0%: {np.mean(r <= -0.04):.1%}; daily vol {r.std(ddof=1):.2%}")
    dds, longest = drawdowns(days, r, 0.20)
    print(f"drawdowns deeper than 20%: {len(dds)}; longest time below a previous high {longest} trading days")
    for depth, peak, trough, rec in dds:
        print(f"  {depth:6.1%}  high {peak}  low {trough}  recovered after "
              + (f"{rec} trading days" if rec is not None else "not yet"))

    year, worst = bootstrap(r)
    pct = [5, 25, 50, 75, 95]
    print(f"\nPart 2b: stationary bootstrap, {PATHS:,} one-year paths, mean block {BLOCK} days, seed {SEED}")
    print("percentile          " + "".join(f"{p:>9}" for p in pct))
    print("year's return       " + "".join(f"{np.percentile(year, p):9.1%}" for p in pct))
    print("worst drawdown      " + "".join(f"{np.percentile(worst, 100 - p):9.1%}" for p in pct)
          + "   (5th = mildest 5%, 95th = deepest 5%)")
    p_loss, p30, p50 = float(np.mean(year < 0)), float(np.mean(worst < -0.30)), float(np.mean(worst < -0.50))
    print(f"losing year {p_loss:.1%}; drawdown past 30% {p30:.1%}; past 50% {p50:.1%}")

    results = {"months_negative": float(np.mean(months < 0)), "worst_month": float(months.min()),
               "two_day_as_bad_as_live": worse, "drawdowns_over_20": len(dds), "longest_underwater_days": longest,
               "bootstrap_year_pct": {p: float(np.percentile(year, p)) for p in pct},
               "bootstrap_worst_dd_median": float(np.median(worst)),
               "bootstrap_worst_dd_95": float(np.percentile(worst, 5)),
               "p_losing_year": p_loss, "p_dd_30": p30, "p_dd_50": p50}
    settings = {"strategy": BASE, "variant": "bootstrap", "on": fee, "fee_bps": FEE_BPS, "paths": PATHS,
                "year_days": YEAR, "mean_block": BLOCK, "seed": SEED, "live_two_days": LIVE_TWO_DAYS}
    log = trials.record_trial("study", f"{BASE}_bootstrap", START, END, settings, results)
    print(trials.describe(log))


def main() -> None:
    out = io.StringIO()
    with redirect_stdout(out):
        run()
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / OUT).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
