from datetime import date, datetime
from graphlib import CycleError

import pytest

from ultralisk.backtest.runner import run_backtest
from ultralisk.core.events import MarketEvent
from ultralisk.data.dummy import BARS_PER_DAY, DummyDataProvider
from ultralisk.pipeline.intraday import IntradaySession
from ultralisk.pipeline.orchestrator import Orchestrator, Stage
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import build_premarket_pipeline, target_weights, trades_to_make

DAY = date(2025, 6, 4)  # a Wednesday


# --- data ---

def test_trading_days_are_weekdays() -> None:
    days = DummyDataProvider().trading_days(date(2025, 6, 2), date(2025, 6, 15))

    assert len(days) == 10
    assert all(d.weekday() < 5 for d in days)


def test_universe_is_point_in_time() -> None:
    provider = DummyDataProvider()

    before_delisting = provider.constituents(date(2022, 6, 1))
    after_delisting = provider.constituents(date(2025, 6, 1))

    assert "GGG" in before_delisting
    assert "HHH" not in before_delisting
    assert "GGG" not in after_delisting
    assert "HHH" in after_delisting


def test_price_history_does_not_change_with_as_of() -> None:
    provider = DummyDataProvider()
    later = date(2025, 7, 1)
    days_after = len(provider.trading_days(date(2025, 6, 5), later))

    short = provider.price_history("SEC0001", DAY, 90)
    longer = provider.price_history("SEC0001", later, 90 + days_after)

    assert longer[:90] == short


def test_intraday_bars_end_at_the_daily_close() -> None:
    provider = DummyDataProvider()

    bars = provider.intraday_bars("SEC0001", DAY)

    assert len(bars) == BARS_PER_DAY
    assert bars[0].timestamp == datetime(2025, 6, 4, 9, 35)
    assert bars[-1].timestamp == datetime(2025, 6, 4, 16, 0)
    assert bars[-1].price == pytest.approx(provider.price_history("SEC0001", DAY, 1)[-1])


# --- orchestrator ---

def test_orchestrator_runs_stages_in_dependency_order() -> None:
    noop = lambda state: None
    orchestrator = Orchestrator([
        Stage("c", noop, ("b",)),
        Stage("a", noop),
        Stage("b", noop, ("a",)),
    ])

    assert orchestrator.order == ["a", "b", "c"]


def test_orchestrator_rejects_cycles() -> None:
    noop = lambda state: None
    with pytest.raises(CycleError):
        Orchestrator([Stage("a", noop, ("b",)), Stage("b", noop, ("a",))])


# --- pre-market pipeline ---

def test_premarket_uses_only_closes_before_the_trading_day() -> None:
    provider = DummyDataProvider()

    state = build_premarket_pipeline(provider).run(PipelineState(as_of=DAY))

    yesterday_close = provider.price_history("SEC0001", date(2025, 6, 3), 1)[-1]
    assert state.prices["SEC0001"][-1] == yesterday_close
    assert "SEC0007" not in state.combined_signal  # delisted


def test_screens_exclude_securities_that_fail_criteria() -> None:
    state = build_premarket_pipeline(DummyDataProvider()).run(PipelineState(as_of=date(2023, 1, 10)))

    assert state.excluded == {
        "SEC0008": "history",  # listed 2023-01-01
        "SEC0009": "security_type",  # ETF
        "SEC0010": "price",
        "SEC0011": "liquidity",
        "SEC0012": "market_cap",
    }
    assert not state.excluded.keys() & state.combined_signal.keys()


# --- trade rules ---

def test_min_trade_size_skips_small_trades_but_not_exits() -> None:
    targets = {"A": 0.30, "B": 0.20}
    current = {"A": 0.295, "B": 0.25, "GONE": 0.001}

    trades = trades_to_make(targets, current, nav=10_000.0, min_trade_usd=100.0)

    assert trades.keys() == {"B", "GONE"}  # A's $50 trade is skipped
    assert trades["B"] == pytest.approx(-0.05)
    assert trades["GONE"] == pytest.approx(-0.001)


def test_target_weights_are_long_only_and_keep_a_cash_buffer() -> None:
    weights = target_weights(
        {"A": 1.0, "B": 0.5, "C": -1.5}, {"A": 0.02, "B": 0.01, "C": 0.02}, max_weight=1.0, cash_buffer=0.04
    )

    assert weights == pytest.approx({"A": 0.48, "B": 0.48, "C": 0.0})


def test_target_weights_hold_only_the_top_n_signals() -> None:
    combined = {"A": 3.0, "B": 2.0, "C": 1.0, "D": 0.5}

    weights = target_weights(combined, dict.fromkeys(combined, 0.01), max_positions=2, max_weight=1.0, cash_buffer=0.0)

    assert weights == pytest.approx({"A": 0.6, "B": 0.4, "C": 0.0, "D": 0.0})


def test_target_weights_cap_each_position_and_redistribute() -> None:
    combined = {"A": 8.0, "B": 1.0, "C": 1.0}

    weights = target_weights(combined, dict.fromkeys(combined, 0.01), max_weight=0.5, cash_buffer=0.0)

    assert weights == pytest.approx({"A": 0.5, "B": 0.25, "C": 0.25})


def test_target_weights_leave_cash_when_every_name_is_capped() -> None:
    weights = target_weights({"A": 1.0, "B": 1.0}, {"A": 0.01, "B": 0.01}, max_weight=0.15, cash_buffer=0.0)

    assert weights == pytest.approx({"A": 0.15, "B": 0.15})


# --- portfolio ---

def test_portfolio_weights_drift_with_prices() -> None:
    portfolio = Portfolio(cash=1_000.0)
    portfolio.trade("A", 5, 100.0)
    portfolio.trade("B", 5, 100.0)

    prices = {"A": 120.0, "B": 80.0}

    assert portfolio.value(prices) == pytest.approx(1_000.0)
    assert portfolio.weights(prices) == pytest.approx({"A": 0.6, "B": 0.4})


def test_portfolio_charges_costs_on_notional() -> None:
    portfolio = Portfolio(cash=1_000.0)

    portfolio.trade("A", 2, 100.0, cost_bps=10)

    assert portfolio.cash == pytest.approx(1_000.0 - 200.0 - 0.2)


def test_portfolio_rejects_short_sales() -> None:
    portfolio = Portfolio(cash=1_000.0)
    portfolio.trade("A", 2, 100.0)

    with pytest.raises(ValueError):
        portfolio.trade("A", -3, 100.0)


# --- intraday session ---

def test_orders_fill_at_the_next_price_update_not_the_decision_price() -> None:
    provider = DummyDataProvider()
    premarket = build_premarket_pipeline(provider).run(PipelineState(as_of=DAY))
    session = IntradaySession(premarket, Portfolio(cash=1_000_000.0))
    bars = {sid: provider.intraday_bars(sid, DAY) for sid in premarket.combined_signal}

    session.on_market_events([b[0] for b in bars.values()])
    assert session.fills == []

    second = {sid: b[1] for sid, b in bars.items()}
    session.on_market_events(list(second.values()))
    assert session.fills
    assert all(f.fill_price == second[f.symbol].price for f in session.fills)
    assert all(f.timestamp == datetime(2025, 6, 4, 9, 40) for f in session.fills)


def test_pending_orders_are_cancelled_at_close() -> None:
    provider = DummyDataProvider()
    premarket = build_premarket_pipeline(provider).run(PipelineState(as_of=DAY))
    session = IntradaySession(premarket, Portfolio(cash=1_000_000.0))

    session.on_market_events([provider.intraday_bars(sid, DAY)[0] for sid in premarket.combined_signal])
    session.close()
    session.on_market_events([
        MarketEvent(symbol=sid, timestamp=datetime(2025, 6, 4, 16, 5), price=100.0)
        for sid in premarket.combined_signal
    ])

    assert session.fills == []


def test_no_orders_below_margin_minimum_equity() -> None:
    provider = DummyDataProvider()
    premarket = build_premarket_pipeline(provider).run(PipelineState(as_of=DAY))
    session = IntradaySession(premarket, Portfolio(cash=1_999.0))

    session.on_market_events([provider.intraday_bars(sid, DAY)[0] for sid in premarket.combined_signal])

    assert session._pending == {}


# --- backtest ---

def test_backtest_runs_through_a_delisting() -> None:
    result = run_backtest(DummyDataProvider(), start=date(2024, 6, 17), end=date(2024, 7, 12))

    assert [d.day for d in result.daily] == DummyDataProvider().trading_days(date(2024, 6, 17), date(2024, 7, 12))
    assert all(d.nav > 0 for d in result.daily)
    assert all(d.net_exposure == pytest.approx(d.gross_exposure) for d in result.daily)  # long-only
    assert all(0.85 < d.gross_exposure <= 1.0 for d in result.daily)  # invested, never leveraged
    assert set(result.summary) == {
        "total_return", "annual_return", "annual_vol", "sharpe", "max_drawdown", "avg_daily_turnover",
    }
