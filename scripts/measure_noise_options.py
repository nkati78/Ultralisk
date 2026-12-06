"""Noise-boundary momentum traded with QQQ options instead of the ETF.

    python scripts/measure_noise_options.py [in_sample|validation]

Declared 2026-12-05, before any option price was looked at. The signal is noise_qqq exactly as
traded (pipeline/noise.py, the engine's fills on QQQ's 1-minute bars): each long becomes a call
bought at the entry and sold at the exit, each short a put. The question: does the option version
beat the same trades on the ETF at up to 4x (the paper's leverage), on the same days?

Alpaca's option history starts in February 2024, so in-sample is 2024-02-01 .. 2024-12-31
(~230 days, a short sample: a few big days can decide it).

Option variants (8, all in one trial):
  expiry: 0dte (expires that day) or 1dte (next trading day's expiry); QQQ lists daily expiries
  strike: atm (nearest to QQQ's price at the decision) or otm (nearest to 0.5% out of the money)
  sizing: delta (contracts whose delta matches the ETF exposure at up to 4x: min(4, 2% / 14-day
          vol) of equity; delta from Black-Scholes at the implied volatility of the entry price,
          rate 5%) or premium (2% of equity in premium per trade: the most a trade can lose)
Standard strikes only (whole or half dollars: odd adjusted strikes such as 414.78 trade thinly). Fills: the
volume-weighted price of the option's bar at the fill minute, else the first bar with a trade in the
next 5 minutes, else the last one in the 5 minutes before; otherwise the trade is dropped and counted. No quote history, so two cost models:
  base: pay $0.02 above it on a buy, receive $0.02 below on a sell (a $0.04 spread; at-the-money
        QQQ options usually quote $0.01-0.03 in the session), plus $0.05 a contract each way in fees
  worst: buy at the minute's high, sell at its low, plus the same fees
Contracts are fractional here (a return model); whole contracts need roughly $100k for 4x.

Comparisons on the same days: the ETF at the engine's sizing (min(1, 2%/vol)) and at up to 4x,
each paying half QQQ's average spread per trade.

Expected: delta-sized options lose to the ETF at 4x after costs (they pay time decay and the
spread, and gain convexity only on big moves; 0dte decays fastest but has the most convexity);
premium-sized options have the biggest return swings. Pass, fixed now: a variant "beats 4x"
if, under the base costs, its annual return and Sharpe both exceed the ETF at 4x and its max
drawdown is no worse. A variant that passes in-sample gets one look at validation (2025).
Logged as one "study".
"""

import argparse
import gzip
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_noise_robustness import stats  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca import EASTERN, AlpacaCredentials  # noqa: E402
from ultralisk.data.alpaca_history import SPREAD_KIND, AlpacaHistoryProvider  # noqa: E402
from ultralisk.data.paths import DataPaths  # noqa: E402
from ultralisk.pipeline import noise  # noqa: E402
from ultralisk.strategies import NOISE_QQQ  # noqa: E402

OPTIONS_START = date(2024, 2, 1)
OTM = 0.005
MAX_LEVERAGE, PREMIUM_BUDGET = 4.0, 0.02
HALF_SPREAD, FEE = 0.02, 0.05  # dollars per contract-share, dollars per contract
RATE = 0.05
FILL_WINDOW = 5  # minutes to find an option trade after the fill time
CACHE = DataPaths().research / "noise_options_cache"  # this void study's own cache (adjusted prices)
VARIANTS = [(e, k, s) for e in ("0dte", "1dte") for k in ("atm", "otm") for s in ("delta", "premium")]


@dataclass(frozen=True)
class Trade:
    day: date
    side: int
    entry: int  # minute of the entry fill
    exit: int  # minute of the exit fill
    decide_price: float  # QQQ at the entry decision
    s_in: float  # QQQ fills
    s_out: float
    size: float  # ETF exposure at the engine's sizing (max_leverage 1), fraction of equity
    size4: float  # at up to 4x


def etf_trades(provider: AlpacaHistoryProvider, start: date, end: date) -> tuple[list[date], list[Trade]]:
    """noise_qqq's trades, the fills as in run_noise_backtest."""
    s = NOISE_QQQ
    days = provider.trading_days(start - timedelta(days=60), end)
    history: list[noise.Session] = []
    out: list[Trade] = []
    traded_days: list[date] = []
    for day in days:
        rows = provider.minute_rows(s.symbol, day)
        session = noise.Session.from_rows(rows) if rows else None
        if session is None:
            continue
        if day >= start and len(history) >= s.history_days:
            levels = noise.premarket_levels(s, history[-s.history_days:])
            size4 = min(MAX_LEVERAGE, s.target_vol / levels.daily_vol)
            fills: list[float | None] = [None] * len(rows)
            for k in range(len(rows) - 1, -1, -1):
                fills[k] = rows[k][0] if rows[k] else (fills[k + 1] if k + 1 < len(rows) else None)
            side, entry, s_in, decided = 0, 0, 0.0, 0.0
            for k in noise.check_minutes(len(rows), s.check_minutes):
                price, fill = session.closes[k], fills[k + 1]
                if fill is None:
                    break
                upper, lower = noise.bands(levels, session.open, k)
                new = noise.decide(side, price, upper, lower, noise.vwap(rows[:k + 1]) or price, s.long_short)
                if new != side:
                    if side:
                        out.append(Trade(day, side, entry, k + 1, decided, s_in, fill, levels.size, size4))
                    side = new
                    entry, s_in, decided = k + 1, fill, price
            if side:
                out.append(Trade(day, side, entry, len(rows) - 1, decided, s_in, fills[-1] or session.close, levels.size, size4))
            traded_days.append(day)
        history.append(session)
    return traded_days, out


def _load(path: Path) -> object | None:
    return json.loads(gzip.decompress(path.read_bytes())) if path.exists() else None


def _save(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(value).encode()))


class OptionData:
    """Contracts per expiry and 1-minute option bars per day, cached under history/options."""

    def __init__(self) -> None:
        from alpaca.data.historical.option import OptionHistoricalDataClient
        from alpaca.trading.client import TradingClient

        creds = AlpacaCredentials.from_env()
        self._trading = TradingClient(creds.api_key, creds.secret_key, paper=True)
        self._data = OptionHistoricalDataClient(creds.api_key, creds.secret_key)

    def strikes(self, expiry: date) -> dict[str, list[float]]:
        """{"call": [...], "put": [...]} strikes listed for QQQ at `expiry`."""
        path = CACHE / f"contracts_{expiry.isoformat()}.json.gz"
        cached = _load(path)
        if cached is None:
            from alpaca.trading.requests import GetOptionContractsRequest

            out: dict[str, list[float]] = {"call": [], "put": []}
            for status in ("inactive", "active"):
                token = None
                while True:
                    r = self._trading.get_option_contracts(GetOptionContractsRequest(
                        underlying_symbols=["QQQ"], status=status, expiration_date=expiry, limit=10000, page_token=token))
                    for c in r.option_contracts or []:
                        if c.root_symbol == "QQQ" and float(c.strike_price) * 2 == int(float(c.strike_price) * 2):  # skip odd adjusted strikes (e.g. 414.78)
                            out[c.type.value].append(float(c.strike_price))
                    token = r.next_page_token
                    if not token:
                        break
            cached = {k: sorted(set(v)) for k, v in out.items()}
            _save(path, cached)
        return cached  # type: ignore[return-value]

    def bars(self, day: date, symbols: list[str]) -> dict[str, dict[int, list[float]]]:
        """Per symbol, minute of the session -> [high, low, vwap] for minutes with a trade."""
        path = CACHE / f"bars_{day.isoformat()}.json.gz"
        cached: dict = _load(path) or {}  # type: ignore[assignment]
        missing = [s for s in symbols if s not in cached]
        if missing:
            from alpaca.data.requests import OptionBarsRequest
            from alpaca.data.timeframe import TimeFrame

            start = datetime(day.year, day.month, day.day, 9, 30, tzinfo=EASTERN)
            r = self._data.get_option_bars(OptionBarsRequest(symbol_or_symbols=missing, timeframe=TimeFrame.Minute, start=start, end=start + timedelta(hours=6, minutes=30)))
            for sym in missing:
                cached[sym] = {str(int((b.timestamp - start).total_seconds() // 60)): [float(b.high), float(b.low), float(b.vwap or b.close)]
                               for b in r.data.get(sym, [])}
            _save(path, cached)
        return {s: {int(k): v for k, v in cached[s].items()} for s in symbols}


def occ(expiry: date, kind: str, strike: float) -> str:
    return f"QQQ{expiry:%y%m%d}{'C' if kind == 'call' else 'P'}{round(strike * 1000):08d}"


def bs_delta(price: float, s: float, k: float, t: float, kind: str) -> float | None:
    """Black-Scholes delta at the volatility implied by `price` (bisection); None if no volatility fits."""
    def value(vol: float) -> tuple[float, float]:
        d1 = (math.log(s / k) + (RATE + vol * vol / 2) * t) / (vol * math.sqrt(t))
        d2 = d1 - vol * math.sqrt(t)
        n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))  # noqa: E731
        if kind == "call":
            return s * n(d1) - k * math.exp(-RATE * t) * n(d2), n(d1)
        return k * math.exp(-RATE * t) * n(-d2) - s * n(-d1), n(d1) - 1

    lo, hi = 0.01, 5.0
    if not value(lo)[0] <= price <= value(hi)[0]:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if value(mid)[0] < price else (lo, mid)
    return value((lo + hi) / 2)[1]


def first_bar(bars: dict[int, list[float]], minute: int) -> list[float] | None:
    after = next((bars[m] for m in range(minute, minute + FILL_WINDOW + 1) if m in bars), None)
    return after or next((bars[m] for m in range(minute - 1, minute - FILL_WINDOW - 1, -1) if m in bars), None)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())
    start = max(start, OPTIONS_START)

    provider = AlpacaHistoryProvider.from_env()
    days, trades = etf_trades(provider, start, end)
    calendar = provider.trading_days(start, end + timedelta(days=10))
    following = {d: calendar[i + 1] for i, d in enumerate(calendar[:-1])}
    data = OptionData()
    print(f"noise_qqq with QQQ options, {days[0]} .. {days[-1]}: {len(trades)} trades on {len(days)} days")

    by_day: dict[date, list[Trade]] = defaultdict(list)
    for t in trades:
        by_day[t.day].append(t)
    daily: dict[str, dict[date, float]] = defaultdict(lambda: dict.fromkeys(days, 0.0))
    dropped: dict[str, int] = defaultdict(int)
    premium_spent: dict[str, list[float]] = defaultdict(list)
    option_return: dict[str, list[float]] = defaultdict(list)
    for n, day in enumerate(days):
        past = [x for d in provider.trading_days(day - timedelta(days=40), day - timedelta(days=1))[-20:]
                if (x := (provider._spreads.load(SPREAD_KIND, d) or {}).get("QQQ")) is not None]  # noqa: SLF001
        half = (float(np.mean(past)) if past else 0.6) / 2 / 1e4
        picks: dict[tuple[Trade, str], str] = {}
        for t in by_day[day]:
            daily["etf_1x"][day] += t.size * (t.side * (t.s_out / t.s_in - 1) - 2 * half) * 1e4
            daily["etf_4x"][day] += t.size4 * (t.side * (t.s_out / t.s_in - 1) - 2 * half) * 1e4
            kind = "call" if t.side == 1 else "put"
            for expiry_name, expiry in (("0dte", day), ("1dte", following[day])):
                listed = data.strikes(expiry)[kind]
                for strike_name, target in (("atm", t.decide_price), ("otm", t.decide_price * (1 + t.side * OTM))):
                    if listed:
                        picks[(t, f"{expiry_name}_{strike_name}")] = occ(expiry, kind, min(listed, key=lambda x: abs(x - target)))
        bars = data.bars(day, sorted(set(picks.values()))) if picks else {}
        for t in by_day[day]:
            for e, k, sizing in VARIANTS:
                key = f"{e}_{k}"
                sym = picks.get((t, key))
                b_in, b_out = (first_bar(bars[sym], t.entry), first_bar(bars[sym], t.exit)) if sym else (None, None)
                for cost in ("base", "worst"):
                    name = f"{e}_{k}_{sizing}_{cost}"
                    if b_in is None or b_out is None:
                        dropped[name] += 1
                        continue
                    if cost == "base":
                        p_in, p_out = b_in[2] + HALF_SPREAD, max(b_out[2] - HALF_SPREAD, 0.0)
                    else:
                        p_in, p_out = b_in[0], b_out[1]
                    expiry = day if e == "0dte" else following[day]
                    minutes_left = (datetime.combine(expiry, datetime.min.time()) - datetime.combine(day, datetime.min.time())).days * 1440 + 390 - t.entry
                    if sizing == "delta":
                        strike = int(sym[-8:]) / 1000
                        delta = bs_delta(b_in[2], t.s_in, strike, minutes_left / 525_600, "call" if t.side == 1 else "put")
                        if delta is None or abs(delta) < 0.05:
                            dropped[name] += 1
                            continue
                        contracts = t.size4 / (abs(delta) * 100 * t.s_in)  # per $1 of equity
                    else:
                        contracts = PREMIUM_BUDGET / (p_in * 100)
                    pnl = contracts * (100 * (p_out - p_in) - 2 * FEE)
                    daily[name][day] += pnl * 1e4
                    premium_spent[name].append(contracts * 100 * p_in)
                    option_return[name].append(p_out / p_in - 1)
        if n % 40 == 0:
            print(f"  {day} ({n + 1}/{len(days)})", flush=True)

    results: dict[str, dict] = {}
    print(f"\n{'':>26} {'%/yr':>7} {'Sharpe':>6} {'t':>5} {'maxDD':>7} {'bps/day':>8} {'premium':>8} {'opt ret':>8} {'dropped':>7}")
    for name, by in daily.items():
        r = stats(days, np.array([by[d] for d in days]))
        if premium_spent[name]:
            r |= {"avg_premium_of_equity": float(np.mean(premium_spent[name])), "avg_option_return": float(np.mean(option_return[name]))}
        r["dropped_trades"] = dropped[name]
        results[name] = r
        print(f"{name:>26} {r['annual_return']:>7.1%} {r['sharpe']:>6.2f} {r['t']:>5.1f} {r['max_drawdown']:>7.1%} {r['net_bps_per_day']:>8.2f} "
              f"{r.get('avg_premium_of_equity', float('nan')):>8.2%} {r.get('avg_option_return', float('nan')):>8.1%} {dropped[name]:>7}")

    bench = results["etf_4x"]
    passed = [n for n, r in results.items() if n.endswith("_base") and r["annual_return"] > bench["annual_return"]
              and r["sharpe"] > bench["sharpe"] and r["max_drawdown"] >= bench["max_drawdown"]]
    print(f"\nBeat the ETF at up to 4x (base costs; return, Sharpe and drawdown): {passed or 'none'}")
    settings = {"signal": NOISE_QQQ.name, "variants": ["_".join(v) for v in VARIANTS], "otm": OTM, "max_leverage": MAX_LEVERAGE,
                "premium_budget": PREMIUM_BUDGET, "half_spread_usd": HALF_SPREAD, "fee_per_contract": FEE, "rate": RATE,
                "fill": f"option bar VWAP at the fill minute, else nearest within {FILL_WINDOW} minutes (later first)", "trades": len(trades), "passed": passed}
    log = trials.record_trial("study", "noise_momentum_options", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
