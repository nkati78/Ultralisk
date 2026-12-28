"""Backtest an options strategy on the cached 1-minute option bars (options/data.py).

Per trading day: the strategy's pre-market step on the previous sessions, then at each check it
decides on data up to the end of that minute, and orders fill in the next minute at the option's
1-minute bar: its volume-weighted price plus/minus an assumed half-spread (the free plan has no
quote history), or with `worst` at the minute's high for buys and low for sells; plus a fee per
contract. A contract with no trade in the fill minute fills at the nearest bar within `window`
minutes (later first), else the order is dropped and counted. Positions are marked at their last
trade each day; anything still open at its expiry settles at intrinsic value against the
underlying's last price (live, Alpaca would exercise or liquidate it). Short options are allowed
with no margin model: the summary reports the largest short exposure instead.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from ultralisk.backtest.runner import BacktestResult, DailyRecord, _daily_return, summarize
from ultralisk.data.base import MinuteDataProvider
from ultralisk.options.contracts import EXPIRY_EXIT_MINUTES, MULTIPLIER, parse
from ultralisk.options.data import OptionDay, OptionHistory
from ultralisk.options.strategy import OptionOrder, OptionStrategy, opening_blocked
from ultralisk.pipeline import noise


@dataclass(frozen=True)
class CostModel:
    half_spread: float = 0.02  # dollars per share of the option (at-the-money SPY/QQQ quote $0.01-0.03 wide)
    fee: float = 0.05  # dollars per contract each way (regulatory and clearing fees; Alpaca charges no commission)
    worst: bool = False  # buy at the minute's high, sell at its low
    window: int = 5

    def describe(self) -> dict[str, Any]:
        return {"half_spread_usd": self.half_spread, "fee_per_contract": self.fee, "worst": self.worst, "window_minutes": self.window}

    def fill(self, bars: dict[int, list[float]], minute: int, quantity: int) -> float | None:
        bar = next((bars[m] for m in range(minute, minute + self.window + 1) if m in bars), None) or \
            next((bars[m] for m in range(minute - 1, minute - self.window - 1, -1) if m in bars), None)
        if bar is None:
            return None
        _, _, high, low, _, _, vwap = bar
        if self.worst:
            return high if quantity > 0 else low
        return vwap + self.half_spread if quantity > 0 else max(vwap - self.half_spread, 0.0)


class _View:
    def __init__(self, day: date, minute: int, session_minutes: int, data: dict[str, OptionDay]) -> None:
        self.day, self.minute, self.session_minutes, self._data = day, minute, session_minutes, data

    def underlying(self, symbol: str) -> list[noise.Row]:
        return self._data[symbol].underlying[:self.minute + 1]

    def chain(self, symbol: str) -> dict[date, dict[str, list[float]]]:
        return self._data[symbol].chain

    def price(self, contract: str) -> float | None:
        bars = self._data[parse(contract).underlying].bars.get(contract, {})
        return next((bars[m][4] for m in range(self.minute, -1, -1) if m in bars), None)


def run_option_backtest(
    history: OptionHistory,
    calendar: MinuteDataProvider,  # trading days and the benchmark's daily closes
    strategy: OptionStrategy,
    start: date,
    end: date,
    costs: CostModel = CostModel(),
    initial_cash: float = 100_000.0,
    benchmark: str | None = None,
) -> BacktestResult:
    cash = nav = initial_cash
    positions: dict[str, int] = {}
    marks: dict[str, float] = {}
    sessions: dict[str, list[noise.Session]] = {u: [] for u in strategy.underlyings}
    daily: list[DailyRecord] = []
    counts = {"unfilled_orders": 0, "blocked_orders": 0, "skipped_days": 0, "fills": 0, "settled_at_expiry": 0}
    max_short = 0.0

    warmup = calendar.trading_days(start - timedelta(days=strategy.history_days * 2 + 14), start - timedelta(days=1))
    for day in warmup[-strategy.history_days:] + calendar.trading_days(start, end):
        data = {u: d for u in strategy.underlyings if (d := history.day(u, day)) is not None}
        if len(data) < len(strategy.underlyings) or any(not any(d.underlying) for d in data.values()):
            if day >= start:
                counts["skipped_days"] += 1
            continue
        ready = all(len(sessions[u]) >= strategy.history_days for u in strategy.underlyings)
        if day >= start and ready:
            state = strategy.premarket({u: s[-strategy.history_days:] for u, s in sessions.items()})
            n = len(next(iter(data.values())).underlying)
            traded, fills = 0.0, 0

            def execute(orders: list[OptionOrder], minute: int) -> None:
                nonlocal cash, traded, fills
                for o in orders:
                    held = positions.get(o.symbol, 0)
                    if opening_blocked(o.symbol, o.quantity, held, day, minute, n):
                        counts["blocked_orders"] += 1
                        continue
                    underlying = data.get(parse(o.symbol).underlying)
                    price = costs.fill(underlying.bars.get(o.symbol, {}), minute, o.quantity) if underlying else None
                    if price is None:
                        counts["unfilled_orders"] += 1
                        continue
                    cash -= o.quantity * MULTIPLIER * price + abs(o.quantity) * costs.fee
                    traded += abs(o.quantity) * MULTIPLIER * price
                    fills += 1
                    positions[o.symbol] = held + o.quantity
                    if not positions[o.symbol]:
                        del positions[o.symbol]

            checks = set(noise.check_minutes(n, strategy.check_minutes))
            expiry_exit, flatten = n - EXPIRY_EXIT_MINUTES - 1, n - 2
            for k in sorted(checks | {expiry_exit, flatten}):
                if k in checks:
                    view = _View(day, k, n, data)
                    for ticket in strategy.decide(view, state, dict(positions), cash + _value(positions, view)):
                        execute(list(ticket), k + 1)
                if k == expiry_exit:
                    execute([OptionOrder(s, -q) for s, q in positions.items() if parse(s).expiry == day], k + 1)
                if k == flatten and strategy.flat_at_close:
                    execute([OptionOrder(s, -q) for s, q in positions.items()], k + 1)

            for s, q in list(positions.items()):  # still open at expiry: settle at intrinsic
                c = parse(s)
                if c.expiry <= day:
                    last = noise.Session.from_rows(data[c.underlying].underlying) if c.underlying in data else None
                    cash += q * MULTIPLIER * c.intrinsic(last.close if last else c.strike)
                    counts["settled_at_expiry"] += 1
                    del positions[s]
            for s in positions:
                bars = data[parse(s).underlying].bars.get(s, {}) if parse(s).underlying in data else {}
                if bars:
                    marks[s] = bars[max(bars)][4]
            value = sum(q * MULTIPLIER * marks.get(s, 0.0) for s, q in positions.items())
            max_short = max(max_short, -sum(q * MULTIPLIER * marks.get(s, 0.0) for s, q in positions.items() if q < 0) / max(cash + value, 1e-9))
            new_nav = cash + value
            counts["fills"] += fills
            daily.append(DailyRecord(
                day=day, nav=new_nav, daily_return=new_nav / nav - 1, turnover=traded / nav,
                gross_exposure=sum(abs(q) * MULTIPLIER * marks.get(s, 0.0) for s, q in positions.items()) / new_nav,
                net_exposure=value / new_nav, fills=fills,
                benchmark_return=_daily_return(calendar.prices([benchmark], day, 2)[benchmark]) if benchmark else None,
            ))
            nav = new_nav
        for u in strategy.underlyings:
            if (session := noise.Session.from_rows(data[u].underlying)) is not None:
                sessions[u].append(session)

    summary = summarize(daily, initial_cash) | {k: float(v) for k, v in counts.items()} | {"max_short_premium_of_nav": max_short}
    return BacktestResult(daily=daily, summary=summary)


def _value(positions: dict[str, int], view: _View) -> float:
    return sum(q * MULTIPLIER * (view.price(s) or 0.0) for s, q in positions.items())
