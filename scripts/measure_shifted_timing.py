"""`ultralisk_strat` checking a few seconds early, or waiting 30 s to order (stock trials 107-108)

    python scripts/measure_shifted_timing.py download     (Alpaca keys; resumable; needs trial 105's trades)
    python scripts/measure_shifted_timing.py run

Declared 2026-12-31 before running, at the user's request. Trials 105-106: TQQQ jumps with a breakout right at the half
hour, peaks about 2 s later and mostly settles back within 20-30 s, and the live run, which reads the price about 2.0 s
after the check and fills about 3.5 s after it, buys near the worst moment (57.0% a year against 70.9%).

Trial 107 (`ultralisk_strat_early_checks`): the same steps started `EARLY` = 6 s sooner: decide on QQQ's last trade up to
4.0 s before the check, fill at TQQQ's first trade from 2.5 s before it. Trial 108 (`ultralisk_strat_wait_30s`): decide at
2.0 s after the check as live does now, fill at TQQQ's first trade from `WAIT` = 30 s after it. The bands are the check
minute's in both; the 15:59 trade and the 07:00 sale are unchanged.

Against trial 105 (`ultralisk_strat_live_timing`), what live gets now, re-run alongside with `ultralisk_strat`,
2016-04-01..2026-12-24, $10k, half-spread costs. Expected: 107 60-70% a year, 108 58-66%. Pass: a return a year above trial
105's and a Sharpe no more than 0.2 below it. 108's 30 s was picked after seeing the drift on the same years.

107's decision can only differ from the backtest's if a band lies within the range of the minute before the check, so
QQQ trades are fetched for those checks only. Trades: <data dir>/research/trial107_trades.json. Output:
<data dir>/research/trial107_108_shifted_timing.txt.
"""

import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

import numpy as np
from alpaca.data.historical import StockHistoricalDataClient

from measure_live_timing import BASE, END, FILL, MARGIN, READ, SIGNAL, START, TRADED, WINDOW, Trades, checks, ordered, state, trade_prices
from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca import AlpacaCredentials
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

EARLY, WAIT = 6.0, 30.0
KINDS = {  # symbol, seconds from the check, last (True) or first (False) trade in the window
    "early_read": (SIGNAL, READ - EARLY - 60, READ - EARLY, True),
    "early_fill": (TRADED, FILL - EARLY, WINDOW - EARLY, False),
    "wait_fill": (TRADED, WAIT, WAIT + WINDOW - FILL, False),
}
PATH, OUT = DataPaths().research / "trial107_trades.json", "trial107_108_shifted_timing.txt"
LIVE = f"{BASE}_live_timing"
TRIAL = {f"{BASE}_early_checks": 107, f"{BASE}_wait_30s": 108}

Saved = dict[str, dict[str, float | None]]


def load() -> Saved:
    return json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {kind: {} for kind in KINDS}


def price(saved: Saved, trades: Trades, kind: str, key: str) -> float | None:
    raw = saved[kind].get(key)
    return raw * trades.factor[KINDS[kind][0]][key.split()[0]] if raw else None


def near_before(provider: AlpacaHistoryProvider, found: list[dict]) -> list[str]:
    """The checks with a band inside the range of the minute before them."""
    keys = []
    for c in found:
        row = (provider.minute_rows(SIGNAL, c["day"]) or [])[c["k"]]
        low, high = (row[2], row[1]) if row else (c["price"], c["price"])
        if any(low * (1 - MARGIN) <= band <= high * (1 + MARGIN) for band in (c["upper"], c["lower"])):
            keys.append(c["key"])
    return keys


def decision_prices(found: list[dict], saved: Saved, trades: Trades) -> dict[str, list[float]]:
    return {"usual": [c["price"] for c in found],
            "early": [price(saved, trades, "early_read", c["key"]) or c["price"] for c in found],
            "late": [trades.price("read", c["key"]) or c["price"] for c in found]}


def download() -> None:
    provider, creds, trades, saved = AlpacaHistoryProvider.from_env(), AlpacaCredentials.from_env(), Trades(), load()
    client = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    found = checks(provider)

    def fetch(kind: str, key: str) -> None:
        symbol, start, end, last = KINDS[kind]
        prices = trade_prices(client, key, symbol, max(start, end - 10) if last else start, end)
        if last and not prices:
            prices = trade_prices(client, key, symbol, start, end)
        saved[kind][key] = prices[-1 if last else 0] if prices else None

    def fetch_all(kind: str, keys: list[str]) -> None:
        todo = [key for key in keys if key not in saved[kind]]
        print(f"{kind}: {len(keys)} checks, {len(todo)} to fetch", flush=True)
        for i in range(0, len(todo), 200):
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda key: fetch(kind, key), todo[i:i + 200]))
            part = PATH.with_suffix(".part")
            part.write_text(json.dumps(saved), encoding="utf-8")
            part.replace(PATH)

    fetch_all("early_read", near_before(provider, found))
    at = decision_prices(found, saved, trades)
    fetch_all("early_fill", sorted(ordered(found, at["early"])))
    fetch_all("wait_fill", sorted(ordered(found, at["late"])))
    print("done")


def run() -> None:
    provider, trades, saved = AlpacaHistoryProvider.from_env(), Trades(), load()
    found = checks(provider)
    at = decision_prices(found, saved, trades)
    early, late = ordered(found, at["early"]), ordered(found, at["late"])
    missing = [key for keys, have in ((near_before(provider, found), saved["early_read"]), (early, saved["early_fill"]),
                                      (late, saved["wait_fill"]), (late, trades.fill)) for key in keys if key not in have]
    if missing:
        raise SystemExit(f"{len(missing)} checks not downloaded: run download first")

    names = list(TRIAL)
    hooks = {
        names[0]: StudyHooks(price_at=lambda day, k: price(saved, trades, "early_read", f"{day} {k}"),
                             fill_at=lambda day, k: price(saved, trades, "early_fill", f"{day} {k}")),
        names[1]: StudyHooks(price_at=lambda day, k: trades.price("read", f"{day} {k}"),
                             fill_at=lambda day, k: price(saved, trades, "wait_fill", f"{day} {k}")),
        LIVE: StudyHooks(price_at=lambda day, k: trades.price("read", f"{day} {k}"), fill_at=lambda day, k: trades.price("fill", f"{day} {k}")),
        BASE: StudyHooks(),
    }
    runs = {name: run_noise_backtest(provider, ULTRALISK_STRAT, START, END, initial_cash=CASH, benchmark="SPY", study=hook)
            for name, hook in hooks.items()}
    days = [d.day for d in runs[BASE].daily]
    rets = {k: np.array([d.daily_return for d in r.daily]) for k, r in runs.items()}
    rets["SPY"] = np.array([d.benchmark_return or 0.0 for d in runs[BASE].daily])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r.summary["avg_daily_turnover"], "fills": sum(d.fills for d in r.daily)}

    shown, w = [*runs, "SPY"], 30
    print(f"{days[0]} .. {days[-1]}; half-spread costs; {names[0]}: decide {READ - EARLY:+} s, fill {FILL - EARLY:+} s; "
          f"{names[1]}: decide {READ:+} s, fill {WAIT:+} s")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))

    traded = set(days)
    for label, prices in (("early", at["early"]), ("late", at["late"])):
        changed = sum(state(p, c) != state(q, c) for c, p, q in zip(found, at["usual"], prices) if c["day"] in traded)
        print(f"decisions at the {label} read that differ from the backtest's: {changed} of {sum(c['day'] in traded for c in found)}")
    print(f"orders with no trade in the window (usual fill kept): early {sum(saved['early_fill'][k] is None for k in early)}, "
          f"wait {sum(saved['wait_fill'][k] is None for k in late)}")

    base, log = out[LIVE], None
    for name in names:
        gap = np.log1p(rets[name]) - np.log1p(rets[LIVE])
        passed = out[name]["compounded_annual"] > base["compounded_annual"] and out[name]["sharpe"] >= base["sharpe"] - 0.2
        print(f"trial {TRIAL[name]} {name}: {out[name]['compounded_annual'] - base['compounded_annual']:+.1%} a year vs {LIVE}, "
              f"t of the daily difference {gap.mean() / gap.std(ddof=1) * len(gap) ** 0.5:.1f}: {'passes' if passed else 'fails'}")
        is_early = name == names[0]
        settings = {"strategy": BASE, "variant": name.removeprefix(BASE + "_"), "initial_cash": CASH, "fee": "none",
                    "decide_seconds": READ - EARLY if is_early else READ, "fill_seconds": FILL - EARLY if is_early else WAIT,
                    "baseline": {"name": LIVE} | {k: base[k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name, START, END, settings, out[name] | {"passed": bool(passed)})
    print(trials.describe(log))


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
