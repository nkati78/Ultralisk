"""Audit the history cache's prices: against an independent source, on known split days, and for outliers.

    python scripts/audit_prices.py [--minute]

Internal checks (1-minute vs 5-minute vs daily) can't catch an error in the vendor's own data, so:

1. Second source: daily returns of SPY, QQQ (from the 1-minute bars' last close; QQQ is not in the
   daily cache) and a sample of large caps vs Yahoo Finance's adjusted closes (split- and
   dividend-adjusted, like ours). Returns, not levels, so the adjustment base doesn't matter.
   Reported: days compared, median |difference|, share within 5 bps, the worst days, and yearly
   returns side by side.
2. Known splits: our adjusted daily return on big split days should look like an ordinary day, not
   a -75% to -98% drop.
3. Daily outliers: every move over 25% in either direction for a stock priced >= $5 on an index
   member day, to compare with real events.
4. With --minute: bad prints in the 1-minute bars: a bar whose high or low is more than 5% (1% for
   SPY/QQQ) beyond both neighbouring closes, per day downloaded.

Fetches public price history for the listed tickers from Yahoo; sends nothing else.
"""

import argparse
import json
import urllib.request
from collections import Counter
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np

from ultralisk.data.alpaca_history import MINUTE_BARS_DIR, AlpacaHistoryProvider, _load

NY = ZoneInfo("America/New_York")
SAMPLE = ["SPY", "QQQ", "AAPL", "MSFT", "AMZN", "GOOGL", "NVDA", "META", "TSLA", "JPM", "XOM", "JNJ", "WMT", "PG", "KO",
          "CMG", "AVGO", "NFLX", "BRK.B", "UNH", "HD", "INTC"]
SPLITS = [("AAPL", "2020-08-31"), ("TSLA", "2020-08-31"), ("NVDA", "2021-07-20"), ("AMZN", "2022-06-06"),
          ("GOOGL", "2022-07-18"), ("TSLA", "2022-08-25"), ("WMT", "2024-02-26"), ("NVDA", "2024-06-10"),
          ("CMG", "2024-06-26"), ("AVGO", "2024-07-15")]
OUTLIER = 0.25


def yahoo(symbol: str, start: date, end: date) -> dict[date, float]:
    """Adjusted close per day from Yahoo's public chart data."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol.replace('.', '-')}"
           f"?period1={int(datetime(start.year, start.month, start.day).timestamp())}"
           f"&period2={int(datetime(end.year, end.month, end.day).timestamp()) + 86400}&interval=1d&events=div%2Csplit")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
        result = json.load(r)["chart"]["result"][0]
    adj = result["indicators"]["adjclose"][0]["adjclose"]
    return {datetime.fromtimestamp(ts, NY).date(): float(a) for ts, a in zip(result["timestamp"], adj) if a is not None}


def returns(series: dict[date, float]) -> dict[date, float]:
    days = sorted(series)
    return {b: series[b] / series[a] - 1 for a, b in zip(days, days[1:])}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minute", action="store_true", help="also scan the 1-minute bars for bad prints")
    args = parser.parse_args()
    provider = AlpacaHistoryProvider.from_env()
    cache = provider._cache
    days = [d for d in provider.trading_days(date(2015, 11, 1), date(2026, 12, 1)) if (cache / "daily" / f"{d}.json.gz").exists()]
    daily = {d: _load(cache / "daily" / f"{d}.json.gz") for d in days}

    def ours(symbol: str) -> dict[date, float]:
        if symbol == "QQQ":  # not in the daily cache: last 1-minute close
            out = {}
            for d in days:
                bars = _load(cache / MINUTE_BARS_DIR / f"{d}.json.gz")
                if bars and bars.get("QQQ"):
                    out[d] = next(b[3] for b in reversed(bars["QQQ"]) if b)
            return out
        return {d: daily[d][symbol][0] for d in days if symbol in daily[d]}

    print("1. Daily returns vs Yahoo adjusted closes (bps)")
    print(f"{'symbol':>7} {'days':>5} {'median':>7} {'<=5bps':>7} {'<=20bps':>8}  worst")
    yearly: dict[str, dict[int, tuple[float, float]]] = {}
    for s in SAMPLE:
        mine = ours(s)
        if len(mine) < 2:
            print(f"{s:>7}  no data in our cache")
            continue
        theirs = yahoo(s, min(mine), max(mine))
        a, b = returns(mine), returns({d: theirs[d] for d in mine if d in theirs})
        common = sorted(set(a) & set(b))
        diff = np.array([(a[d] - b[d]) * 1e4 for d in common])
        worst = sorted(zip(np.abs(diff), common, diff), reverse=True)[:3]
        print(f"{s:>7} {len(common):>5} {np.median(np.abs(diff)):>7.2f} {np.mean(np.abs(diff) <= 5):>7.1%} {np.mean(np.abs(diff) <= 20):>8.1%}  "
              + ", ".join(f"{d} {x:+.0f}" for _, d, x in worst))
        if s in ("SPY", "QQQ"):
            for y in sorted({d.year for d in common}):
                yd = [d for d in common if d.year == y]
                yearly.setdefault(s, {})[y] = (float(np.prod([1 + a[d] for d in yd]) - 1), float(np.prod([1 + b[d] for d in yd]) - 1))
    for s, ys in yearly.items():
        print(f"  {s} yearly total return, ours vs Yahoo: " + "  ".join(f"{y} {o:+.1%}/{t:+.1%}" for y, (o, t) in ys.items()))

    print("\n2. Known split days: our adjusted daily return")
    for s, d in SPLITS:
        day = date.fromisoformat(d)
        if day in daily and s in daily[day]:
            prev = provider.previous_trading_day(day)
            r = daily[day][s][0] / daily[prev][s][0] - 1 if s in daily.get(prev, {}) else float("nan")
            print(f"  {s:>6} {d}: {r:+.2%}{'   <-- not adjusted?' if abs(r) > OUTLIER else ''}")
        else:
            print(f"  {s:>6} {d}: no bar")

    print(f"\n3. Daily moves beyond +-{OUTLIER:.0%} (price >= $5, index members that day)")
    flagged = []
    for prev, d in zip(days, days[1:]):
        members = {x for ix in ("SPX", "NDX") for x in provider.index_constituents(ix, d)}
        for s in members:
            if s in daily[d] and s in daily[prev] and daily[prev][s][0] >= 5:
                r = daily[d][s][0] / daily[prev][s][0] - 1
                if abs(r) > OUTLIER:
                    flagged.append((abs(r), d, s, r))
    print(f"  {len(flagged)} moves; per year: " + ", ".join(f"{y} {c}" for y, c in sorted(Counter(d.year for _, d, _, _ in flagged).items())))
    for _, d, s, r in sorted(flagged, reverse=True)[:25]:
        print(f"  {d} {s:>6} {r:+.1%}")

    if args.minute:
        print("\n4. Bad prints in 1-minute bars (high/low beyond both neighbouring closes)")
        per_day, worst = [], []
        files = sorted((cache / MINUTE_BARS_DIR).glob("*.json.gz"))
        for f in files:
            bars = _load(f)
            count = 0
            for s, row in bars.items():
                c = np.array([b[3] if b else np.nan for b in row])
                h = np.array([b[1] if b else np.nan for b in row])
                lo = np.array([b[2] if b else np.nan for b in row])
                limit = 0.01 if s in ("SPY", "QQQ") else 0.05
                with np.errstate(invalid="ignore"):
                    hi_n, lo_n = np.fmax(c[:-2], c[2:]), np.fmin(c[:-2], c[2:])
                    spike = (h[1:-1] > hi_n * (1 + limit)) | (lo[1:-1] < lo_n * (1 - limit))
                for k in np.flatnonzero(spike):
                    count += 1
                    size = max(h[k + 1] / hi_n[k] - 1, 1 - lo[k + 1] / lo_n[k])
                    worst.append((float(size), f.name[:10], s, int(k + 1)))
            per_day.append(count)
        print(f"  {len(files)} days scanned; flagged bars per day: mean {np.mean(per_day):.2f}, max {max(per_day)}; "
              f"days with any: {np.mean(np.array(per_day) > 0):.0%}")
        for size, d, s, k in sorted(worst, reverse=True)[:15]:
            print(f"  {d} {s:>6} minute {k:>3}: {size:+.1%} beyond neighbours")


if __name__ == "__main__":
    main()
