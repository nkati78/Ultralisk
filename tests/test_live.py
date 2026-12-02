"""The unattended live day, run on dummy data with a simulated clock and a fake broker."""

from datetime import date, datetime, time

import pytest

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.dummy import DummyDataProvider
from ultralisk.execution.alpaca import AccountSummary
from ultralisk.live import decision_times, run_trading_day

DAY = date(2025, 6, 4)  # a Wednesday


def _at(hour: int, minute: int, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), EASTERN)


class FakeLiveProvider(DummyDataProvider):
    """Dummy data plus market hours and live prices (yesterday's close for everything)."""

    def __init__(self, closed: set[date] | None = None) -> None:
        super().__init__()
        self.closed = closed or set()

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return None if day in self.closed else (_at(9, 30, day), _at(16, 0, day))

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]:
        known = self.prices([s for s in security_ids if s.startswith("SEC")], DAY, 1)
        return {sid: known[sid][-1] if sid in known else 50.0 for sid in security_ids}


class FakeBroker:
    """Fills every order instantly, like a market order in a liquid stock."""

    def __init__(self, cash: float = 10_000.0, shares: dict[str, float] | None = None, reject: set[str] | None = None) -> None:
        self.cash = cash
        self.shares = dict(shares or {})
        self.reject = reject or set()
        self.orders: list[tuple[str, float]] = []
        self.cancels = 0
        self.provider = FakeLiveProvider()

    def account(self) -> AccountSummary:
        prices = self.provider.latest_prices(list(self.shares))
        equity = self.cash + sum(q * prices[s] for s, q in self.shares.items())
        return AccountSummary(equity=equity, cash=self.cash, buying_power=2 * equity, pattern_day_trader=False)

    def positions(self) -> dict[str, float]:
        return dict(self.shares)

    def submit(self, security_id: str, quantity: float) -> str:
        if security_id in self.reject:
            raise RuntimeError("asset not fractionable")
        assert quantity > 0 or -quantity <= self.shares.get(security_id, 0.0) + 1e-9, "sold more than held"
        self.orders.append((security_id, quantity))
        price = self.provider.latest_prices([security_id])[security_id]
        self.cash -= quantity * price
        self.shares[security_id] = self.shares.get(security_id, 0.0) + quantity
        if abs(self.shares[security_id]) < 1e-9:
            del self.shares[security_id]
        return f"order-{len(self.orders)}"

    def cancel_all(self) -> None:
        self.cancels += 1


class Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start
        self.waits: list[datetime] = []

    def now(self) -> datetime:
        return self.current

    def sleep_until(self, at: datetime) -> None:
        self.waits.append(at)
        self.current = max(self.current, at)


def test_decision_times_stop_five_minutes_before_an_early_close() -> None:
    times = decision_times(_at(9, 30), _at(13, 0))

    assert times[0] == _at(9, 35) and times[-1] == _at(12, 55)
    assert len(times) == 41


def test_holiday_does_nothing() -> None:
    broker = FakeBroker()

    run_trading_day(FakeLiveProvider(closed={DAY}), broker, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None)

    assert broker.orders == [] and broker.cancels == 0


def test_a_day_trades_long_only_sells_first_and_exits_names_outside_the_universe() -> None:
    broker = FakeBroker(cash=5_000.0, shares={"GONE": 100.0})  # $5k held in a name not in the universe
    clock = Clock(_at(8, 45))

    run_trading_day(FakeLiveProvider(), broker, now=clock.now, sleep_until=clock.sleep_until)

    assert broker.orders[0] == ("GONE", -100.0)  # sells come first, and the exit sells exactly the holding
    assert "GONE" not in broker.shares
    assert all(q > 0 for q in broker.shares.values())
    assert 0 < len(broker.shares) <= 10
    assert broker.cancels == len(decision_times(_at(9, 30), _at(16, 0))) + 1  # every decision, plus the close
    assert clock.waits[0] == _at(9, 35) and clock.waits[-1] == _at(16, 0)


def test_a_rejected_order_does_not_stop_the_day() -> None:
    first = FakeBroker()
    run_trading_day(FakeLiveProvider(), first, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None)
    rejected = first.orders[0][0]

    broker = FakeBroker(reject={rejected})
    run_trading_day(FakeLiveProvider(), broker, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None)

    assert broker.shares and rejected not in broker.shares


def test_a_late_start_skips_missed_decisions() -> None:
    clock = Clock(_at(14, 2))

    run_trading_day(FakeLiveProvider(), FakeBroker(), now=clock.now, sleep_until=clock.sleep_until)

    assert clock.waits[0] == _at(14, 5)


def test_dry_run_sends_and_cancels_nothing() -> None:
    broker = FakeBroker()

    run_trading_day(FakeLiveProvider(), broker, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, dry_run=True)

    assert broker.orders == [] and broker.cancels == 0
