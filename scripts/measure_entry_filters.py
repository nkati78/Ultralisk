"""`ultralisk_strat` with three entry filters the user proposed (stock trials 96-98)

    python scripts/measure_entry_filters.py

Declared 2026-12-22 before running, at the user's request. Three one-change variants of `ultralisk_strat`'s day
trading through `run_noise_backtest`, against `ultralisk_strat` in the same script, 2016-04-01..2026-12-22, $10k,
half-spread costs, no broker fee. The overnight hold is unchanged in all three; exits are never blocked (a refused
entry leaves the book flat, and a refused reversal only closes the position).

Trial 96 `ultralisk_strat_rel_volume` (hook `entry_ok`): enter only if QQQ's volume from the open through the
decision minute is at least the average of the same cumulative volume over the previous 14 sessions (relative
volume >= 1 for that time of day). Hypothesis: breakouts on heavy volume carry institutional flow and follow
through; quiet ones reverse. Expected: blocks 30-50% of entries; -10 to +4 points a year.

Trial 97 `ultralisk_strat_agreement` (hook `entry_ok`): enter long only if semiconductors (SMH) and mega-caps
(MGK, Vanguard Mega Cap Growth) are both up from their own 09:30 open at the decision minute, short only if both
are down. ETFs rather than today's largest stocks, so membership is point-in-time. Minute bars from the
extended-hours cache (`download_extended_hours.py --symbol SMH|MGK`, downloaded 2026-12-22); MGK trades thinly, so
its last trade at or before the minute is used; no price yet = no veto. Hypothesis: a QQQ breakout the
leaders confirm is broad, not one name moving the index. Expected: blocks 10-25% of entries (they mostly move
together); -6 to +4 points a year.

Trial 98 `ultralisk_strat_no_fomc_cpi` (hook `day_mode`): no day trades on FOMC statement days
(`src/ultralisk/data/fomc_dates.csv`, from federalreserve.gov) and CPI release days (`release_dates.csv`, from FRED,
extended to 2026-12-22); about 20 days a year. Hypothesis: event days whipsaw around the 08:30 and 14:00
announcements. Expected: event days are high-volatility trend days that the strategy tends to win, so skipping
them costs 2-8 points a year.

Pass (each) as trials 43-89: compounded annual return above `ultralisk_strat`'s in the same run, Sharpe no more than
0.2 below it. Output also saved to <data dir>/research/trial96_98_entry_filters.txt.
"""

import io
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np

from overnight import CASH, Minutes, line, passes, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial96_98_entry_filters.txt"
BASE = ULTRALISK_STRAT.name
DATA = Path(__file__).resolve().parents[1] / "src" / "ultralisk" / "data"
NAMES = {96: f"{BASE}_rel_volume", 97: f"{BASE}_agreement", 98: f"{BASE}_no_fomc_cpi"}
LOOKBACK = 14
OPEN = time(9, 30)


def event_days() -> set[date]:
    fomc = {date.fromisoformat(l.split(",")[0]) for l in (DATA / "fomc_dates.csv").read_text().splitlines() if l and l[0] != "#"}
    cpi = {date.fromisoformat(l.split(",")[0]) for l in (DATA / "release_dates.csv").read_text().splitlines()
           if l and l[0] != "#" and "cpi" in l.split(",")[1]}
    return fomc | cpi


def rel_volume_filter(provider: AlpacaHistoryProvider, counts: dict) -> callable:
    days = provider.trading_days(START - timedelta(days=40), END)
    cum: dict[date, np.ndarray] = {}
    for d in days:
        rows = provider.minute_rows("QQQ", d)
        if rows:
            cum[d] = np.cumsum([r[4] if r else 0.0 for r in rows])
    order = sorted(cum)

    def ok(day: date, k: int, side: int) -> bool:
        i = order.index(day)
        past = [cum[d][k] for d in order[max(0, i - LOOKBACK):i] if len(cum[d]) > k]
        allowed = not past or cum[day][k] >= np.mean(past)
        counts["asked"] += 1
        counts["refused"] += not allowed
        return allowed

    return ok


def agreement_filter(counts: dict) -> callable:
    series = {s: Minutes(s, START, END).by_day for s in ("SMH", "MGK")}

    def move(symbol: str, day: date, k: int) -> float | None:
        bars = [(t, o, c) for t, o, c in series[symbol].get(day, []) if t >= OPEN]
        if not bars:
            return None
        at = (datetime.combine(day, OPEN) + timedelta(minutes=k)).time()  # the decision minute's start
        i = bisect_right([t for t, _, _ in bars], at)
        return bars[i - 1][2] / bars[0][1] - 1 if i else None

    def ok(day: date, k: int, side: int) -> bool:
        moves = [move(s, day, k) for s in series]
        allowed = all(m is None or side * m > 0 for m in moves)
        counts["asked"] += 1
        counts["refused"] += not allowed
        counts["no_data"] += any(m is None for m in moves)
        return allowed

    return ok


def backtest(name: str) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover, fills and filter counts."""
    provider = AlpacaHistoryProvider.from_env()
    counts = {"asked": 0, "refused": 0, "no_data": 0}
    kwargs: dict = {}
    if name == NAMES[96]:
        kwargs["entry_ok"] = rel_volume_filter(provider, counts)
    elif name == NAMES[97]:
        kwargs["entry_ok"] = agreement_filter(counts)
    elif name == NAMES[98]:
        events = event_days()
        kwargs["day_mode"] = lambda d: "flat" if d in events else "long_short"
        counts["event_days"] = len([d for d in events if START <= d <= END])
    result = run_noise_backtest(provider, ULTRALISK_STRAT, START, END, initial_cash=CASH, benchmark="SPY", study=StudyHooks(**kwargs))
    return {"name": name, "days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "counts": counts,
            "turnover": result.summary["avg_daily_turnover"], "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    with ProcessPoolExecutor(max_workers=4) as pool:
        runs = {r["name"]: r for r in pool.map(backtest, [*NAMES.values(), BASE])}
    days = runs[BASE]["days"]
    assert all(r["days"] == days for r in runs.values())
    rets = {k: np.array(r["rets"]) for k, r in runs.items()}
    rets["SPY"] = np.array(runs[BASE]["spy"])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r["turnover"], "fills": r["fills"]}
    shown = [*NAMES.values(), BASE, "SPY"]
    w = 30
    print(f"{days[0]} .. {days[-1]}; half-spread costs, no broker fee")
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
    base = out[BASE]
    for n, name in NAMES.items():
        c = runs[name]["counts"]
        verdict = "PASS" if passes(out[name], base) else "FAIL"
        gap = out[name]["compounded_annual"] - base["compounded_annual"]
        print(f"trial {n} {name}: {gap:+.1%} a year vs {BASE}, Sharpe {out[name]['sharpe']:.2f} vs {base['sharpe']:.2f}: "
              f"{verdict}; filter {c}")
        settings = {"strategy": BASE, "variant": name.removeprefix(BASE + "_"), "initial_cash": CASH, "fee": "none",
                    "filter_counts": c,
                    "baseline": {k: base[k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name, START, END, settings, out[name] | {"passed": verdict == "PASS"})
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
