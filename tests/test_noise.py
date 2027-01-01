"""Noise-boundary momentum: the shared rule, the 1-minute backtest, and the live day."""

import json
import math
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from ultralisk.backtest.fees import TieredShareFee
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca import EASTERN
from ultralisk.execution.alpaca import AccountSummary, OrderRecord
from ultralisk.live import run_noise_day
from ultralisk.pipeline import noise
from dataclasses import replace

from ultralisk.strategies import NOISE_QQQ, NOISE_QQQ_OVERNIGHT

DAY = date(2025, 6, 4)  # a Wednesday
DAYS = [DAY - timedelta(days=n) for n in range(40, -1, -1) if (DAY - timedelta(days=n)).weekday() < 5]



def _long(shares: float) -> float:
    """A long position's size: fractional shares, rounded down to 6 decimals."""
    return math.floor(shares * 1e6) / 1e6

def _quiet(open_: float = 100.0, drift: float = 0.5, n: int = 390) -> list[list[float] | None]:
    """A day drifting steadily from `open_` to `open_ + drift`, 1,000 shares a minute."""
    return [[p, p, p, p, 1000.0] for p in (open_ + drift * k / (n - 1) for k in range(n))]


def _trend(open_: float, to: float, by: int, n: int = 390) -> list[list[float] | None]:
    """Rises from `open_` to `to` over the first `by` minutes, then stays."""
    return [[p, p, p, p, 1000.0] for p in (open_ + (to - open_) * min(k, by) / by for k in range(n))]


def _at(hour: int, minute: int, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), EASTERN)


# --- the rule ---

def test_decide_enters_above_the_upper_band_and_exits_inside_band_or_vwap() -> None:
    assert noise.decide(0, 101.0, 100.5, 99.5, 100.0, True) == 1
    assert noise.decide(0, 99.0, 100.5, 99.5, 100.0, True) == -1
    assert noise.decide(0, 99.0, 100.5, 99.5, 100.0, False) == 0  # long only: no short
    assert noise.decide(1, 100.4, 100.5, 99.5, 101.0, True) == 0  # back inside the band: exit
    assert noise.decide(1, 100.8, 100.5, 99.5, 101.0, True) == 1  # below VWAP exits, but above the band re-enters: no trade
    assert noise.decide(1, 101.2, 100.5, 99.5, 101.0, True) == 1
    assert noise.decide(1, 99.0, 100.5, 99.5, 100.0, True) == -1  # long to short in one check
    assert noise.decide(-1, 99.7, 100.5, 99.5, 99.0, True) == 0


def test_checks_every_30_minutes_from_10_to_15_30_and_on_early_closes_to_12_30() -> None:
    full = noise.check_minutes(390, 30)
    assert full[0] == 29 and full[-1] == 359 and len(full) == 12  # decisions at 10:00 ... 15:30
    assert noise.check_minutes(210, 30)[-1] == 179  # 12:30 on a 13:00 close


def test_premarket_levels_average_moves_from_the_open_and_size_by_volatility() -> None:
    history = [noise.Session.from_rows(_quiet(100.0 + i, 0.5)) for i in range(15)]
    levels = noise.premarket_levels(NOISE_QQQ, [s for s in history if s])

    assert levels.sigma[0] == 0.0
    assert levels.sigma[389] == pytest.approx(sum(0.5 / (101.0 + i) for i in range(14)) / 14)
    assert levels.prev_close == 114.5
    assert levels.size == 1.0  # ~1% daily moves: 2% / vol is above the no-leverage cap
    upper, lower = noise.bands(levels, 115.0, 389)
    assert upper == pytest.approx(115.0 * (1 + levels.sigma[389])) and lower == pytest.approx(114.5 * (1 - levels.sigma[389]))


def test_session_carries_closes_over_minutes_without_trades() -> None:
    session = noise.Session.from_rows([None, [10.0, 10.0, 10.0, 10.5, 1.0], None, [11.0, 11.0, 11.0, 11.0, 1.0]])
    assert session is not None and session.open == 10.0 and session.closes == [10.0, 10.5, 10.5, 11.0]
    assert noise.vwap([None, [9.0, 12.0, 9.0, 9.0, 2.0], [10.0, 10.0, 10.0, 10.0, 1.0]]) == pytest.approx(10.0)


# --- backtest ---

class FakeMinuteHistory:
    def __init__(self, today: list[list[float] | None]) -> None:
        self.rows = {d: _quiet(100.0) for d in DAYS[:-1]} | {DAYS[-1]: today}
        self.other: dict[str, dict[date, list[list[float] | None]]] = {}  # other symbols' rows

    def trading_days(self, start: date, end: date) -> list[date]:
        return [d for d in DAYS if start <= d <= end]

    def previous_trading_day(self, day: date) -> date:
        return DAYS[DAYS.index(day) - 1]

    def prices(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {s: [100.0] * lookback for s in security_ids}

    def spreads(self, security_ids: list[str], as_of: date, lookback: int) -> dict[str, list[float]]:
        return {s: [2.0] * lookback for s in security_ids}

    def minute_rows(self, symbol: str, day: date) -> list[list[float] | None] | None:
        return self.other.get(symbol, self.rows).get(day)


def test_backtest_goes_long_on_a_breakout_and_flattens_at_the_close() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    result = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, initial_cash=10_000.0)  # a quiet day, then the breakout

    shares = _long(10_000.0 / 103.0)  # bought at 10:00's first trade
    cost = 2 * shares * 103.0 * 1.0 / 10_000  # half the 2 bps spread each way
    assert result.daily[-1].fills == 2
    assert result.daily[-1].nav == pytest.approx(10_000.0 - cost)  # flat price after the entry: only costs


def test_backtest_skips_day_trades_on_a_flat_day() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    result = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, study=StudyHooks(day_mode=lambda day: "flat"))
    assert result.daily[-1].fills == 0 and result.daily[-1].nav == 10_000.0


def test_backtest_takes_a_custom_check_schedule() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    result = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, study=StudyHooks(checks=lambda n: []))
    assert result.daily[-1].fills == 0


def test_backtest_sizes_a_day_position_by_the_gap() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    result = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, study=StudyHooks(entry_scale=lambda gap, side: 0.5))
    shares = _long(5_000.0 / 103.0)
    assert result.daily[-1].nav == pytest.approx(10_000.0 - 2 * shares * 103.0 * 1e-4)


def test_backtest_skips_the_hold_after_a_day_held_long_when_told() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    result = run_noise_backtest(provider, NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY, study=StudyHooks(close_scale=lambda side: 0.0 if side > 0 else 1.0))
    assert result.daily[-1].net_exposure == 0.0


def test_backtest_exit_buffer_keeps_a_long_that_dips_just_below_the_band() -> None:
    today = _trend(100.0, 101.0, 20)
    today[50:60] = [[100.56] * 4 + [1000.0]] * 10  # at 10:30 below the upper band (~100.576), above the buffered one (~100.538)
    plain = run_noise_backtest(FakeMinuteHistory(today), NOISE_QQQ, DAYS[-2], DAY)
    buffered = run_noise_backtest(FakeMinuteHistory(today), NOISE_QQQ, DAYS[-2], DAY, study=StudyHooks(exit_buffer=0.5))
    assert plain.daily[-1].fills == 4  # out at 10:30, back in at 11:00, flat at the close
    assert buffered.daily[-1].fills == 2  # held through the dip


def test_backtest_band_scale_widens_the_bands() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    assert run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY).daily[-1].fills == 2
    assert run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, study=StudyHooks(band_scale=100.0)).daily[-1].fills == 0  # 3% isn't beyond 100x the noise


def test_backtest_stays_flat_on_a_quiet_day() -> None:
    result = run_noise_backtest(FakeMinuteHistory(_quiet(100.0, 0.1)), NOISE_QQQ, DAYS[-2], DAY)
    assert result.daily[-1].fills == 0 and result.daily[-1].nav == 10_000.0


def test_backtest_holds_overnight_from_the_close_and_sells_at_the_open() -> None:
    result = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY)  # gaps up 0.5 overnight

    first, second = result.daily
    held = _long(10_000.0 / 100.5)  # bought at the first trade of the last minute (100.5), no intraday trade
    cash = 10_000.0 - held * 100.5 * (1 + 1e-4)
    assert first.fills == 1 and first.nav == pytest.approx(cash + held * 100.5)
    cash += held * 101.0 * (1 - 1e-4)  # sold at the next open
    again = _long(cash / 101.1)
    cash -= again * 101.1 * (1 + 1e-4)
    assert second.fills == 2 and second.nav == pytest.approx(cash + again * 101.1)
    assert second.net_exposure == pytest.approx(again * 101.1 / second.nav)


def test_backtest_scales_each_nights_hold() -> None:
    result = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY,
                                study=StudyHooks(overnight_scale=lambda day: 0.5))

    first = result.daily[0]
    held = _long(5_000.0 / 100.5)  # half of equity, bought at the last minute's first trade
    assert first.nav == pytest.approx(10_000.0 - held * 100.5 * 1e-4)
    assert first.net_exposure == pytest.approx(held * 100.5 / first.nav)


def test_backtest_sells_the_hold_pre_market_at_the_exit_time() -> None:
    strategy = replace(NOISE_QQQ_OVERNIGHT, overnight_exit=time(7))
    asked: list[tuple[str, date, time]] = []

    def sale(symbol: str, day: date, at: time) -> tuple[float, float] | None:
        asked.append((symbol, day, at))
        return (100.8, 3.0)  # 07:00 price, 3 bps half-spread

    result = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), strategy, DAYS[-2], DAY, premarket_sale=sale)

    held = _long(10_000.0 / 100.5)
    cash = 10_000.0 - held * 100.5 * (1 + 1e-4)
    cash += held * 100.8 * (1 - 3e-4)  # sold at 07:00, not at the 101.0 open
    again = _long(cash / 101.1)
    cash -= again * 101.1 * (1 + 1e-4)
    assert asked == [("QQQ", DAY, time(7))]
    assert result.daily[-1].nav == pytest.approx(cash + again * 101.1)


def test_backtest_sells_at_the_open_when_nothing_trades_pre_market() -> None:
    strategy = replace(NOISE_QQQ_OVERNIGHT, overnight_exit=time(7))
    plain = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY)
    result = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), strategy, DAYS[-2], DAY, premarket_sale=lambda *a: None)
    assert result.daily[-1].nav == pytest.approx(plain.daily[-1].nav)


def test_backtest_charges_interest_on_overnight_borrowing() -> None:
    strategy = replace(NOISE_QQQ_OVERNIGHT, overnight=2.0)
    result = run_noise_backtest(FakeMinuteHistory(_quiet(101.0, 0.1)), strategy, DAYS[-2], DAY, margin_rate=0.36)

    first, second = result.daily
    held = _long(20_000.0 / 100.5)
    cash = 10_000.0 - held * 100.5 * (1 + 1e-4)  # about -10,000: borrowed
    cash *= 1 + 0.36 * 1 / 360  # one night's interest
    cash += held * 101.0 * (1 - 1e-4)
    again = _long(2 * cash / 101.1)
    cash -= again * 101.1 * (1 + 1e-4)
    assert second.nav == pytest.approx(cash + again * 101.1)


def test_backtest_decides_on_the_signal_fund_and_trades_another() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))  # QQQ breaks out
    provider.other["TQQQ"] = {d: _quiet(50.0, 0.0) for d in DAYS}  # TQQQ never moves: alone it would never trade
    strategy = replace(NOISE_QQQ, trade_symbol="TQQQ")
    result = run_noise_backtest(provider, strategy, DAYS[-2], DAY, initial_cash=10_000.0)

    shares = _long(10_000.0 / 50.0)  # sized and filled at TQQQ's price
    assert result.daily[-1].fills == 2
    assert result.daily[-1].nav == pytest.approx(10_000.0 - 2 * shares * 50.0 * 1.0 / 10_000)


# --- live ---

class FakeNoiseProvider(FakeMinuteHistory):
    """Live view of `today`: bars up to `until`, last trade = the latest bar's close."""

    def __init__(self, today: list[list[float] | None], clock: "Clock") -> None:
        super().__init__(today)
        self.clock = clock
        self.scale: dict[str, float] = {}  # another fund's price as a multiple of the signal fund's

    def market_hours(self, day: date) -> tuple[datetime, datetime] | None:
        return (_at(9, 30, day), _at(16, 0, day)) if day in DAYS else None

    def minute_rows(self, symbol: str, day: date, until: datetime | None = None, live: bool = False) -> list[list[float] | None] | None:
        rows = self.rows.get(day)
        if rows is None or until is None:
            return rows
        return rows[:int((until - _at(9, 30, day)).total_seconds() // 60)]

    def latest_prices(self, security_ids: list[str]) -> dict[str, float]:
        k = min(max(int((self.clock.now() - _at(9, 30)).total_seconds() // 60) - 1, 0), 389)
        row = self.rows[DAY][k]
        return {s: row[3] * self.scale.get(s, 1.0) for s in security_ids} if row else {}


class Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def sleep_until(self, at: datetime) -> None:
        self.current = max(self.current, at)


class FakeShortBroker:
    def __init__(self, provider: FakeNoiseProvider, cash: float = 10_000.0, fractional: bool = True) -> None:
        self.quote: float | None = None  # the pre-market bid
        self.fills_limits = True
        self.limits: list[tuple[str, float, float, bool]] = []
        self.provider = provider
        self.fractional = fractional
        self.cash = cash
        self.shares: dict[str, float] = {"AAPL": 5.0}  # another strategy's holding: left alone
        self.orders: list[tuple[str, float]] = []

    def account(self) -> AccountSummary:
        prices = self.provider.latest_prices(["QQQ", "TQQQ"])
        equity = self.cash + sum(self.shares.get(s, 0.0) * prices.get(s, 100.0) for s in ("QQQ", "TQQQ"))
        return AccountSummary(equity=equity, cash=self.cash, buying_power=4 * equity, pattern_day_trader=False)

    def positions(self) -> dict[str, float]:
        return dict(self.shares)

    def submit(self, security_id: str, quantity: float, allow_short: bool = False) -> str:
        held = self.shares.get(security_id, 0.0)
        assert allow_short and held * (held + quantity) >= 0, "an order crossed zero"
        price = self.provider.latest_prices([security_id])[security_id]
        self.orders.append((security_id, quantity))
        self.cash -= quantity * price
        self.shares[security_id] = held + quantity
        if not self.shares[security_id]:
            del self.shares[security_id]
        return f"order-{len(self.orders)}"

    def submit_limit(self, security_id: str, quantity: float, limit_price: float, extended_hours: bool = False) -> str:
        self.limits.append((security_id, quantity, limit_price, extended_hours))
        if self.fills_limits:
            self.cash -= quantity * (self.quote or 0.0)
            self.shares[security_id] = self.shares.get(security_id, 0.0) + quantity
            if not self.shares[security_id]:
                del self.shares[security_id]
        return f"limit-{len(self.limits)}"

    def bid(self, security_id: str) -> float | None:
        return self.quote

    def cancel_all(self) -> None:
        pass

    def order_history(self, after: datetime) -> list[OrderRecord]:
        self.history_after = after
        return []


def test_live_day_buys_the_breakout_flattens_before_the_close_and_journals_each_check(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)
    broker = FakeShortBroker(provider)

    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    shares = _long(10_000.0 / 103.0)
    assert broker.orders == [("QQQ", shares), ("QQQ", -shares)]
    assert broker.shares == {"AAPL": 5.0}
    records = [json.loads(line) for line in (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    assert records.pop()["positions"] == {"AAPL": 5.0}  # the close line
    assert len(records) == 13 and records[0]["time"] == _at(10, 0).isoformat() and records[0]["new_side"] == 1
    assert records[-1]["flatten"] and records[-1]["time"] == _at(15, 59).isoformat()


def test_live_checks_start_early_on_their_own_bands(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)
    broker = FakeShortBroker(provider)
    sent: list[datetime] = []
    fill = broker.submit
    broker.submit = lambda *args, **kwargs: (sent.append(clock.now()), fill(*args, **kwargs))[1]  # type: ignore[method-assign]

    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    first = json.loads((tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()[0])
    assert sent == [_at(10, 0) - timedelta(seconds=6), _at(15, 59)]  # the close trade keeps its time
    assert first["time"] == _at(10, 0).isoformat() and first["read_at"] == sent[0].isoformat()
    levels = noise.premarket_levels(NOISE_QQQ, [s for d in DAYS[:-1][-NOISE_QQQ.history_days:] if (s := noise.Session.from_rows(provider.rows[d]))])
    assert (first["upper"], first["lower"]) == noise.bands(levels, 100.0, 29)  # minute 29's bands: 10:00's, not 9:59's


def test_live_day_reverses_long_to_short_in_two_orders(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    today = _trend(100.0, 103.0, 20)
    today[59:] = [[96.0, 96.0, 96.0, 96.0, 100_000.0]] * (390 - 59)  # collapses before 10:30
    provider = FakeNoiseProvider(today, clock)
    broker = FakeShortBroker(provider)

    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    long_ = _long(10_000.0 / 103.0)
    short = -math.floor((10_000.0 + long_ * (96.0 - 103.0)) / 96.0)
    assert broker.orders == [("QQQ", long_), ("QQQ", -long_), ("QQQ", short), ("QQQ", -short)]


def test_live_overnight_sells_the_hold_at_the_open_and_buys_it_back_before_the_close(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_quiet(100.0, 0.1), clock)  # no intraday trade
    broker = FakeShortBroker(provider, cash=5_000.0)
    broker.shares["QQQ"] = 50.0  # last night's hold

    run_noise_day(provider, broker, NOISE_QQQ_OVERNIGHT, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    price = 100.0 + 0.1 * 388 / 389  # the last trade at 15:59
    hold = _long(10_000.0 / price)
    assert broker.orders == [("QQQ", -50.0), ("QQQ", hold)]
    assert broker.shares == {"AAPL": 5.0, "QQQ": hold}
    records = [json.loads(line) for line in (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    assert records.pop()["close"]
    assert records[0]["open_sale"] and records[0]["time"] == _at(9, 30).isoformat()
    assert records[-1]["overnight_target"] == hold


def test_live_sells_the_hold_pre_market_with_a_limit_under_the_bid(tmp_path: Path) -> None:
    clock = Clock(_at(6, 45))
    provider = FakeNoiseProvider(_quiet(100.0, 0.1), clock)
    broker = FakeShortBroker(provider, cash=5_000.0)
    broker.shares["QQQ"] = 50.0
    broker.quote = 99.0
    strategy = replace(NOISE_QQQ_OVERNIGHT, overnight_exit=time(7))

    run_noise_day(provider, broker, strategy, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path, pause=lambda s: None)

    assert broker.limits == [("QQQ", -50.0, 98.5, True)]  # floor(99 x 0.995, cents)
    assert [o for o in broker.orders if o[1] < 0] == []  # nothing left for the open sale
    records = [json.loads(line) for line in (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    assert records[0]["premarket_sale"] and records[0]["time"] == _at(7, 0).isoformat() and records[0]["bid"] == 99.0


def test_live_leaves_the_hold_to_the_open_without_a_bid_or_a_fill(tmp_path: Path) -> None:
    strategy = replace(NOISE_QQQ_OVERNIGHT, overnight_exit=time(7))
    for quote, fills in [(None, True), (99.0, False)]:
        clock = Clock(_at(6, 45))
        provider = FakeNoiseProvider(_quiet(100.0, 0.1), clock)
        broker = FakeShortBroker(provider, cash=5_000.0)
        broker.shares["QQQ"] = 50.0
        broker.quote, broker.fills_limits = quote, fills
        run_noise_day(provider, broker, strategy, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path / str(quote),
                      pause=lambda s: None)
        assert broker.orders[0] == ("QQQ", -50.0)  # sold at the open instead


def test_live_day_sizes_in_whole_shares_at_a_broker_without_fractions(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_quiet(100.0, 0.1), clock)  # no intraday trade
    broker = FakeShortBroker(provider, cash=5_000.0, fractional=False)
    broker.shares["QQQ"] = 50.0  # last night's hold

    run_noise_day(provider, broker, NOISE_QQQ_OVERNIGHT, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    price = 100.0 + 0.1 * 388 / 389
    assert broker.orders == [("QQQ", -50.0), ("QQQ", math.floor(10_000.0 / price))]


def test_live_close_keeps_a_long_within_one_percent_of_the_hold(tmp_path: Path) -> None:
    long_ = _long(10_000.0 / 103.0)  # bought on the 10:00 breakout, held to the close at 103
    for overnight, adjusted in [(1.005, False), (1.02, True)]:
        clock = Clock(_at(8, 45))
        provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)
        broker = FakeShortBroker(provider)
        run_noise_day(provider, broker, replace(NOISE_QQQ_OVERNIGHT, overnight=overnight), now=clock.now,
                      sleep_until=clock.sleep_until, data_dir=tmp_path / str(overnight))
        assert broker.orders == [("QQQ", long_)] + ([("QQQ", _long(overnight * 10_000.0 / 103.0) - long_)] if adjusted else [])


def test_live_day_does_nothing_on_a_holiday(tmp_path: Path) -> None:
    clock = Clock(datetime.combine(date(2025, 6, 7), time(8, 45), EASTERN))  # a Saturday
    provider = FakeNoiseProvider(_quiet(), clock)
    broker = FakeShortBroker(provider)
    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)
    assert broker.orders == []


def test_live_day_decides_on_the_signal_fund_and_trades_another(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)  # QQQ breaks out
    provider.scale["TQQQ"] = 0.5  # TQQQ trades at half QQQ's price
    broker = FakeShortBroker(provider)
    broker.shares["TQQQ"] = 10.0  # last night's hold

    run_noise_day(provider, broker, replace(NOISE_QQQ_OVERNIGHT, trade_symbol="TQQQ"), now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path)

    equity = 10_000.0 + 10.0 * 50.0  # the hold was sold at the open at 50
    day = _long(equity / 51.5)  # sized and bought at TQQQ's price
    assert broker.orders == [("TQQQ", -10.0), ("TQQQ", day)]  # the day long is already the overnight hold
    assert broker.shares == {"AAPL": 5.0, "TQQQ": day}
    records = [json.loads(line) for line in (tmp_path / "runs" / "stocks" / "decisions" / f"{DAY}.jsonl").read_text().splitlines()]
    assert records[1]["price"] == 103.0 and records[1]["traded_price"] == 51.5 and records[1]["new_side"] == 1


def test_backtest_fee_bps_is_charged_on_every_fill() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    plain = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0)
    fee = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, fee_bps=10.0)
    charged = plain.daily[-1].nav - fee.daily[-1].nav
    assert charged > 0
    assert abs(charged - plain.daily[-1].turnover * plain.daily[-2].nav * 10.0 / 10_000) < 1.0


def test_tiered_fee_upgrades_within_the_month_and_keeps_it_next_month() -> None:
    fee = TieredShareFee(reference_price=10.0)
    assert fee.charge(date(2026, 1, 5), 1_000_000.0) == 100_000 * 0.003  # first month: tier 1
    assert fee.charge(date(2026, 1, 6), 10.0) == 0.003  # exactly 100,000 so far: still tier 1
    assert fee.charge(date(2026, 1, 7), 10.0) == 0.002  # past 100,000: tier 2 for the rest of January
    assert fee.charge(date(2026, 2, 2), 10.0) == 0.002  # and February
    assert fee.charge(date(2026, 3, 2), -10.0) == 0.003  # February traded 1 share: back to tier 1 in March
    assert fee.rate(10_000_001) == 0.0


def test_backtest_charges_a_tiered_fee() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    plain = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0)
    tiered = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, fee=TieredShareFee(reference_price=100.0))
    flat = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, fee_bps=0.3)
    assert abs(tiered.daily[-1].nav - flat.daily[-1].nav) < 1e-6  # $0.003 a share at $100 = 0.3 bps
    assert tiered.daily[-1].nav < plain.daily[-1].nav



def test_live_day_with_a_record_tag_journals_to_its_own_file(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)
    broker = FakeShortBroker(provider)

    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, dry_run=True, data_dir=tmp_path, record_tag="schwab")

    decisions = tmp_path / "runs" / "stocks" / "decisions"
    assert [p.name for p in decisions.iterdir()] == [f"{DAY}.schwab.jsonl"] and broker.orders == []


def test_a_tagged_live_day_keeps_its_own_fills_from_before_the_pre_market_sale(tmp_path: Path) -> None:
    clock = Clock(_at(8, 45))
    provider = FakeNoiseProvider(_trend(100.0, 103.0, 20), clock)
    broker = FakeShortBroker(provider)

    run_noise_day(provider, broker, NOISE_QQQ, now=clock.now, sleep_until=clock.sleep_until, data_dir=tmp_path, record_tag="schwab")

    fills = tmp_path / "runs" / "stocks" / "fills"
    assert [p.name for p in fills.iterdir()] == [f"{DAY}.schwab.json"]  # beside, not over, the main broker's
    assert broker.history_after == _at(0, 0)


def test_backtest_fill_delay_fills_later() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 390))
    now = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0)
    late = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, study=StudyHooks(fill_delay=5))
    assert late.daily[-1].fills == now.daily[-1].fills
    assert late.daily[-1].nav < now.daily[-1].nav  # a rising day: later long entries pay more


def test_backtest_limit_orders_count_every_order() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 390))
    market = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0)
    limit = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, study=StudyHooks(limit_window=2))
    s = limit.summary
    assert s["limit_marketable"] + s["limit_rested"] + s["limit_to_market"] > 0
    assert "limit_rested" not in market.summary


def test_backtest_whole_share_longs() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    whole = run_noise_backtest(provider, NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY, cost_bps=0.0, fractional=False)
    frac = run_noise_backtest(provider, NOISE_QQQ_OVERNIGHT, DAYS[-2], DAY, cost_bps=0.0)
    assert whole.daily[-1].nav != frac.daily[-1].nav


def test_backtest_entry_filter_can_refuse_every_entry() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 20))
    none = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, study=StudyHooks(entry_ok=lambda d, k, side: False))
    assert none.daily[-1].fills == 0


def test_premarket_sale_rebased_onto_the_minute_bars(tmp_path) -> None:
    import gzip
    import json

    from ultralisk.data.extended import ExtendedHours

    folder = tmp_path / "market" / "stocks" / "extended"
    folder.mkdir(parents=True)
    day = date(2026, 12, 18)
    # this file is dividend-adjusted 0.4% lower than the minute bars: 09:30 open 99.6 vs 100.0
    bars = [["2026-12-18T12:00:00+00:00", 99.0, 99.0, 99.0, 99.0, 10], ["2026-12-18T14:30:00+00:00", 99.6, 99.6, 99.6, 99.6, 10]]
    with gzip.open(folder / "TQQQ_2026.json.gz", "wt") as f:
        json.dump(bars, f)
    (folder / "TQQQ_spreads.json").write_text(json.dumps({"2026-12-18": {"07:00": 2.0}}))
    extended = ExtendedHours(tmp_path)
    assert extended.sale("TQQQ", day, time(7)) == (99.0, 1.0)
    price, cost = extended.sale_rebased("TQQQ", day, time(7), 100.0)
    assert price == pytest.approx(99.0 * 100.0 / 99.6) and cost == 1.0
    assert extended.sale_rebased("TQQQ", day, time(7), None) == (99.0, 1.0)


def test_backtest_decides_and_fills_at_the_study_prices() -> None:
    provider = FakeMinuteHistory(_trend(100.0, 103.0, 390))
    flat = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, study=StudyHooks(price_at=lambda day, k: 100.0))
    assert flat.daily[-1].fills == 0  # the open's price is inside the bands at every check

    usual = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0)
    late = run_noise_backtest(provider, NOISE_QQQ, DAYS[-2], DAY, cost_bps=0.0, study=StudyHooks(fill_at=lambda day, k: 102.5))
    assert late.daily[-1].fills == usual.daily[-1].fills and late.daily[-1].daily_return < usual.daily[-1].daily_return
