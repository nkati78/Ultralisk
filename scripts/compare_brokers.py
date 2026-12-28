"""TradeStation next to Schwab on the same live days: fills and fees, order by order (a check, not a trial).

    python scripts/compare_brokers.py [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--schwab-tag schwab1]

For a side-by-side real run, both brokers trading `LIVE_STRATEGY` on their own equity: TradeStation's journal and
fills (`runs/stocks/decisions/<day>.jsonl`, `fills/<day>.json`) and Schwab's (`<day>.schwab.jsonl`,
`<day>.schwab.json`; dry-run days skipped). Orders are paired by when they were decided (the 07:00 sale, each check,
the 15:59 trade) and their order within it (a reversal is two orders). For each fill:

- the consolidated (SIP) quote just before the fill's second, from Alpaca (only once it is 15 minutes old), and the
  fill against its midpoint in bps (positive = worse: paid above the mid on a buy, sold below it on a sell);
- the fill against the price the run decided on (the journal's), in bps, same sign;
- fees: TradeStation's clearing fee as tiered by the month's shares so far (`backtest/fees.py`; regulatory fees on
  sales, if TradeStation passes them on, are not in its API: check the statement), Schwab's from its transactions
  (commission, SEC and TAF fees as charged).

Then per broker over all fills, share-weighted: average cost against the mid, fees in bps of what was traded, and
the two together; the difference between the brokers in bps a trade and, at the run's own turnover (traded value
a day / equity), in % of equity a year, before compounding. Needs Alpaca and Schwab keys in the environment.
"""

import argparse
import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ultralisk.backtest.fees import TieredShareFee
from ultralisk.data.alpaca import EASTERN, AlpacaCredentials
from ultralisk.data.paths import DataPaths
from ultralisk.execution.schwab import SchwabBroker

BROKERS = {"tradestation": "", "schwab": ".schwab"}


def journal(runs: Path, day: date, tag: str) -> list[dict]:
    path = runs / "decisions" / f"{day}{tag}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def fills(runs: Path, day: date, tag: str) -> dict[str, dict]:
    path = runs / "fills" / f"{day}{tag}.json"
    return {f["id"]: f for f in json.loads(path.read_text(encoding="utf-8-sig"))} if path.exists() else {}


def live_day(lines: list[dict]) -> bool:
    return bool(lines) and not any(line.get("dry_run") for line in lines)


def label(line: dict) -> str:
    if line.get("premarket_sale"):
        return "07:00 sale"
    if line.get("open_sale"):
        return "09:30 sale"
    at = datetime.fromisoformat(line["time"]).astimezone(EASTERN).strftime("%H:%M")
    return f"{at} close" if line.get("flatten") else at


def orders(lines: list[dict], filled: dict[str, dict]) -> dict[tuple[str, int], dict]:
    """(when decided, n-th order then) -> the journal's order joined to its fill."""
    out: dict[tuple[str, int], dict] = {}
    for line in lines:
        for i, o in enumerate(line.get("orders", [])):
            f = filled.get(o.get("order_id") or "", {})
            out[(label(line), i)] = {**o, "fill": f.get("fill_price"), "filled": f.get("filled_quantity", 0.0),
                                     "filled_at": f.get("filled_at"), "status": f.get("status")}
    return out


class Quotes:
    def __init__(self) -> None:
        from alpaca.data.historical import StockHistoricalDataClient

        creds = AlpacaCredentials.from_env()
        self._client = StockHistoricalDataClient(creds.api_key, creds.secret_key)

    def mid_before(self, symbol: str, at: datetime) -> tuple[float, float] | None:
        """The last SIP bid and ask before `at` (within a minute: pre-market quotes can be sparse)."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockQuotesRequest

        reply = self._client.get_stock_quotes(StockQuotesRequest(symbol_or_symbols=symbol, start=at - timedelta(seconds=60),
                                                                 end=at, feed=DataFeed.SIP))
        quotes = [q for q in reply.data.get(symbol, []) if q.bid_price > 0 and q.ask_price > q.bid_price and q.timestamp < at]
        return (quotes[-1].bid_price, quotes[-1].ask_price) if quotes else None


def schwab_fees(day: date) -> dict[str, float]:
    """Schwab order id -> dollars charged (commission, SEC, TAF and other fees), from that day's transactions."""
    broker = SchwabBroker.from_env()
    start = datetime.combine(day, datetime.min.time(), EASTERN).astimezone(timezone.utc)
    reply = broker._http.get(f"/trader/v1/accounts/{broker._hash}/transactions", {
        "startDate": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "endDate": (start + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "types": "TRADE"})
    fees: dict[str, float] = defaultdict(float)
    for t in reply or []:
        fees[str(t.get("orderId"))] += sum(abs(float(i.get("cost") or 0)) for i in t.get("transferItems", []) if i.get("feeType"))
    return fees


def tradestation_fees(runs: Path, days: list[date]) -> dict[str, float]:
    """TradeStation order id -> clearing fee, the tier counted from every TradeStation fill since the first month's start."""
    fee, out = TieredShareFee(reference_price=1.0), {}  # notional = shares, so the fee is shares x the tier's rate
    first = days[0].replace(day=1)
    for path in sorted((runs / "fills").glob("????-??-??.json")):
        day = date.fromisoformat(path.stem)
        if first <= day <= days[-1]:
            for f in sorted(fills(runs, day, "").values(), key=lambda f: f.get("filled_at") or ""):
                if f.get("filled_quantity"):
                    out[f["id"]] = fee.charge(day, f["filled_quantity"])
    return out


def bps(fill: float, ref: float, side: str) -> float:
    return (1 if side == "buy" else -1) * (fill / ref - 1) * 10_000


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 12, 21))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--schwab-tag", default="schwab", help="Schwab's records: schwab1 for a --max-shares 1 run")
    args = parser.parse_args()
    BROKERS["schwab"] = f".{args.schwab_tag}"
    runs = DataPaths().runs("stocks")
    days = [args.start + timedelta(days=i) for i in range((args.end - args.start).days + 1)]
    days = [d for d in days if all(live_day(journal(runs, d, tag)) for tag in BROKERS.values())]
    if not days:
        raise SystemExit("no day with live journals from both brokers in that range")
    quotes = Quotes()
    ts_fees = tradestation_fees(runs, days)
    totals = {b: defaultdict(float) for b in BROKERS}  # notional, cost vs mid ($), fees ($), traded per day / equity
    for day in days:
        fee_of = {"tradestation": ts_fees, "schwab": schwab_fees(day)}
        sides = {b: orders(journal(runs, day, tag), fills(runs, day, tag)) for b, tag in BROKERS.items()}
        print(f"\n{day}")
        print(f"  {'when':<12}{'side':<5}" + "".join(f"{b:>58}" for b in BROKERS))
        print(f"  {'':<17}" + "".join(f"{'shares':>8}{'fill':>10}{'bid':>9}{'ask':>9}{'vs mid':>8}{'vs dec.':>8}{'fee $':>6}" for _ in BROKERS))
        for key in sorted(set(sides["tradestation"]) | set(sides["schwab"]), key=lambda k: (k[0] != "07:00 sale", k)):
            cells, side = [], None
            for b in BROKERS:
                o = sides[b].get(key)
                if not o or not o["fill"] or not o["filled_at"]:
                    cells.append(f"{'no fill' if o else 'no order':>58}")
                    continue
                side = "buy" if o["quantity"] > 0 else "sell"
                at = datetime.fromisoformat(o["filled_at"])
                quote = quotes.mid_before("TQQQ", at)
                mid = (quote[0] + quote[1]) / 2 if quote else None
                fee = fee_of[b].get(str(o["order_id"]), 0.0)
                notional = o["fill"] * o["filled"]
                t = totals[b]
                t["notional"] += notional
                t["fees"] += fee
                if mid:
                    t["quoted"] += notional
                    t["vs_mid"] += (1 if side == "buy" else -1) * (o["fill"] - mid) * o["filled"]
                cells.append(f"{o['filled']:>8.0f}{o['fill']:>10.4f}" + (f"{quote[0]:>9.2f}{quote[1]:>9.2f}{bps(o['fill'], mid, side):>8.2f}" if quote else f"{'no quote':>26}")
                             + f"{bps(o['fill'], o['price'], side):>8.2f}{fee:>6.2f}")
            print(f"  {key[0]:<12}{side or '':<5}" + "".join(cells))
        for b, tag in BROKERS.items():
            equity = next((line["equity"] for line in reversed(journal(runs, day, tag)) if line.get("close")), None)
            day_notional = sum(o["fill"] * o["filled"] for o in sides[b].values() if o["fill"])
            if equity:
                totals[b]["turnover"] += day_notional / equity
    print(f"\nOver {len(days)} day(s), {days[0]} to {days[-1]} (share-weighted, bps of traded value; positive = cost)")
    cost = {}
    for b, t in totals.items():
        vs_mid = t["vs_mid"] / t["quoted"] * 10_000 if t["quoted"] else 0.0
        fees = t["fees"] / t["notional"] * 10_000 if t["notional"] else 0.0
        cost[b] = vs_mid + fees
        print(f"  {b:<13} traded ${t['notional']:,.2f}, vs mid {vs_mid:+.3f}, fees {fees:.3f} (${t['fees']:.2f}), "
              f"total {cost[b]:+.3f}, turnover {t['turnover'] / len(days):.2f}x a day")
    gap = cost["tradestation"] - cost["schwab"]
    turnover = totals["tradestation"]["turnover"] / len(days)
    print(f"  TradeStation costs {gap:+.3f} bps a trade more than Schwab: about {gap / 10_000 * turnover * 252:+.2%} of equity "
          f"a year at {turnover:.2f}x a day, before compounding")


if __name__ == "__main__":
    main()
