"""`ultralisk_strat` on the S&P 500: SPY signals, SPXL orders (stock trial 104)

    python scripts/measure_spxl.py download [--workers 4]   # once, first; resumable
    python scripts/download_extended_hours.py --symbol SPXL --start 2016-01-01 --end 2026-12-24 --times 07:00
    python scripts/measure_spxl.py run

Declared 2026-12-30 before any backtest of it was run, at the user's request. One change against `ultralisk_strat`: the
index. Bands, checks, VWAP exit and size come from SPY instead of QQQ, and every order is in SPXL (Direxion Daily S&P 500
Bull 3X) instead of TQQQ; the 15:59 hold and its 07:00 pre-market sale are the same.
- 104 `ultralisk_strat_spxl`: symbol SPY, trade_symbol SPXL.

Baseline `ultralisk_strat`, plus SPY and SPXL bought and held over the same days (reference only). Same engine and
settings as trials 71-103 ($10k, half-spread costs, no broker fee, fractional longs, whole-share shorts),
2016-04-01..2026-12-24 (the latest cached day).

Hypothesis: the S&P 500 trends less within the day than the Nasdaq-100 (trials 10-13 and 27: the noise rule's Sharpe was
0.96-1.14 on SPY vs 1.33-1.46 on QQQ, and its overnight drift is smaller, trial 25), and SPXL trades less than TQQQ, so
its spreads are wider, most of all at 07:00. Expected 20-45% a year (baseline ~71%), Sharpe 0.8-1.2, worst drawdown
45-65%: a fail. Pass (as trials 43-103): compounded annual return above the baseline's, Sharpe no more than 0.2 below it.

`download` adds SPXL alone to the cached days (daily and 1-minute bars, spreads at 09:45/12:45/15:45), leaving every
other symbol's data as it is. SPXL isn't in the weekly top-up. Output also saved to
<data dir>/research/trial104_spxl.txt.
"""

import argparse
import io
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, time
from statistics import median

import numpy as np

from overnight import CASH, line, passes, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import MINUTE_BARS_DIR, SPREAD_KIND, AlpacaHistoryProvider
from ultralisk.data.extended import ExtendedHours
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline.noise import Session
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 24)
FUND = "SPXL"
OUT = "trial104_spxl.txt"
BASE = ULTRALISK_STRAT
TEST = replace(BASE, name=f"{BASE.name}_spxl", symbol="SPY", trade_symbol=FUND,
               description="ultralisk_strat with SPY's signals and every order in SPXL.")


def download(workers: int) -> None:
    provider = AlpacaHistoryProvider.from_env()
    bars = DataPaths().stock_market / MINUTE_BARS_DIR
    days = [d for d in provider.trading_days(START, END) if (bars / f"{d.isoformat()}.json.gz").exists()]
    provider._download_daily_merge([FUND], days)
    provider._parallel(days, lambda d: provider._add_minute_bars([FUND], d), f"{FUND} 1-minute bars", workers)
    todo = [d for d in days if FUND not in (provider._spreads.load(SPREAD_KIND, d) or {})]
    provider._parallel(todo, lambda d: provider.spreads([FUND], d, 1), f"{FUND} spreads", workers)


def backtest(test: bool) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    strategy = TEST if test else BASE
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), strategy, START, END, initial_cash=CASH, benchmark="SPY")
    return {"days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def held(provider: AlpacaHistoryProvider, days: list[date]) -> list[float]:
    """SPXL's daily returns between last 1-minute closes."""
    closes = []
    for d in [provider.previous_trading_day(days[0]), *days]:
        rows = provider.minute_rows(FUND, d)
        assert rows, d
        closes.append(Session.from_rows(rows).close)
    return [b / a - 1 for a, b in zip(closes, closes[1:])]


def costs(provider: AlpacaHistoryProvider, symbol: str, days: list[date]) -> str:
    extended = ExtendedHours()
    regular = [s for d in days if (s := (provider._spreads.load(SPREAD_KIND, d) or {}).get(symbol)) is not None]
    early = [h for d in days if (h := extended.half_spread_bps(symbol, d, time(7))) is not None]
    sold = sum(extended.sale(symbol, d, time(7)) is not None for d in days)
    return (f"{symbol}: median half-spread {median(regular) / 2:.2f} bps in the session, {median(early):.2f} bps at 07:00; "
            f"a pre-market sale price on {sold} of {len(days)} days")


def run() -> None:
    with ProcessPoolExecutor(max_workers=2) as pool:
        base, test = pool.map(backtest, [False, True])
    days = base["days"]
    assert test["days"] == days
    provider = AlpacaHistoryProvider.from_env()
    rets = {TEST.name: test["rets"], BASE.name: base["rets"], "SPY": base["spy"], FUND: held(provider, days)}
    out = {k: stats(days, np.array(v)) | {"ten_k": 10_000 * float(np.prod(1 + np.array(v)))} for k, v in rets.items()}
    out[TEST.name] |= {"turnover": test["turnover"], "fills": test["fills"]}
    out[BASE.name] |= {"turnover": base["turnover"], "fills": base["fills"]}
    w = 24
    print(f"{days[0]} .. {days[-1]}")
    print("Year           " + "".join(f"{k:>{w}}" for k in out))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{r['by_year'][y]:{w}.1%}" for r in out.values()))
    print("A year         " + "".join(f"{r['compounded_annual']:{w}.1%}" for r in out.values()))
    print("Sharpe         " + "".join(f"{r['sharpe']:{w}.2f}" for r in out.values()))
    print("Worst drawdown " + "".join(f"{r['max_drawdown']:{w}.1%}" for r in out.values()))
    print("$10k became    " + "".join(f"{r['ten_k']:{w},.2f}" for r in out.values()))
    for k, r in out.items():
        print(line(k, r) + (f"  turnover {r['turnover']:.2f}x  fills {r['fills']}" if "fills" in r else ""))
    print(f"daily return correlation {TEST.name} / {BASE.name}: {np.corrcoef(test['rets'], base['rets'])[0, 1]:.2f}")
    for symbol in (FUND, "TQQQ"):
        print(costs(provider, symbol, days))
    ok = passes(out[TEST.name], out[BASE.name])
    print(f"trial 104 {TEST.name} vs {BASE.name}: {'PASS' if ok else 'FAIL'}")
    settings = {"strategy": BASE.name, "variant": "spxl", "symbol": "SPY", "trade_symbol": FUND, "initial_cash": CASH,
                "fee": "none", "passed": ok,
                "baseline": {k: out[BASE.name][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
    print(trials.describe(trials.record_trial("study", TEST.name, START, END, settings, out[TEST.name])))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["download", "run"])
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.command == "download":
        download(args.workers)
        return
    out = io.StringIO()
    with redirect_stdout(out):
        run()
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / OUT).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
