"""`ultralisk_strat` deciding and filling seconds after each check, as live does (stock trials 105-106)

    python scripts/measure_live_timing.py download     (Alpaca keys; resumable)
    python scripts/measure_live_timing.py run

Declared 2026-12-30 before running, at the user's request, after the first full-size day at Schwab: 2 of 12 live
decisions differed from the backtest's because QQQ was within 4 cents of a band and crossed it in the seconds between
the check and the live price read. The backtest decides on the last trade before the check and fills at the first trade
after it. Live, matching the prices it read on 2026-12-23..30 to SIP trades, reads about 2 seconds after the check, and
its 4 full-size orders filled 3-4 seconds after it. So: decide on QQQ's last trade up to `READ` = 2.0 s after the check,
fill at TQQQ's first trade from `FILL` = 3.5 s after it.

Trial 105 (`ultralisk_strat_live_timing`): both, the live run's timing. Trial 106 (`ultralisk_strat_late_fills`): the
backtest's decisions with only the fill late, to split 105's cost into late fills and changed decisions. Bands, VWAP,
the 15:59 trade and the 07:00 sale are unchanged. Against `ultralisk_strat` in the same run, 2016-04-01..2026-12-24,
$10k, half-spread costs. Expected: 105 0.5-3 points a year lower, 106 0.5-2 lower (trial 90: a full minute late, 3.7
lower), 1-3% of checks decided differently. A cost measurement, no pass rule.

The noise rule's decision depends only on the price against the bands (an exit between a band and VWAP re-enters at
once), so a check can only change if a band lies within the next minute's range (widened by `MARGIN`, for odd lots, which
bars leave out). Trades are fetched for those checks (QQQ) and for every check whose order either run sends (TQQQ), and
put on the cached bars' adjusted basis by each day's median ratio of cached to raw prices at the half hours.
Trades: <data dir>/research/trial105_trades.json. Output: <data dir>/research/trial105_106_live_timing.txt.
"""

import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from statistics import median

import numpy as np
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockTradesRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from overnight import CASH, line, stats
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca import EASTERN, AlpacaCredentials
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 24)
READ, FILL, WINDOW = 2.0, 3.5, 20.0  # seconds after the check
MARGIN = 0.0003
PLAIN = {"@", " ", "", "F", "I", "E", "O", "5", "6"}  # sale conditions of ordinary trades (others report late or at other prices)
BASE = ULTRALISK_STRAT.name
SIGNAL, TRADED = ULTRALISK_STRAT.symbol, ULTRALISK_STRAT.traded
TRADES, OUT = "trial105_trades.json", "trial105_106_live_timing.txt"
TRIAL = {f"{BASE}_live_timing": 105, f"{BASE}_late_fills": 106}


def checks(provider: AlpacaHistoryProvider) -> list[dict]:
    """Every check of the span: day, minute, the backtest's decision price, bands, and the next minute's range."""
    found, history = [], []
    for day in provider.trading_days(START, END):
        rows = provider.minute_rows(SIGNAL, day)
        session = noise.Session.from_rows(rows) if rows else None
        if rows is None or session is None:
            continue
        if len(history) >= ULTRALISK_STRAT.history_days:
            levels = noise.premarket_levels(ULTRALISK_STRAT, history[-ULTRALISK_STRAT.history_days:])
            for k in noise.check_minutes(len(rows), ULTRALISK_STRAT.check_minutes):
                upper, lower = noise.bands(levels, session.open, k)
                price, after = session.closes[k], rows[k + 1]
                low, high = (min(price, after[2]), max(price, after[1])) if after else (price, price)
                near = any(low * (1 - MARGIN) <= band <= high * (1 + MARGIN) for band in (upper, lower))
                found.append({"key": f"{day} {k}", "day": day, "k": k, "price": price, "upper": upper, "lower": lower, "near": near})
        history.append(session)
    return found


def state(price: float, check: dict) -> int:
    return 1 if price > check["upper"] else -1 if price < check["lower"] else 0


def ordered(found: list[dict], prices: list[float]) -> set[str]:
    """The checks where a run deciding on `prices` changes its position (flat at each day's start)."""
    keys, day, side = set(), None, 0
    for check, price in zip(found, prices):
        if check["day"] != day:
            day, side = check["day"], 0
        new = state(price, check)
        if new != side:
            keys.add(check["key"])
        side = new
    return keys


class Trades:
    """Raw trade prices around checks (kept on disk) and each day's factor to the cached bars' basis."""

    def __init__(self) -> None:
        self.path = DataPaths().research / TRADES
        saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.read: dict[str, float | None] = saved.get("read", {})  # QQQ's last trade by READ s; None: none since the check
        self.fill: dict[str, float | None] = saved.get("fill", {})  # TQQQ's first trade from FILL s
        self.factor: dict[str, dict[str, float]] = saved.get("factor", {})

    def save(self) -> None:
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps({"read": self.read, "fill": self.fill, "factor": self.factor}), encoding="utf-8")
        part.replace(self.path)

    def price(self, kind: str, key: str) -> float | None:
        raw = (self.read if kind == "read" else self.fill).get(key)
        return raw * self.factor[SIGNAL if kind == "read" else TRADED][key.split()[0]] if raw else None


def trade_prices(client: StockHistoricalDataClient, key: str, symbol: str, start: float, end: float) -> list[float]:
    """Raw prices of the ordinary SIP trades from `start` to `end` seconds after a check ("day minute"), in order."""
    day, k = key.split()
    at = datetime.combine(date.fromisoformat(day), datetime.min.time(), EASTERN) + timedelta(hours=9, minutes=31 + int(k))
    request = StockTradesRequest(symbol_or_symbols=symbol, start=at + timedelta(seconds=start), end=at + timedelta(seconds=end), feed=DataFeed.SIP)
    for attempt in range(10):
        try:
            rows = client.get_stock_trades(request).data.get(symbol, [])
            break
        except Exception as e:
            if attempt == 9:
                raise
            print(f"{key}: {e}; waiting", flush=True)
            time.sleep(30)
    return [t.price for t in rows if set(t.conditions or []) <= PLAIN]


def download() -> None:
    provider, creds, trades = AlpacaHistoryProvider.from_env(), AlpacaCredentials.from_env(), Trades()
    client = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    found = checks(provider)

    def fetch(kind: str, key: str) -> None:
        prices = trade_prices(client, key, *((SIGNAL, 0.0, READ) if kind == "read" else (TRADED, FILL, WINDOW)))
        (trades.read if kind == "read" else trades.fill)[key] = (prices[-1] if kind == "read" else prices[0]) if prices else None

    def fetch_all(kind: str, keys: list[str]) -> None:
        todo = [key for key in keys if key not in (trades.read if kind == "read" else trades.fill)]
        print(f"{kind}: {len(keys)} checks, {len(todo)} to fetch", flush=True)
        for i in range(0, len(todo), 200):
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda key: fetch(kind, key), todo[i:i + 200]))
            trades.save()

    for symbol in (SIGNAL, TRADED):
        if symbol in trades.factor:
            continue
        request = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame(30, TimeFrameUnit.Minute), adjustment=Adjustment.RAW, feed=DataFeed.SIP,
                                   start=datetime.combine(START, datetime.min.time(), EASTERN), end=datetime.combine(END, datetime.max.time(), EASTERN))
        raw: dict[date, dict[int, float]] = {}
        for bar in client.get_stock_bars(request).data[symbol]:
            at = bar.timestamp.astimezone(EASTERN)
            raw.setdefault(at.date(), {})[at.hour * 60 + at.minute - 570] = bar.open
        factor = {}
        for day in sorted({c["day"] for c in found}):
            rows = provider.minute_rows(symbol, day) or []
            factor[str(day)] = median(r[0] / raw[day][m] for m in range(0, len(rows), 30) if (r := rows[m]) and m in raw[day])
        trades.factor[symbol] = factor
        trades.save()
        print(f"{symbol}: factors for {len(factor)} days, {min(factor.values()):.6f} to {max(factor.values()):.6f}", flush=True)

    fetch_all("read", [c["key"] for c in found if c["near"]])
    usual = [c["price"] for c in found]
    late = [trades.price("read", c["key"]) or c["price"] for c in found]
    fetch_all("fill", sorted(ordered(found, usual) | ordered(found, late)))
    print("done")


def run() -> None:
    provider, trades = AlpacaHistoryProvider.from_env(), Trades()
    found = checks(provider)
    missing = [c["key"] for c in found if c["near"] and c["key"] not in trades.read]
    usual = [c["price"] for c in found]
    late = [trades.price("read", c["key"]) or c["price"] for c in found]
    orders = {"usual": ordered(found, usual), "late": ordered(found, late)}
    missing += [key for key in orders["usual"] | orders["late"] if key not in trades.fill]
    if missing:
        raise SystemExit(f"{len(missing)} checks not downloaded: run download first")

    def read(day: date, k: int) -> float | None:
        return trades.price("read", f"{day} {k}")

    def fill(day: date, k: int) -> float | None:
        return trades.price("fill", f"{day} {k}")

    names = list(TRIAL)
    hooks = {names[0]: StudyHooks(price_at=read, fill_at=fill), names[1]: StudyHooks(fill_at=fill), BASE: StudyHooks()}
    runs = {name: run_noise_backtest(provider, ULTRALISK_STRAT, START, END, initial_cash=CASH, benchmark="SPY", study=hook)
            for name, hook in hooks.items()}
    days = [d.day for d in runs[BASE].daily]
    rets = {k: np.array([d.daily_return for d in r.daily]) for k, r in runs.items()}
    rets["SPY"] = np.array([d.benchmark_return or 0.0 for d in runs[BASE].daily])
    out = {k: stats(days, v) | {"ten_k": 10_000 * float(np.prod(1 + v))} for k, v in rets.items()}
    for k, r in runs.items():
        out[k] |= {"turnover": r.summary["avg_daily_turnover"], "fills": sum(d.fills for d in r.daily)}

    judged = [(c, state(p, c), state(q, c)) for c, p, q in zip(found, usual, late) if c["day"] in set(days)]
    changed = [(c, a, b) for c, a, b in judged if a != b]
    changed_days = {c["day"] for c, _, _ in changed}
    into, away = sum(a == 0 for _, a, _ in changed), sum(b == 0 for _, _, b in changed)
    by_day = dict(zip(days, rets[names[0]] - rets[names[1]]))
    gaps = np.array([by_day[d] for d in sorted(changed_days)])
    flips = {"checks": len(judged), "changed": len(changed), "changed_days": len(changed_days), "newly_beyond_band": into, "back_inside": away,
             "mean_day_bps": float(gaps.mean() * 1e4), "t": float(gaps.mean() / gaps.std(ddof=1) * len(gaps) ** 0.5),
             "days_better": float((gaps > 0).mean()), "days_worse": float((gaps < 0).mean())}
    unfilled = sum(trades.fill[key] is None for key in orders["usual"] | orders["late"])

    shown, w = [*names, BASE, "SPY"], 30
    print(f"{days[0]} .. {days[-1]}; half-spread costs; decide +{READ} s, fill +{FILL} s")
    print("Year           " + "".join(f"{k:>{w}}" for k in shown))
    for y in sorted(out["SPY"]["by_year"]):
        print(f"{y}           " + "".join(f"{out[k]['by_year'][y]:{w}.1%}" for k in shown))
    print("A year         " + "".join(f"{out[k]['compounded_annual']:{w}.1%}" for k in shown))
    print("Sharpe         " + "".join(f"{out[k]['sharpe']:{w}.2f}" for k in shown))
    print("Worst drawdown " + "".join(f"{out[k]['max_drawdown']:{w}.1%}" for k in shown))
    print("$10k became    " + "".join(f"{out[k]['ten_k']:{w},.2f}" for k in shown))
    for k in shown:
        print(line(k, out[k]) + (f"  turnover {out[k]['turnover']:.2f}x  fills {out[k]['fills']}" if k != "SPY" else ""))
    print(f"decisions: {flips}")
    print(f"orders with no trade within {WINDOW:.0f} s (usual fill kept): {unfilled}")
    base = out[BASE]
    log = None
    for name in names:
        print(f"trial {TRIAL[name]} {name}: {out[name]['compounded_annual'] - base['compounded_annual']:+.1%} a year vs {BASE}")
        settings = {"strategy": BASE, "variant": name.removeprefix(BASE + "_"), "initial_cash": CASH, "fee": "none", "fill_seconds": FILL,
                    "decide_seconds": READ if name == names[0] else 0.0,
                    "baseline": {k: base[k] for k in ("compounded_annual", "sharpe", "max_drawdown", "ten_k")}}
        log = trials.record_trial("study", name, START, END, settings, out[name] | ({"decisions": flips} if name == names[0] else {}))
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
