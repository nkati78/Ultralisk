"""`ultralisk_strat` checking 6 s early, with every band setting tested before (stock trials 110-118)

    python scripts/measure_early_bands.py download     (Alpaca keys; resumable; needs trials 105's, 107's and 109's trades)
    python scripts/measure_early_bands.py run

Declared 2027-01-02 before running, at the user's request. The bands' width and history were tested with the backtest's
instant fills only (trials 71-77, 99-100): nothing beat the published bands (width 1.0, 14 sessions) except 7 sessions,
whose neighbour failed. Does the ranking hold at the early check's timing (trial 107), live from 2027-01-04?

Each trial is trial 107's timing (decide on QQQ's last trade up to 4.0 s before the check, fill at TQQQ's first trade from
2.5 s before it) with one band setting changed; the 15:59 trade and the 07:00 sale are unchanged:
- width (`StudyHooks(band_scale=)`): 110 `ultralisk_strat_early_checks_band_050`, 111 `_band_075`, 112 `_band_080`,
  113 `_band_120`, 114 `_band_150`.
- sessions averaged (`band_days`, sizing still 14-day volatility): 115 `_days_07`, 116 `_days_10`, 117 `_days_20`, 118 `_days_30`.

Against trial 107 (`ultralisk_strat_early_checks`) re-run alongside, 2016-04-01..2026-12-31, $10k, half-spread costs, over
the days every run traded (30 sessions start later). Each setting is also run at instant fills, for reference only.
Expected: every setting 2-6 points a year above its own instant-fill result, narrower bands gaining more as they trade
more; the ranking unchanged, so only 7 sessions above trial 107. Pass: a return a year above trial 107's and a Sharpe no
more than 0.2 below it; a pass is a live candidate only if a tested neighbour in its list (0.5, 0.75, 0.8, 1.0, 1.2, 1.5 /
7, 10, 14, 20, 30) other than the baseline also passes. These are the same years the settings were tested on before.

Trades: <data dir>/research/trial110_trades.json. Output: <data dir>/research/trial110_118_early_bands.txt.
"""

import io
import json
import sys
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime
from statistics import median

import numpy as np
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

import measure_early_buffer
from measure_live_timing import BASE, MARGIN, SIGNAL, START, TRADED, Trades, ordered, trade_prices
from measure_shifted_timing import KINDS, Saved, price
from overnight import CASH, line, passes, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca import EASTERN, AlpacaCredentials
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import ULTRALISK_STRAT

END = date(2026, 12, 31)
PATH, OUT = DataPaths().research / "trial110_trades.json", "trial110_118_early_bands.txt"
EARLY = f"{BASE}_early_checks"
# trial -> (variant, band_scale, band_days)
TRIALS = {110: ("band_050", 0.5, 14), 111: ("band_075", 0.75, 14), 112: ("band_080", 0.8, 14), 113: ("band_120", 1.2, 14),
          114: ("band_150", 1.5, 14), 115: ("days_07", 1.0, 7), 116: ("days_10", 1.0, 10), 117: ("days_20", 1.0, 20), 118: ("days_30", 1.0, 30)}
SETTINGS = {"": (1.0, 14)} | {v: (m, n) for v, m, n in TRIALS.values()}
FAMILIES = [["band_050", "band_075", "band_080", "", "band_120", "band_150"], ["days_07", "days_10", "", "days_20", "days_30"]]


def name(variant: str) -> str:
    return f"{EARLY}_{variant}" if variant else EARLY


def own_file() -> dict:
    return json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {"early_read": {}, "early_fill": {}, "factor": {SIGNAL: {}, TRADED: {}}}


def load() -> tuple[Saved, Trades]:
    """Trials 105's, 107's and 109's trades plus these trials' own."""
    saved, trades, own = measure_early_buffer.saved_trades(), Trades(), own_file()
    for kind in ("early_read", "early_fill"):
        saved[kind] |= own[kind]
    for symbol, days in own["factor"].items():
        trades.factor[symbol] |= days
    return saved, trades


def checks(provider: AlpacaHistoryProvider) -> dict[str, list[dict]]:
    """Per setting, every check: its key, usual decision price, bands, and whether a band lies in the minute before."""
    found: dict[str, list[dict]] = {v: [] for v in SETTINGS}
    history: list[noise.Session] = []
    for day in provider.trading_days(START, END):
        rows = provider.minute_rows(SIGNAL, day)
        session = noise.Session.from_rows(rows) if rows else None
        if rows is None or session is None:
            continue
        for v, (scale, days) in SETTINGS.items():
            strategy = replace(ULTRALISK_STRAT, band_days=days)
            if len(history) < strategy.history_days:
                continue
            levels = StudyHooks(band_scale=scale).levels(noise.premarket_levels(strategy, history[-strategy.history_days:]))
            for k in noise.check_minutes(len(rows), strategy.check_minutes):
                upper, lower = noise.bands(levels, session.open, k)
                usual, row = session.closes[k], rows[k]
                least, most = (row[2], row[1]) if row else (usual, usual)
                found[v].append({"key": f"{day} {k}", "day": day, "price": usual, "upper": upper, "lower": lower,
                                 "near": any(least * (1 - MARGIN) <= x <= most * (1 + MARGIN) for x in (upper, lower))})
        history.append(session)
    return found


def orders(found: dict[str, list[dict]], saved: Saved, trades: Trades) -> dict[str, set[str]]:
    """Per setting, the checks where it changes its position."""
    return {v: ordered(cs, [price(saved, trades, "early_read", c["key"]) or c["price"] for c in cs]) for v, cs in found.items()}


def add_factors(provider: AlpacaHistoryProvider, client: StockHistoricalDataClient, trades: Trades, own: dict) -> None:
    """Cached-to-raw price ratios for the days after trial 105's, the same way."""
    for symbol in (SIGNAL, TRADED):
        days = [d for d in provider.trading_days(date(2026, 12, 1), END) if str(d) not in trades.factor[symbol]]
        if not days:
            continue
        request = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame(30, TimeFrameUnit.Minute), adjustment=Adjustment.RAW, feed=DataFeed.SIP,
                                   start=datetime.combine(days[0], datetime.min.time(), EASTERN), end=datetime.combine(END, datetime.max.time(), EASTERN))
        raw: dict[date, dict[int, float]] = {}
        for bar in client.get_stock_bars(request).data[symbol]:
            at = bar.timestamp.astimezone(EASTERN)
            raw.setdefault(at.date(), {})[at.hour * 60 + at.minute - 570] = bar.open
        for day in days:
            rows = provider.minute_rows(symbol, day) or []
            own["factor"][symbol][str(day)] = median(r[0] / raw[day][m] for m in range(0, len(rows), 30) if (r := rows[m]) and m in raw[day])
        trades.factor[symbol] |= own["factor"][symbol]
        print(f"{symbol}: new factors {own['factor'][symbol]}", flush=True)


def download() -> None:
    provider, creds = AlpacaHistoryProvider.from_env(), AlpacaCredentials.from_env()
    client = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    (saved, trades), own, found = load(), own_file(), checks(provider)

    def save() -> None:
        part = PATH.with_suffix(".part")
        part.write_text(json.dumps(own), encoding="utf-8")
        part.replace(PATH)

    def fetch(kind: str, key: str) -> None:
        symbol, start, end, last = KINDS[kind]
        prices = trade_prices(client, key, symbol, max(start, end - 10) if last else start, end)
        if last and not prices:
            prices = trade_prices(client, key, symbol, start, end)
        own[kind][key] = saved[kind][key] = prices[-1 if last else 0] if prices else None

    def fetch_all(kind: str, keys: set[str]) -> None:
        todo = sorted(key for key in keys if key not in saved[kind])
        print(f"{kind}: {len(keys)} checks, {len(todo)} to fetch", flush=True)
        for i in range(0, len(todo), 200):
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda key: fetch(kind, key), todo[i:i + 200]))
            save()

    add_factors(provider, client, trades, own)
    save()
    fetch_all("early_read", {c["key"] for cs in found.values() for c in cs if c["near"]})
    fetch_all("early_fill", set().union(*orders(found, saved, trades).values()))
    print("done")


def backtest(job: tuple[str, bool]) -> dict:
    """One run, in its own process: days, daily returns, SPY's, turnover and fills."""
    variant, early = job
    scale, band_days = SETTINGS[variant]
    saved, trades = load()
    hooks = StudyHooks(band_scale=scale)
    if early:
        hooks = replace(hooks, price_at=lambda day, k: price(saved, trades, "early_read", f"{day} {k}"),
                        fill_at=lambda day, k: price(saved, trades, "early_fill", f"{day} {k}"))
    result = run_noise_backtest(AlpacaHistoryProvider.from_env(), replace(ULTRALISK_STRAT, band_days=band_days), START, END,
                                initial_cash=CASH, benchmark="SPY", study=hooks)
    return {"days": [d.day for d in result.daily], "rets": [d.daily_return for d in result.daily],
            "spy": [d.benchmark_return or 0.0 for d in result.daily], "turnover": result.summary["avg_daily_turnover"],
            "fills": sum(d.fills for d in result.daily)}


def run() -> None:
    saved, trades = load()
    found = checks(AlpacaHistoryProvider.from_env())
    sent = orders(found, saved, trades)
    missing = sum(c["near"] and c["key"] not in saved["early_read"] for cs in found.values() for c in cs)
    missing += sum(key not in saved["early_fill"] for keys in sent.values() for key in keys)
    if missing:
        raise SystemExit(f"{missing} checks not downloaded: run download first")

    jobs = [(v, early) for v in SETTINGS for early in (True, False)]
    with ProcessPoolExecutor(max_workers=6) as pool:
        runs = dict(zip(jobs, pool.map(backtest, jobs)))
    base_run = runs["", True]
    full = np.array(base_run["rets"])
    first = max(r["days"][0] for r in runs.values())
    days = [d for d in base_run["days"] if d >= first]
    rets = {}
    for job, r in runs.items():
        kept = [(d, x) for d, x in zip(r["days"], r["rets"]) if d >= first]
        assert [d for d, _ in kept] == days, job
        rets[job] = np.array([x for _, x in kept])
    spy = np.array([x for d, x in zip(base_run["days"], base_run["spy"]) if d >= first])

    def measured(r: np.ndarray, on: list[date]) -> dict:
        return stats(on, r) | {"ten_k": 10_000 * float(np.prod(1 + r))}

    out = {v: measured(rets[v, True], days) | {k: runs[v, True][k] for k in ("turnover", "fills")} for v in SETTINGS}
    instant = {v: measured(rets[v, False], days) for v in SETTINGS}
    out["SPY"] = instant["SPY"] = measured(spy, days)
    shown, w = [v for v, _, _ in TRIALS.values()] + ["", "SPY"], 15
    print(f"{days[0]} .. {days[-1]} (days every run traded); half-spread costs; every column but SPY with the 6 s early check")
    print("Year           " + "".join(f"{v or 'early_checks':>{w}}" for v in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[v]['by_year'][y]:{w}.1%}" for v in shown))
    print("A year         " + "".join(f"{out[v]['compounded_annual']:{w}.1%}" for v in shown))
    print("Sharpe         " + "".join(f"{out[v]['sharpe']:{w}.2f}" for v in shown))
    print("Worst drawdown " + "".join(f"{out[v]['max_drawdown']:{w}.1%}" for v in shown))
    print("$10k became    " + "".join(f"{out[v]['ten_k']:{w},.2f}" for v in shown))
    print("instant, a year" + "".join(f"{instant[v]['compounded_annual']:{w}.1%}" for v in shown))
    print("instant, Sharpe" + "".join(f"{instant[v]['sharpe']:{w}.2f}" for v in shown))
    for v in shown[:-1]:
        print(line(name(v), out[v]) + f"  turnover {out[v]['turnover']:.2f}x  fills {out[v]['fills']}  check orders {len(sent[v])}, "
              f"{sum(saved['early_fill'][k] is None for k in sent[v])} with no trade in the window (usual fill kept)")
    print(line(f"{EARLY} from {base_run['days'][0]}", measured(full, base_run["days"])))

    ok = {v: passes(out[v], out[""]) for v, _, _ in TRIALS.values()}
    log = None
    for trial, (v, scale, n) in TRIALS.items():
        family = next(f for f in FAMILIES if v in f)
        i = family.index(v)
        neighbours = [family[j] for j in (i - 1, i + 1) if 0 <= j < len(family) and family[j]]
        robust = ok[v] and any(ok[x] for x in neighbours)
        gap = np.log1p(rets[v, True]) - np.log1p(rets["", True])
        print(f"trial {trial} {name(v)}: {out[v]['compounded_annual'] - out['']['compounded_annual']:+.1%} a year vs {EARLY}, t of the daily difference "
              f"{gap.mean() / gap.std(ddof=1) * len(gap) ** 0.5:.1f}: {'passes' if ok[v] else 'fails'}{', a neighbour passes' if robust else ''}")
        settings = {"strategy": BASE, "variant": name(v).removeprefix(BASE + "_"), "initial_cash": CASH, "fee": "none", "band_scale": scale, "band_days": n,
                    "decide_seconds": KINDS["early_read"][2], "fill_seconds": KINDS["early_fill"][1], "compared_from": str(days[0]), "robust": robust,
                    "baseline": {"name": EARLY} | {k: out[""][k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name(v), START, END, settings, out[v] | {"passed": ok[v]})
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
