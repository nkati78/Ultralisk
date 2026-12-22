"""`ultralisk_strat` with TradeStation's tiered clearing fee (stock trial 89)

    python scripts/measure_tiered_fee.py

Declared 2026-12-22 before running, at the user's request. Trial 83 charged TradeStation's clearing fee at its
first tier, $0.003 a share, on every fill. The fee is tiered by monthly share volume (TradeStation's pricing page,
2026-12-22): $0.003 a share up to 100,000 shares a month, $0.002 to 1,000,000, $0.001 to 10,000,000, $0 above; passing a
threshold upgrades the rate for the rest of that month and all of the next (`backtest/fees.py` `TieredShareFee`;
from now on the default fee of `python -m ultralisk.backtest run` for noise strategies). Revised before any result
was seen: the first version priced a month on last month's total only. As the account grows it trades more shares
and pays less a share. This runs `ultralisk_strat` unchanged three ways, 2016-04-01..2026-12-22, $10k, half-spread
costs: no fee, the flat first-tier fee (trial 83's 0.5527 bps a trade) and the tiered fee.

Shares are counted as each fill's value / 54.2799 (TQQQ on the first real fill), as trial 83 priced the fee: the
cache's split-adjusted prices would overstate early share counts. So the tiers are reached at fixed dollar volumes:
100,000 shares ~ $5.4M traded a month, ~ $79k of equity at ~3.3x a day; 1M shares ~ $790k of equity; 10M ~ $7.9M.

Expected: tier 1 until about 2019-2020 (the book passes ~$79k), tier 2 after, tier 3 from about 2024-2025; the
tiered run 1-3 points a year above the flat fee and 4-7 below no fee over the span. A cost measurement, no pass
rule. Output also saved to <data dir>/research/trial89_tiered_fee.txt.
"""

import io
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import date

import numpy as np

from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.fees import TQQQ_REFERENCE_PRICE, TieredShareFee
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial89_tiered_fee.txt"
BASE = ULTRALISK_STRAT.name
FLAT = f"{BASE}_clearing_fee"
NAME = f"{BASE}_tiered_fee"
FLAT_BPS = 0.003 / TQQQ_REFERENCE_PRICE * 10_000


def backtest(name: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, NAV, turnover and fills."""
    kwargs = {FLAT: {"fee_bps": FLAT_BPS}, NAME: {"fee": TieredShareFee()}}.get(name, {})
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), ULTRALISK_STRAT, START, END, initial_cash=CASH,
                                benchmark="SPY", **kwargs)
    return {"name": name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "nav": [d.nav for d in result.daily],
            "daily_turnover": [d.turnover for d in result.daily],
            "turnover": result.summary["avg_daily_turnover"], "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=3) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [NAME, FLAT, BASE])}
    days = runs[BASE]["days"]
    assert runs[NAME]["days"] == days == runs[FLAT]["days"]
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [NAME, FLAT, BASE, "SPY"]
    w = 30
    print(f"{days[0]} .. {days[-1]}; flat fee {FLAT_BPS:.4f} bps a trade; shares counted at {TQQQ_REFERENCE_PRICE}")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        extra = f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""
        print(line(k, out[k]) + extra)

    # Shares traded a month in the tiered run (traded value / reference price) and the rate it started the month at
    # (last month's tier); upgrades within the month aren't shown here.
    tiered = runs[NAME]
    navs = [CASH] + tiered["nav"][:-1]
    monthly: dict[tuple[int, int], float] = defaultdict(float)
    for d, nav, t in zip(days, navs, tiered["daily_turnover"]):
        monthly[(d.year, d.month)] += t * nav / TQQQ_REFERENCE_PRICE
    fee = TieredShareFee()
    months = sorted(monthly)
    rates = {m: (fee.tiers[0][1] if i == 0 else fee.rate(monthly[months[i - 1]])) for i, m in enumerate(months)}
    print("\nRate at the start of each month by year ($ a share, months at each rate) and shares traded a month (median)")
    for y in sorted({m[0] for m in months}):
        ms = [m for m in months if m[0] == y]
        counts = {r: sum(rates[m] == r for m in ms) for _, r in fee.tiers}
        shown_rates = "  ".join(f"${r:.3f}: {n:2d}" for r, n in counts.items())
        print(f"{y}  {shown_rates}   median {float(np.median([monthly[m] for m in ms])):>12,.0f} shares")
    first = {r: next((m for m in months if rates[m] == r), None) for _, r in fee.tiers}
    print("First month at each rate: " + ", ".join(f"${r:.3f} {m[0]}-{m[1]:02d}" if m else f"${r:.3f} never"
                                                     for r, m in first.items()))
    gap_flat = out[NAME]["compounded_annual"] - out[FLAT]["compounded_annual"]
    gap_plain = out[BASE]["compounded_annual"] - out[NAME]["compounded_annual"]
    print(f"trial 89 {NAME}: {gap_flat:+.1%} a year vs the flat fee, {gap_plain:.1%} a year below no fee")
    settings = {"strategy": BASE, "variant": "tiered_fee", "initial_cash": CASH,
                "hook": {"fee": "TieredShareFee", "tiers": list(fee.tiers), "reference_price": TQQQ_REFERENCE_PRICE},
                "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")},
                "flat_fee": {k: out[FLAT][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")},
                "first_month_at_rate": {str(r): (f"{m[0]}-{m[1]:02d}" if m else None) for r, m in first.items()}}
    log = trials.record_trial("study", NAME, START, END, settings, out[NAME])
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
