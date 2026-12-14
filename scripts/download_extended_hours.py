"""Download an ETF's extended-hours data for the pre-market exit studies (stock trials 32: QQQ, 42: TQQQ).

    python scripts/download_extended_hours.py [--symbol QQQ] [--start 2016-01-01] [--end 2025-12-31] [--every 2]

Writes under <data dir>/market/stocks/extended/:
  <SYMBOL>_<year>.json.gz   adjusted SIP 1-minute bars over the whole day (04:00-20:00 ET; from
                       2026-12-06 also 21:00-04:00), [ISO time, open, high, low, close, volume]
  <SYMBOL>_spreads.json     {day: {"HH:MM": quoted spread in bps}}: the last valid SIP quote in the
                       window after each of SAMPLE_TIMES, on every `every`-th trading day. Resumable.
"""

import argparse
import gzip
import json
import os
import time as clock
from datetime import date, datetime, time, timedelta, timezone

from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockQuotesRequest
from alpaca.data.timeframe import TimeFrame

from ultralisk.data.alpaca import EASTERN, quoted_spread_bps
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths

SAMPLE_TIMES = [time(4), time(5), time(6), time(7), time(8), time(8, 30), time(9), time(9, 15), time(9, 29), time(9, 30), time(15, 59)]
REGULAR = {time(9, 30), time(15, 59)}  # quotes many times a second: a short window is enough
WINDOW, REGULAR_WINDOW = timedelta(seconds=60), timedelta(seconds=2)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    parser.add_argument("--every", type=int, default=2)
    parser.add_argument("--symbol", default="QQQ")
    args = parser.parse_args()
    symbol = args.symbol
    folder = DataPaths().stock_market / "extended"
    folder.mkdir(parents=True, exist_ok=True)
    client = StockHistoricalDataClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])

    for year in range(args.start.year, args.end.year + 1):
        path = folder / f"{symbol}_{year}.json.gz"
        if path.exists():
            continue
        bars = client.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame.Minute, feed=DataFeed.SIP, adjustment=Adjustment.ALL,
            start=datetime(year, 1, 1, tzinfo=timezone.utc), end=datetime(year + 1, 1, 1, tzinfo=timezone.utc),
        )).data.get(symbol, [])
        with gzip.open(path, "wt") as f:
            json.dump([[b.timestamp.isoformat(), b.open, b.high, b.low, b.close, b.volume] for b in bars], f)
        print(year, len(bars), "bars", flush=True)

    spreads_path = folder / f"{symbol}_spreads.json"
    spreads: dict[str, dict[str, float | None]] = json.loads(spreads_path.read_text()) if spreads_path.exists() else {}
    days = AlpacaHistoryProvider.from_env().trading_days(args.start, args.end)[::args.every]
    for n, day in enumerate(d for d in days if d.isoformat() not in spreads):
        sampled: dict[str, float | None] = {}
        for at in SAMPLE_TIMES:
            start = datetime.combine(day, at, EASTERN)
            for attempt in range(10):
                try:
                    quotes = client.get_stock_quotes(StockQuotesRequest(
                        symbol_or_symbols=symbol, feed=DataFeed.SIP, start=start,
                        end=start + (REGULAR_WINDOW if at in REGULAR else WINDOW),
                    )).data.get(symbol, [])
                    break
                except Exception as e:  # rate limit: wait and retry
                    print(day, at, e, flush=True)
                    clock.sleep(60)
            valid = [s for q in quotes if (s := quoted_spread_bps(q.bid_price, q.ask_price)) is not None]
            sampled[at.strftime("%H:%M")] = valid[-1] if valid else None
        spreads[day.isoformat()] = sampled
        if n % 25 == 0:
            spreads_path.write_text(json.dumps(spreads))
            print(day, sampled, flush=True)
    spreads_path.write_text(json.dumps(spreads))


if __name__ == "__main__":
    main()
