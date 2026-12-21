"""`ultralisk_strat` with TradeStation's clearing fee charged (stock trial 83)

    python scripts/measure_clearing_fee.py

Declared 2026-12-21 before running, at the user's request. The first real-money fill (2026-12-21, 184 TQQQ at
54.2799) cost $0.552 beyond its price: TradeStation's clearing fee of $0.003 a share (identified by the user; assumed
on buys and sells alike, since the user expects it on the sell side too). Commissions are $0, and the backtests have
charged only half-spreads. This re-runs `ultralisk_strat` unchanged with the fee added to every fill, the 07:00
pre-market sale included (`run_noise_backtest(fee_bps=)`), next to the plain run, 2016-04-01..2026-12-18, $10k.

The fee is charged in bps of each trade's value at today's price, 0.003 / 54.2799 = 0.553 bps, not per backtest share:
the cache's TQQQ prices are split-adjusted (several splits since 2016), so a per-share charge on them would overstate
the early years many times over. So this measures what the fee costs at the TQQQ price live trading now pays; it
grows if TQQQ's price falls (more shares per dollar) and shrinks if it rises.

Expected: about 4-5 points a year below the plain run (~3.3x equity traded a day x 252 x 0.553 bps ~4.6% of equity a
year, compounding on a ~71% a year book), Sharpe ~0.05 lower. A cost measurement, not a variant: no pass rule.
Output also saved to <data dir>/research/trial83_clearing_fee.txt.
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

START, END = date(2016, 4, 1), date(2026, 12, 18)
OUT = "trial83_clearing_fee.txt"
BASE = ULTRALISK_STRAT.name
FEE_PER_SHARE, PRICE = 0.003, 54.2799
FEE_BPS = FEE_PER_SHARE / PRICE * 10_000
NAME = f"{BASE}_clearing_fee"


def backtest(fee_bps: float) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), ULTRALISK_STRAT, START, END, initial_cash=CASH,
                                benchmark="SPY", fee_bps=fee_bps)
    return {"name": NAME if fee_bps else BASE, "days": [d.day for d in result.daily],
            "rets": [d.daily_return for d in result.daily], "spy": [d.benchmark_return or 0.0 for d in result.daily],
            "turnover": result.summary["avg_daily_turnover"], "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=2) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [FEE_BPS, 0.0])}
    days = runs[BASE]["days"]
    assert runs[NAME]["days"] == days
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [NAME, BASE, "SPY"]
    w = 30
    print(f"{days[0]} .. {days[-1]}; fee {FEE_BPS:.4f} bps a trade (${FEE_PER_SHARE} a share at {PRICE})")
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
    gap = out[BASE]["compounded_annual"] - out[NAME]["compounded_annual"]
    print(f"trial 83 {NAME}: fee costs {gap:.1%} a year compounded")
    settings = {"strategy": BASE, "variant": "clearing_fee", "initial_cash": CASH,
                "hook": {"fee_bps": FEE_BPS, "fee_per_share": FEE_PER_SHARE, "at_price": PRICE},
                "baseline": {k: out[BASE][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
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
