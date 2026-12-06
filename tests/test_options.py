"""The options side: contracts and pricing, the 1-minute option backtester, the live day, the broker."""

import json
import math
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ultralisk.execution.alpaca import AccountSummary, AlpacaBroker, OrderRecord
from ultralisk.options.alpaca import AlpacaOptionsBroker
from ultralisk.options.backtest import CostModel, run_option_backtest
from ultralisk.options.contracts import Contract, bs_delta, bs_price, implied_vol, parse
from ultralisk.options.data import OptionDay
from ultralisk.options.live import run_options_day
from ultralisk.options.strategies import NOISE_QQQ_0DTE
from ultralisk.options.strategy import OptionOrder, opening_blocked
from ultralisk.data.alpaca import EASTERN

DAY = date(2025, 6, 4)  # a Wednesday
DAYS = [DAY - timedelta(days=n) for n in range(40, -1, -1) if (DAY - timedelta(days=n)).weekday() < 5]
STRIKES = [float(k) for k in range(95, 108)]


# --- contracts ---

def test_occ_symbols_round_trip() -> None:
    c = Contract("QQQ", date(2024, 6, 3), "call", 450.0)
    assert c.symbol == "QQQ240603C00450000" and parse(c.symbol) == c
    assert parse("SPY250117P00512500") == Contract("SPY", date(2025, 1, 17), "put", 512.5)


def test_black_scholes_parity_implied_vol_and_delta() -> None:
    s, k, t, vol = 100.0, 101.0, 30 / 365, 0.2
    call, put = bs_price("call", s, k, t, vol), bs_price("put", s, k, t, vol)
    assert call - put == pytest.approx(s - k * math.exp(-0.05 * t))
    assert implied_vol("call", call, s, k, t) == pytest.approx(vol, abs=1e-6)
    assert 0.4 < bs_delta("call", s, k, t, vol) < 0.5 and bs_delta("put", s, k, t, vol) == pytest.approx(bs_delta("call", s, k, t, vol) - 1)
    assert implied_vol("call", 0.5, s, 90.0, t) is None  # below intrinsic: no volatility fits


def test_no_opening_in_expiring_contracts_after_the_cutoff() -> None:
    sym = Contract("QQQ", DAY, "call", 100.0).symbol
    assert opening_blocked(sym, 1, 0, DAY, 360, 390)  # 15:30 on a full day
    assert not opening_blocked(sym, 1, 0, DAY, 359, 390)
    assert not opening_blocked(sym, -1, 2, DAY, 380, 390)  # closing is always allowed
    assert not opening_blocked(Contract("QQQ", DAY + timedelta(days=1), "call", 100.0).symbol, 1, 0, DAY, 380, 390)


# --- shared fakes: QQQ at 100 for weeks, then a breakout to 103 after the open ---

def _quiet(drift: float = 0.5) -> list[list[float] | None]:
    return [[p, p, p, p, 1000.0] for p in (100.0 + drift * k / 389 for k in range(390))]


def _breakout() -> list[list[float] | None]:
    return [[p, p, p, p, 1000.0] for p in (100.0 + 3.0 * min(k, 20) / 20 for k in range(390))]


def _option_day(rows: list[list[float] | None], day: date) -> OptionDay:
    """Every listed contract trades every minute at intrinsic value + $1."""
    chain = {day: {"call": STRIKES, "put": STRIKES}, day + timedelta(days=1): {"call": STRIKES, "put": STRIKES}}
    bars: dict[str, dict[int, list[float]]] = {}
    for c in OptionDay(rows, chain).contracts("QQQ"):
        bars[c.symbol] = {}
        for m, r in enumerate(rows):
            p = c.intrinsic(r[3]) + 1.0
            bars[c.symbol][m] = [m, p, p + 0.05, p - 0.05, p, 10.0, p]
    return OptionDay(rows, chain, bars)


class FakeHistory:
    def __init__(self, today: list[list[float] | None]) -> None:
        self.rows = {d: _quiet() for d in DAYS[:-1]} | {DAY: today}

    def day(self, underlying: str, day: date) -> OptionDay | None:
        return _option_day(self.rows[day], day) if day in self.rows else None


class FakeCalendar:
    def trading_days(self, start: date, end: date) -> list[date]:
        return [d for d in DAYS if start <= d <= end]

    def prices(self, ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {i: [100.0] * lookback for i in ids}


def _expected_contracts(price: float = 103.0, strike: float = 103.0) -> int:
    """Delta-matched size: 4x equity (2% / ~0.1% daily vol, capped at 4) over delta x 100 x price."""
    t = (390 - 30) / 525_600
    vol = implied_vol("call", 1.0, price, strike, t)
    return round(4 * 100_000 / (bs_delta("call", price, strike, t, vol) * 100 * price))


# --- backtest ---

def test_backtest_buys_a_same_day_call_on_the_breakout_and_closes_it_before_expiry() -> None:
    result = run_option_backtest(FakeHistory(_breakout()), FakeCalendar(), NOISE_QQQ_0DTE, DAYS[-2], DAY, CostModel(), 100_000.0)

    n = _expected_contracts()
    costs = 2 * n * 100 * 0.02 + 2 * n * 0.05  # half-spread each way, fees each way
    assert result.daily[-1].fills == 2  # bought at 10:00, sold at 15:40 (expiry exit)
    assert result.daily[-1].nav == pytest.approx(100_000.0 - costs)  # flat option price after the entry: only costs
    assert result.summary["unfilled_orders"] == 0 and result.summary["settled_at_expiry"] == 0


def test_worst_fills_buy_at_the_high_and_sell_at_the_low() -> None:
    result = run_option_backtest(FakeHistory(_breakout()), FakeCalendar(), NOISE_QQQ_0DTE, DAYS[-2], DAY, CostModel(worst=True), 100_000.0)
    n = _expected_contracts()
    assert result.daily[-1].nav == pytest.approx(100_000.0 - 2 * n * 100 * 0.05 - 2 * n * 0.05)


# --- live ---

class Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def sleep_until(self, at: datetime) -> None:
        self.current = max(self.current, at)


def _at(h: int, m: int, day: date = DAY) -> datetime:
    return datetime.combine(day, time(h, m), EASTERN)


class FakeStocks:
    def __init__(self, clock: Clock, history: FakeHistory) -> None:
        self.clock, self.history = clock, history

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return (_at(9, 30, day), _at(16, 0, day)) if day in DAYS else None

    def trading_days(self, start: date, end: date) -> list[date]:
        return [d for d in DAYS if start <= d <= end]

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False, raw: bool = False) -> list | None:
        rows = self.history.rows.get(day)
        return rows if rows is None or until is None else rows[:int((until - _at(9, 30, day)).total_seconds() // 60)]


class FakeOptions:
    def __init__(self, clock: Clock, history: FakeHistory) -> None:
        self.clock, self.day = clock, history.day("QQQ", DAY)

    def chain(self, underlying: str, today: date, price: float, max_dte: int, band: float) -> dict:
        return self.day.chain

    def prices(self, symbols: list[str]) -> dict[str, float]:
        m = int((self.clock.now() - _at(9, 30)).total_seconds() // 60) - 1
        return {s: self.day.bars[s][m][4] for s in symbols if s in self.day.bars}


class FakeOptionBroker:
    def __init__(self) -> None:
        self.held: dict[str, int] = {}
        self.tickets: list[tuple] = []

    def account(self) -> AccountSummary:
        return AccountSummary(100_000.0, 100_000.0, 200_000.0, False)

    def positions(self) -> dict[str, int]:
        return dict(self.held)

    def submit(self, ticket: tuple, limit_price: float | None = None) -> str:
        self.tickets.append(ticket)
        for o in ticket:
            self.held[o.symbol] = self.held.get(o.symbol, 0) + o.quantity
            if not self.held[o.symbol]:
                del self.held[o.symbol]
        return f"order-{len(self.tickets)}"

    def cancel_all(self) -> None:
        pass

    def order_history(self, after: datetime) -> list[OrderRecord]:
        return []


def test_live_day_trades_the_same_contracts_as_the_backtest_and_exits_before_expiry(tmp_path: Path) -> None:
    clock, history = Clock(_at(8, 45)), FakeHistory(_breakout())
    broker = FakeOptionBroker()

    run_options_day(FakeStocks(clock, history), FakeOptions(clock, history), broker, NOISE_QQQ_0DTE,
                    now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    call = Contract("QQQ", DAY, "call", 103.0).symbol
    n = _expected_contracts()
    assert broker.tickets == [(OptionOrder(call, n),), (OptionOrder(call, -n),)]
    records = [json.loads(line) for line in (tmp_path / "runs" / "options" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    assert records[0]["time"] == _at(10, 0).isoformat() and records[0]["tickets"][0]["order_id"] == "order-1"
    assert any(r["time"] == _at(15, 40).isoformat() and r["tickets"] for r in records)  # the expiry exit
    assert broker.held == {}


def test_live_day_does_nothing_on_a_holiday(tmp_path: Path) -> None:
    clock, history = Clock(datetime.combine(date(2025, 6, 7), time(8, 45), EASTERN)), FakeHistory(_breakout())
    broker = FakeOptionBroker()
    run_options_day(FakeStocks(clock, history), FakeOptions(clock, history), broker, NOISE_QQQ_0DTE, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)
    assert broker.tickets == []


# --- broker ---

class FakeClient:
    def __init__(self) -> None:
        self.orders: list[Any] = []
        self.cancelled: list[str] = []

    def submit_order(self, request: Any) -> SimpleNamespace:
        self.orders.append(request)
        return SimpleNamespace(id=f"id-{len(self.orders)}")

    def get_all_positions(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(symbol="AAPL", qty="5", asset_class=SimpleNamespace(value="us_equity")),
                SimpleNamespace(symbol="QQQ250604C00103000", qty="-2", asset_class=SimpleNamespace(value="us_option"))]

    def get_orders(self, request: Any) -> list[SimpleNamespace]:
        return [SimpleNamespace(id="stock", asset_class="us_equity"), SimpleNamespace(id="option", asset_class="us_option"),
                SimpleNamespace(id="spread", asset_class=None, order_class=SimpleNamespace(value="mleg"))]

    def cancel_order_by_id(self, order_id: str) -> None:
        self.cancelled.append(order_id)


def test_options_broker_sends_single_and_multi_leg_orders_and_keeps_to_option_positions() -> None:
    client = FakeClient()
    broker = AlpacaOptionsBroker(client)

    broker.submit((OptionOrder("QQQ250604C00103000", 3),))
    broker.submit((OptionOrder("QQQ250604C00103000", 2), OptionOrder("QQQ250604C00105000", -2)), limit_price=0.85)

    single, spread = client.orders
    assert (single.symbol, single.qty, single.side.value) == ("QQQ250604C00103000", 3, "buy")
    assert spread.order_class.value == "mleg" and spread.qty == 2 and spread.limit_price == 0.85
    assert [(leg.symbol, leg.ratio_qty, leg.side.value) for leg in spread.legs] == [("QQQ250604C00103000", 1, "buy"), ("QQQ250604C00105000", 1, "sell")]
    assert broker.positions() == {"QQQ250604C00103000": -2}
    assert AlpacaBroker(client).positions() == {"AAPL": 5.0}  # the stock side never sees options

    broker.cancel_all()
    AlpacaBroker(client).cancel_all()
    assert client.cancelled == ["option", "spread", "stock"]  # each side cancels only its own orders
