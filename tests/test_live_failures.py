"""What a live noise day does when a request, an order or the run itself fails."""

import json
import logging
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from tests.test_noise import DAY, DAYS, Clock, FakeNoiseProvider, FakeShortBroker, _at, _quiet, _trend
from ultralisk import live
from ultralisk.execution import transport
from ultralisk.execution.alpaca import OrderRecord
from ultralisk.live import run_noise_day, run_until_done
from ultralisk.strategies import NOISE_QQQ, NOISE_QQQ_OVERNIGHT

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

HOLD = replace(NOISE_QQQ_OVERNIGHT, overnight_exit=time(7))


class Day:
    """One simulated day: pauses move the clock, and the broker keeps a record of its fills."""

    def __init__(self, today: list[list[float] | None], held: float = 0.0, start: datetime = _at(6, 45)) -> None:
        self.clock = Clock(start)
        self.provider = FakeNoiseProvider(today, self.clock)
        self.broker = FakeShortBroker(self.provider, cash=5_000.0 if held else 10_000.0, fractional=False)
        self.broker.quote = 99.0
        self.history: list[OrderRecord] = []
        if held:
            self.broker.shares["QQQ"] = held
        fill = self.broker.submit

        def submit(symbol: str, quantity: float, allow_short: bool = False) -> str:
            order_id = fill(symbol, quantity, allow_short)
            at = self.clock.now().isoformat()
            self.history.append(OrderRecord(order_id, symbol, "buy" if quantity > 0 else "sell", abs(quantity), abs(quantity), 100.0, "FILLED", at, at))
            return order_id

        self.broker.submit = submit  # type: ignore[method-assign]
        self.broker.order_history = lambda after: [o for o in self.history if datetime.fromisoformat(o.submitted_at) >= after]  # type: ignore[method-assign]

    def pause(self, seconds: float) -> None:
        self.clock.current += timedelta(seconds=seconds)

    def run(self, tmp_path: Path, strategy: Any = HOLD, **kwargs: Any) -> list[dict[str, Any]]:
        run_noise_day(self.provider, self.broker, strategy, now=self.clock.now, sleep_until=self.clock.sleep_until,
                      data_dir=tmp_path, pause=self.pause, **kwargs)
        path = tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def held(self) -> float:
        return self.broker.shares.get("QQQ", 0.0)


def failing(real: Callable[..., Any], when: Callable[[], bool]) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        if when():
            raise OSError("connection reset")
        return real(*args, **kwargs)
    return call


def test_a_failed_read_is_tried_again_and_the_day_goes_on(tmp_path: Path) -> None:
    day = Day(_trend(100.0, 97.0, 20))
    day.broker.account = failing(day.broker.account, lambda: day.clock.now() == _at(11, 0))  # type: ignore[method-assign]
    records = day.run(tmp_path, NOISE_QQQ)
    assert day.held == 0 and len(day.broker.orders) == 2  # short at 10:00, covered at 15:59
    assert sum("new_side" in r for r in records) == 12  # no check lost


def test_a_check_that_keeps_failing_is_skipped_not_the_day(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    day = Day(_trend(100.0, 97.0, 20))
    day.broker.account = failing(day.broker.account, lambda: _at(11, 0) <= day.clock.now() < _at(11, 20))  # type: ignore[method-assign]
    records = day.run(tmp_path, NOISE_QQQ)
    assert day.held == 0
    assert sum("new_side" in r for r in records) == 11
    assert [r.levelno for r in caplog.records if "11:00 check failed" in r.message] == [logging.WARNING, logging.WARNING, logging.ERROR]


def test_the_hold_is_sold_even_when_the_bands_cannot_be_computed(tmp_path: Path) -> None:
    day = Day(_quiet(100.0, 0.1), held=50.0)
    real = day.provider.minute_rows
    day.provider.minute_rows = lambda s, d, until=None, live=False: [None] * 390 if d == DAYS[-3] else real(s, d, until, live)  # type: ignore[method-assign]
    records = day.run(tmp_path)
    assert day.broker.limits == [("QQQ", -50.0, 98.5, True)]
    assert records[0]["premarket_sale"]
    assert day.held == 99  # and tonight's hold is still bought


def test_bands_that_come_back_later_are_used(tmp_path: Path) -> None:
    day = Day(_trend(100.0, 103.0, 20))
    day.provider.trading_days = failing(day.provider.trading_days, lambda: day.clock.now() < _at(9, 0))  # type: ignore[method-assign]
    records = day.run(tmp_path, NOISE_QQQ)
    assert records[0]["new_side"] == 1


def test_a_rejected_closing_order_is_sent_again(tmp_path: Path) -> None:
    day = Day(_trend(100.0, 97.0, 20))
    real, failed = day.broker.submit, []

    def submit(symbol: str, quantity: float, allow_short: bool = False) -> str:
        if day.clock.now() >= _at(15, 59) and not failed:
            failed.append(quantity)
            raise RuntimeError("order rejected")
        return real(symbol, quantity, allow_short)

    day.broker.submit = submit  # type: ignore[method-assign]
    day.run(tmp_path, NOISE_QQQ)
    assert failed and day.held == 0 and day.clock.now() == _at(16, 0)


def test_a_closing_order_that_filled_but_lost_its_reply_is_not_sent_twice(tmp_path: Path) -> None:
    day = Day(_quiet(100.0, 0.1))
    real = day.broker.submit

    def submit(symbol: str, quantity: float, allow_short: bool = False) -> str:
        real(symbol, quantity, allow_short)
        raise OSError("timed out")

    day.broker.submit = submit  # type: ignore[method-assign]
    day.run(tmp_path)
    assert day.broker.orders == [("QQQ", 99)] and day.held == 99


def test_a_position_that_lags_its_fill_never_gets_a_second_order(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    day = Day(_quiet(100.0, 0.1))
    day.broker.positions = lambda: {}  # type: ignore[method-assign]  # never catches up
    day.run(tmp_path)
    assert day.broker.orders == [("QQQ", 99)]
    assert any(r.levelno == logging.ERROR and "not confirmed" in r.message for r in caplog.records)


def test_a_start_after_the_close_sends_nothing(tmp_path: Path) -> None:
    day = Day(_quiet(100.0, 0.1), start=_at(18, 0))
    assert day.run(tmp_path) == [] and day.broker.orders == []


def test_no_hold_day_ends_flat_for_the_main_run_only(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "stocks" / "no_hold.txt"
    path.parent.mkdir(parents=True)
    path.write_text(f"{DAY}\n")
    for minutes in (_quiet(), _trend(100.0, 97.0, 20), _trend(100.0, 103.0, 20)):  # flat, short and long into the close
        day = Day(minutes)
        day.run(tmp_path)
        assert day.held == 0
    tagged = Day(_quiet())
    tagged.run(tmp_path, record_tag="schwab1", max_shares=1)
    assert tagged.held == 1
    path.write_text("2020-01-01\nalways\n")
    always = Day(_quiet())
    always.run(tmp_path)
    assert always.held == 0
    path.write_text("2020-01-01\n")
    other = Day(_quiet())
    other.run(tmp_path)
    assert other.held > 1


def test_max_shares_caps_day_trades_and_the_hold(tmp_path: Path) -> None:
    short = Day(_trend(100.0, 97.0, 20), held=1.0)
    short.run(tmp_path, max_shares=1)
    assert short.broker.limits == [("QQQ", -1.0, 98.5, True)]
    assert short.broker.orders == [("QQQ", -1), ("QQQ", 1), ("QQQ", 1)] and short.held == 1  # short 1, cover, hold 1


def test_max_hold_shares_caps_the_hold_and_not_day_trades(tmp_path: Path) -> None:
    for name, minutes in (("flat", _quiet()), ("short", _trend(100.0, 97.0, 20)), ("long", _trend(100.0, 103.0, 20))):
        day = Day(minutes)
        lines = day.run(tmp_path / name, max_hold_shares=1)
        assert day.held == 1
        day_trades = [abs(o["quantity"]) for line in lines if "upper" in line for o in line["orders"]]
        assert (not day_trades) if name == "flat" else day_trades[0] > 50
    day = Day(_quiet(), held=1.0)  # the next morning: the one share is sold before the open
    day.run(tmp_path / "next", max_hold_shares=1)
    assert [(o.side, o.quantity) for o in day.history][-1] == ("buy", 1.0)


def test_the_day_is_started_again_after_an_error_until_the_close() -> None:
    clock = Clock(_at(11, 0))
    outcomes: list[Exception | int] = [RuntimeError("down"), RuntimeError("down"), 0]

    def day() -> int:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def pause(seconds: float) -> None:
        clock.current += timedelta(seconds=seconds)

    assert run_until_done(day, clock.now, pause) == 0 and clock.now() == _at(11, 3)

    def down() -> int:
        raise RuntimeError("down")

    assert run_until_done(down, clock.now, pause) == 1
    assert _at(15, 50) < clock.now() < _at(16, 0)


class Reply(BytesIO):
    headers = Message()


def replies(monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]) -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x", code, "", Message(), BytesIO(b"message"))


def test_reads_are_retried_and_orders_never(monkeypatch: pytest.MonkeyPatch) -> None:
    request, waits = urllib.request.Request("http://x"), []
    replies(monkeypatch, [urllib.error.URLError("reset"), http_error(503), Reply(b"ok")])
    assert transport.send(request, "read", retry=True, pause=waits.append)[0] == b"ok"
    assert waits == [1.0, 2.0]

    left = [TimeoutError(), Reply(b"ok")]
    replies(monkeypatch, left)
    with pytest.raises(TimeoutError):
        transport.send(request, "order", retry=False, pause=waits.append)
    assert len(left) == 1  # sent once

    replies(monkeypatch, [http_error(400)])
    with pytest.raises(RuntimeError, match="400 message"):
        transport.send(request, "read", retry=True, pause=waits.append)


def test_alert_lines_name_the_run_and_the_error() -> None:
    try:
        raise RuntimeError("503\nservice unavailable")
    except RuntimeError:
        record = logging.LogRecord("x", logging.ERROR, "", 0, "%s failed", ("11:00 check",), sys.exc_info())
    line = live._AlertFormatter("tradestation").format(record)
    assert line.endswith("[tradestation] 11:00 check failed: 503 service unavailable")


def test_alert_popup_shows_each_error_once_a_day() -> None:
    from alert_popup import new_alerts, should_run

    a, b = "2026-12-28 10:00:03,123 [x] first", "2026-12-28 10:05:03,123 [x] first"
    state: dict[str, Any] = {}
    assert new_alerts(a, state, "2026-12-28") == [a]
    assert new_alerts(f"{a}\n{b}", state, "2026-12-28") == []
    assert new_alerts(f"{a}\n{b}\n{b}", state, "2026-12-29") == [b]
    hours = (_at(9, 30), _at(16, 0))
    assert should_run(_at(7, 0), hours) and not should_run(_at(6, 50), hours) and not should_run(_at(16, 0), hours) and not should_run(_at(12, 0), None)


def test_the_data_top_up_starts_at_the_first_gap() -> None:
    from update_market_data import first_missing

    days = [date(2026, 1, d) for d in (5, 6, 7, 8)]
    assert first_missing(days, {days[0], days[2]}) == days[1]
    assert first_missing(days, set(days)) is None
