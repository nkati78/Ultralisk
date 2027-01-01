"""`ultralisk_strat` checking 6 s early, with trial 67's exit buffer on top (stock trial 109)

    python scripts/measure_early_buffer.py download     (Alpaca keys; resumable; needs trials 105's and 107's trades)
    python scripts/measure_early_buffer.py run

Declared 2026-12-31 before running, at the user's request. The early check (trial 107: 73.6% a year against 57.0% at the
old live timing) goes live on 2027-01-04. The exit buffer (trial 67, buffer 0.5: a position exits only once QQQ is back
inside its band by half the band's sigma; 79.7% against 71.4%) was measured with the backtest's instant fills only. Does
it still help on top of the early check?

Trial 109 (`ultralisk_strat_early_checks_exit_buffer`): trial 107's timing (decide on QQQ's last trade up to 4.0 s before
the check, fill at TQQQ's first trade from 2.5 s before it) with `StudyHooks(exit_buffer=0.5)`. The 15:59 trade and the
07:00 sale are unchanged. Against trial 107 (`ultralisk_strat_early_checks`), what live does from 2027-01-04, re-run
alongside with trial 67's buffer at instant fills and `ultralisk_strat`, 2016-04-01..2026-12-24, $10k, half-spread
costs. Expected: 78-84% a year, turnover ~2.9x, trailing trial 107 in 2025 and 2026 as the buffer trailed there before.
Pass: a return a year above trial 107's and a Sharpe no more than 0.2 below it. The buffer was chosen on these same
years (trials 67, 69-70), so a pass shows that the two changes add up, not new evidence for the buffer.

A buffered position can also turn on its exit line, so QQQ trades are fetched for checks with an exit line within the
minute before them as well. Trades: <data dir>/research/trial109_trades.json. Output:
<data dir>/research/trial109_early_buffer.txt.
"""

import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

import numpy as np
from alpaca.data.historical import StockHistoricalDataClient

from measure_live_timing import BASE, END, MARGIN, SIGNAL, START, Trades, trade_prices
from measure_shifted_timing import KINDS, load, price
from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca import AlpacaCredentials
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import ULTRALISK_STRAT

BUFFER = 0.5
PATH, OUT = DataPaths().research / "trial109_trades.json", "trial109_early_buffer.txt"
EARLY, BUFFERED = f"{BASE}_early_checks", f"{BASE}_exit_buffer"
NAME = f"{EARLY}_exit_buffer"

Saved = dict[str, dict[str, float | None]]


def buffered_checks(provider: AlpacaHistoryProvider) -> list[dict]:
    """Every check: its key, usual decision price, bands, anchors, and whether a band or exit line lies in the minute before."""
    found, history = [], []
    for day in provider.trading_days(START, END):
        rows = provider.minute_rows(SIGNAL, day)
        session = noise.Session.from_rows(rows) if rows else None
        if rows is None or session is None:
            continue
        if len(history) >= ULTRALISK_STRAT.history_days:
            levels = noise.premarket_levels(ULTRALISK_STRAT, history[-ULTRALISK_STRAT.history_days:])
            high, low = max(session.open, levels.prev_close), min(session.open, levels.prev_close)
            for k in noise.check_minutes(len(rows), ULTRALISK_STRAT.check_minutes):
                upper, lower = noise.bands(levels, session.open, k)
                usual, row = session.closes[k], rows[k]
                least, most = (row[2], row[1]) if row else (usual, usual)
                lines = (upper, lower, upper - BUFFER * (upper - high), lower + BUFFER * (low - lower))
                found.append({"key": f"{day} {k}", "day": day, "price": usual, "bands": (upper, lower), "anchors": (high, low),
                              "near": any(least * (1 - MARGIN) <= x <= most * (1 + MARGIN) for x in lines)})
        history.append(session)
    return found


def buffered_orders(found: list[dict], saved: Saved, trades: Trades) -> list[str]:
    """The checks where trial 109 changes its position."""
    study, keys, day, side = StudyHooks(exit_buffer=BUFFER), [], None, 0
    for c in found:
        if c["day"] != day:
            day, side = c["day"], 0
        at = price(saved, trades, "early_read", c["key"]) or c["price"]
        new = study.decide(side, at, c["bands"], c["anchors"], at, True)  # VWAP never decides: see docs/STOCKS.md, trial 61
        if new != side:
            keys.append(c["key"])
        side = new
    return keys


def saved_trades() -> Saved:
    """Trial 107's trades plus this trial's own."""
    saved = load()
    for kind, found in (json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {}).items():
        saved[kind] |= found
    return saved


def download() -> None:
    provider, creds, trades = AlpacaHistoryProvider.from_env(), AlpacaCredentials.from_env(), Trades()
    client = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    saved, found = saved_trades(), buffered_checks(provider)
    own: Saved = json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {"early_read": {}, "early_fill": {}}

    def fetch(kind: str, key: str) -> None:
        symbol, start, end, last = KINDS[kind]
        prices = trade_prices(client, key, symbol, max(start, end - 10) if last else start, end)
        if last and not prices:
            prices = trade_prices(client, key, symbol, start, end)
        own[kind][key] = saved[kind][key] = prices[-1 if last else 0] if prices else None

    def fetch_all(kind: str, keys: list[str]) -> None:
        todo = [key for key in keys if key not in saved[kind]]
        print(f"{kind}: {len(keys)} checks, {len(todo)} to fetch", flush=True)
        for i in range(0, len(todo), 200):
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda key: fetch(kind, key), todo[i:i + 200]))
            part = PATH.with_suffix(".part")
            part.write_text(json.dumps(own), encoding="utf-8")
            part.replace(PATH)

    fetch_all("early_read", [c["key"] for c in found if c["near"]])
    fetch_all("early_fill", buffered_orders(found, saved, trades))
    print("done")


def run() -> None:
    provider, trades, saved = AlpacaHistoryProvider.from_env(), Trades(), saved_trades()
    found = buffered_checks(provider)
    orders = buffered_orders(found, saved, trades)
    missing = [c["key"] for c in found if c["near"] and c["key"] not in saved["early_read"]] + [k for k in orders if k not in saved["early_fill"]]
    if missing:
        raise SystemExit(f"{len(missing)} checks not downloaded: run download first")

    early = StudyHooks(price_at=lambda day, k: price(saved, trades, "early_read", f"{day} {k}"),
                       fill_at=lambda day, k: price(saved, trades, "early_fill", f"{day} {k}"))
    both = StudyHooks(price_at=early.price_at, fill_at=early.fill_at, exit_buffer=BUFFER)
    hooks = {NAME: both, EARLY: early, BUFFERED: StudyHooks(exit_buffer=BUFFER), BASE: StudyHooks()}
    runs = {name: run_noise_backtest(provider, ULTRALISK_STRAT, START, END, initial_cash=CASH, benchmark="SPY", study=hook)
            for name, hook in hooks.items()}
    days = [d.day for d in runs[BASE].daily]
    rets = {k: np.array([d.daily_return for d in r.daily]) for k, r in runs.items()}
    rets["SPY"] = np.array([d.benchmark_return or 0.0 for d in runs[BASE].daily])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r.summary["avg_daily_turnover"], "fills": sum(d.fills for d in r.daily)}

    shown, w = [*runs, "SPY"], 42
    print(f"{days[0]} .. {days[-1]}; half-spread costs; exit buffer {BUFFER}")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))
    print(f"orders with no trade in the window (usual fill kept): {sum(saved['early_fill'][k] is None for k in orders)} of {len(orders)}")

    base, gap = out[EARLY], np.log1p(rets[NAME]) - np.log1p(rets[EARLY])
    passed = out[NAME]["compounded_annual"] > base["compounded_annual"] and out[NAME]["sharpe"] >= base["sharpe"] - 0.2
    print(f"days that differ from {EARLY}: {(abs(gap) > 1e-4).sum()} of {len(gap)}")
    print(f"trial 109 {NAME}: {out[NAME]['compounded_annual'] - base['compounded_annual']:+.1%} a year vs {EARLY}, "
          f"t of the daily difference {gap.mean() / gap.std(ddof=1) * len(gap) ** 0.5:.1f}: {'passes' if passed else 'fails'}")
    settings = {"strategy": BASE, "variant": NAME.removeprefix(BASE + "_"), "initial_cash": CASH, "fee": "none", "exit_buffer": BUFFER,
                "decide_seconds": KINDS["early_read"][2], "fill_seconds": KINDS["early_fill"][1],
                "baseline": {"name": EARLY} | {k: base[k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
    print(trials.describe(trials.record_trial("study", NAME, START, END, settings, out[NAME] | {"passed": bool(passed)})))


def main() -> None:
    if sys.argv[1:] == ["download"]:
        return download()
    if sys.argv[1:] != ["run"]:
        raise SystemExit(__doc__)
    out = io.StringIO()
    with redirect_stdout(out):
        run()
    print(out.getvalue())
    (DataPaths().research / OUT).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
