"""One live day at Schwab checked against Alpaca's consolidated (SIP) data. Read-only.

    python scripts/verify_live_day.py [YYYY-MM-DD] [--tag TAG]     (default today; SIP data must be 15+ minutes old)

Replays `LIVE_STRATEGY` on Alpaca's 1-minute bars beside the live journal (`runs/stocks/decisions/<day>.jsonl`): price,
bands, VWAP and side at every check, then every real fill (`fills/<day>.json`) against the SIP bid and ask just before
its order was decided (vs mid, + = worse), and the close. Unlike `compare_live_backtest.py` it needs no cached data, so
it runs the same afternoon."""

import argparse
import json
from datetime import date, datetime, timedelta

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockQuotesRequest

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials, AlpacaDataProvider
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import LIVE_STRATEGY, STRATEGIES


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("day", nargs="?", type=date.fromisoformat, default=datetime.now(EASTERN).date())
    parser.add_argument("--tag", default="", help="a tagged run's records")
    args = parser.parse_args()
    day, name = args.day, f"{args.day}{'.' + args.tag if args.tag else ''}"
    strategy, runs = STRATEGIES[LIVE_STRATEGY], DataPaths().runs("stocks")
    provider = AlpacaDataProvider.from_env()
    days = provider.trading_days(day - timedelta(days=strategy.history_days * 2 + 14), day)
    if days[-1] != day:
        raise SystemExit(f"{day}: not a trading day")
    lines = [json.loads(line) for line in (runs / "decisions" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]
    history = [noise.Session.from_rows(provider.minute_rows(strategy.symbol, d)) for d in days[:-1][-strategy.history_days:]]
    levels = noise.premarket_levels(strategy, history)
    rows = provider.minute_rows(strategy.symbol, day)
    session = noise.Session.from_rows(rows)
    print(f"{day}: SIP previous close {levels.prev_close}, open {session.open}, daily vol {levels.daily_vol:.4%}, size {levels.size:.4f}")

    print("check | QQQ live / SIP | upper live / SIP | lower live / SIP | VWAP live / SIP | side live / SIP | orders")
    side = checks = differing = 0
    for line in lines:
        at = datetime.fromisoformat(line["time"]).astimezone(EASTERN)
        orders = ", ".join(f"{o['quantity']:+.0f} @ {o.get('price')}" + (f" ERROR {o['error']}" if o.get("error") else "") for o in line.get("orders", []))
        if "upper" in line:
            k = at.hour * 60 + at.minute - (9 * 60 + 30) - 1
            upper, lower = noise.bands(levels, session.open, k)
            price = session.closes[k]
            vwap = noise.vwap(rows[:k + 1]) or price
            new = noise.decide(side, price, upper, lower, vwap, strategy.long_short)
            checks, differing = checks + 1, differing + (new != line["new_side"])
            print(f"{at:%H:%M} | {line['price']} / {price} | {line['upper']:.4f} / {upper:.4f} | {line['lower']:.4f} / {lower:.4f} | "
                  f"{line['vwap']:.4f} / {vwap:.4f} | {line['side']:+d}->{line['new_side']:+d} / {side:+d}->{new:+d} | {orders or '-'}"
                  + ("" if new == line["new_side"] else "   <-- DIFFERS"))
            side = new
        elif line.get("premarket_sale") or line.get("open_sale") or line.get("flatten"):
            what = "07:00 sale" if line.get("premarket_sale") else "open sale" if line.get("open_sale") else "close trade"
            print(f"{at:%H:%M} | {what}: held {line['held']}, {orders or 'no order'}")
        elif line.get("close"):
            print(f"close: equity {line['equity']}, cash {line['cash']}, positions {line['positions']}")
    print(f"checks: {checks}, decisions differing: {differing}")

    path = runs / "fills" / f"{name}.json"
    creds = AlpacaCredentials.from_env()
    client = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    decided = {o["order_id"]: datetime.fromisoformat(line.get("read_at", line["time"])) for line in lines for o in line.get("orders", []) if o.get("order_id")}
    for fill in json.loads(path.read_text(encoding="utf-8")) if path.exists() else []:
        if not fill["filled_quantity"]:
            print(f"{fill['side']} {fill['quantity']}: {fill['status']}, not filled")
            continue
        at = decided.get(fill["id"]) or datetime.fromisoformat(fill["submitted_at"])
        quotes = client.get_stock_quotes(StockQuotesRequest(symbol_or_symbols=fill["symbol"], start=at - timedelta(seconds=60), end=at, feed=DataFeed.SIP))
        quote = next((q for q in reversed(quotes.data.get(fill["symbol"], [])) if 0 < q.bid_price < q.ask_price), None)
        text = f"{at.astimezone(EASTERN):%H:%M:%S} {fill['side']} {fill['filled_quantity']} {fill['symbol']} at {fill['fill_price']}"
        if quote is None:
            print(f"{text}: no SIP quote in the minute before")
            continue
        mid = (quote.bid_price + quote.ask_price) / 2
        cost = (fill["fill_price"] / mid - 1) * 10_000 * (1 if fill["side"] == "buy" else -1)
        print(f"{text}: SIP bid {quote.bid_price} ask {quote.ask_price}, vs mid {cost:+.2f} bps, vs decision price {fill['slippage_bps']:+.2f} bps")


if __name__ == "__main__":
    main()
