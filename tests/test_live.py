"""The unattended live day, run on dummy data with a simulated clock and a fake broker."""

import json
from datetime import date, datetime, time
from pathlib import Path

import pytest

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.dummy import DummyDataProvider
from ultralisk.execution.alpaca import AccountSummary, OrderRecord
from ultralisk.live import decision_times, run_trading_day
from ultralisk.strategies import REBOUND

SLIPPAGE = 0.0001  # the fake broker fills 1 bp worse than the last price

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
        self.records: list[OrderRecord] = []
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
        price = self.provider.latest_prices([security_id])[security_id] * (1 + SLIPPAGE * (1 if quantity > 0 else -1))
        self.records.append(OrderRecord(
            id=f"order-{len(self.orders)}", symbol=security_id, side="buy" if quantity > 0 else "sell",
            quantity=abs(quantity), filled_quantity=abs(quantity), fill_price=price, status="filled",
            submitted_at="", filled_at="",
        ))
        self.cash -= quantity * price
        self.shares[security_id] = self.shares.get(security_id, 0.0) + quantity
        if abs(self.shares[security_id]) < 1e-9:
            del self.shares[security_id]
        return f"order-{len(self.orders)}"

    def cancel_all(self) -> None:
        self.cancels += 1

    def order_history(self, after: datetime) -> list[OrderRecord]:
        return list(self.records)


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


def test_holiday_does_nothing(tmp_path: Path) -> None:
    broker = FakeBroker()

    run_trading_day(FakeLiveProvider(closed={DAY}), broker, REBOUND, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, data_dir=tmp_path)

    assert broker.orders == [] and broker.cancels == 0
    assert not (tmp_path / "runs" / "stocks" / "decisions").exists()


def test_a_day_trades_long_only_sells_first_and_exits_names_outside_the_universe(tmp_path: Path) -> None:
    broker = FakeBroker(cash=5_000.0, shares={"GONE": 100.0})  # $5k held in a name not in the universe
    clock = Clock(_at(8, 45))

    run_trading_day(FakeLiveProvider(), broker, REBOUND, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    assert broker.orders[0] == ("GONE", -100.0)  # sells come first, and the exit sells exactly the holding
    assert "GONE" not in broker.shares
    assert all(q > 0 for q in broker.shares.values())
    assert 0 < len(broker.shares) <= 10
    assert broker.cancels == len(decision_times(_at(9, 30), _at(16, 0))) + 1  # every decision, plus the close
    assert clock.waits[0] == _at(9, 35) and clock.waits[-1] == _at(16, 0)


def test_every_decision_is_journaled_with_its_inputs_and_orders(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))

    run_trading_day(FakeLiveProvider(), FakeBroker(), REBOUND, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    records = [json.loads(line) for line in (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    close = records.pop()  # the day's last line: equity and positions after the close
    assert close["close"] and close["equity"] > 0 and not close["dry_run"]
    assert len(records) == len(decision_times(_at(9, 30), _at(16, 0)))
    first = records[0]
    assert first["time"] == _at(9, 35).isoformat() and first["equity"] == 10_000.0 and first["shares"] == {}
    assert set(first["targets"]) <= set(first["scores"]) <= set(first["prices"])
    assert first["orders"] and all(o["quantity"] > 0 and o["order_id"] for o in first["orders"])  # empty book: all buys


def test_fills_are_reconciled_against_decision_prices_at_the_close(tmp_path: Path) -> None:
    broker = FakeBroker()

    run_trading_day(FakeLiveProvider(), broker, REBOUND, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, data_dir=tmp_path)

    fills = json.loads((tmp_path / "runs" / "stocks" / "fills" / f"{DAY}.json").read_text())
    assert [f["id"] for f in fills] == [r.id for r in broker.records]
    assert all(f["slippage_bps"] == pytest.approx(1.0) for f in fills)  # 1 bp worse on buys and sells alike


def test_a_rejected_order_does_not_stop_the_day(tmp_path: Path) -> None:
    first = FakeBroker()
    run_trading_day(FakeLiveProvider(), first, REBOUND, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, data_dir=tmp_path / "1")
    rejected = first.orders[0][0]

    broker = FakeBroker(reject={rejected})
    run_trading_day(FakeLiveProvider(), broker, REBOUND, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, data_dir=tmp_path / "2")

    assert broker.shares and rejected not in broker.shares
    journaled = json.loads((tmp_path / "2" / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()[0])
    assert any(o["symbol"] == rejected and o["order_id"] is None and o["error"] for o in journaled["orders"])


def test_a_late_start_skips_missed_decisions(tmp_path: Path) -> None:
    clock = Clock(_at(14, 2))

    run_trading_day(FakeLiveProvider(), FakeBroker(), REBOUND, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    assert clock.waits[0] == _at(14, 5)


def test_dry_run_sends_and_cancels_nothing_but_still_journals(tmp_path: Path) -> None:
    broker = FakeBroker()

    run_trading_day(FakeLiveProvider(), broker, REBOUND, now=Clock(_at(8, 45)).now, sleep_until=lambda at: None, dry_run=True, data_dir=tmp_path)

    assert broker.orders == [] and broker.cancels == 0
    assert (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").exists()
    assert not (tmp_path / "runs" / "stocks" / "fills").exists()