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


def test_index_membership_is_point_in_time() -> None:
    provider = DummyDataProvider()

    before = provider.index_constituents("SPX", date(2022, 6, 1))
    after = provider.index_constituents("SPX", date(2025, 6, 1))

    assert "GGG" in before and "GGG" not in after  # delisted
    assert "HHH" not in before and "HHH" in after  # added
    assert "S32" in before and "S32" not in after  # removed from the index, still listed


def test_candidates_are_spx_or_ndx_members_only() -> None:
    state = build_premarket_pipeline(DummyDataProvider()).run(PipelineState(as_of=DAY))

    assert {"AAA", "S29"} <= set(state.universe)  # SPX+NDX, NDX only
    assert "S31" not in state.universe  # in neither index
    assert len(state.universe) == len(set(state.universe))


def test_prices_do_not_change_with_as_of() -> None:
    provider = DummyDataProvider()
    later = date(2025, 7, 1)
    days_after = len(provider.trading_days(date(2025, 6, 5), later))

    short = provider.prices(["SEC0001"], DAY, 90)["SEC0001"]
    longer = provider.prices(["SEC0001"], later, 90 + days_after)["SEC0001"]

    assert longer[:90] == short


def test_intraday_bars_end_at_the_daily_close() -> None:
    provider = DummyDataProvider()

    bars = provider.intraday_bars("SEC0001", DAY)

    assert len(bars) == BARS_PER_DAY
    assert bars[0].timestamp == datetime(2025, 6, 4, 9, 35)
    assert bars[-1].timestamp == datetime(2025, 6, 4, 16, 0)
    assert bars[-1].price == pytest.approx(provider.prices(["SEC0001"], DAY, 1)["SEC0001"][-1])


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

    yesterday_close = provider.prices(["SEC0001"], date(2025, 6, 3), 1)["SEC0001"][-1]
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
        "SEC0028": "spread",
    }
    assert not state.excluded.keys() & state.combined_signal.keys()


def test_costs_are_half_the_recent_spread_known_before_the_open() -> None:
    provider = DummyDataProvider()

    state = build_premarket_pipeline(provider).run(PipelineState(as_of=DAY))

    spreads = provider.spreads(["SEC0001"], date(2025, 6, 3), 20)["SEC0001"]
    assert state.cost_bps["SEC0001"] == pytest.approx(sum(spreads) / len(spreads) / 2)
    assert state.cost_bps.keys() == state.combined_signal.keys()


# --- trade rules ---

def test_min_trade_size_skips_small_trades_but_not_exits() -> None:
    targets = {"A": 0.30, "B": 0.20}
    current = {"A": 0.295, "B": 0.25, "GONE": 0.001}

    trades = trades_to_make(targets, current, nav=10_000.0, min_trade_usd=100.0)

    assert trades.keys() == {"B", "GONE"}  # A's $50 trade is skipped
    assert trades["B"] == pytest.approx(-0.05)
    assert trades["GONE"] == pytest.approx(-0.001)


RISK = 0.02  # daily volatility used for every security in the sizing tests


def test_target_weights_are_long_only_capped_and_keep_a_cash_buffer() -> None:
    combined = {f"S{i}": z for i, z in enumerate([3.0, 2.0, 1.5, 1.2, 1.0, 0.8, 0.5, 0.2, -0.5, -1.0, -2.0])}

    weights = target_weights(combined, dict.fromkeys(combined, RISK), current={}, cost_bps=dict.fromkeys(combined, 0.0), risk_aversion=0.1)

    assert all(0.0 <= w <= 0.15 + 1e-9 for w in weights.values())
    assert sum(weights.values()) == pytest.approx(0.97, abs=1e-6)
    assert all(weights[sid] == 0.0 for sid, z in combined.items() if z < 0)


def test_target_weights_hold_at_most_max_positions() -> None:
    combined = {"A": 3.0, "B": 2.0, "C": 1.0, "D": 0.5}

    weights = target_weights(combined, dict.fromkeys(combined, RISK), current={}, cost_bps=dict.fromkeys(combined, 0.0), max_positions=2)

    assert {sid for sid, w in weights.items() if w > 0} == {"A", "B"}


def test_costs_keep_holdings_when_the_forecast_barely_changes() -> None:
    combined = {"A": 1.0, "B": 0.9}
    risk = dict.fromkeys(combined, RISK)
    current = {"A": 0.012, "B": 0.011}  # near the cost-free optimum (~0.011, ~0.010)

    without_costs = target_weights(combined, risk, current, dict.fromkeys(combined, 0.0), risk_aversion=50.0)
    with_costs = target_weights(combined, risk, current, dict.fromkeys(combined, 5.0), risk_aversion=50.0)

    assert without_costs != pytest.approx(current)
    assert with_costs == pytest.approx(current)


def test_costs_still_trade_when_the_forecast_changes_a_lot() -> None:
    combined = {"A": 3.0, "B": -2.0}

    weights = target_weights(combined, dict.fromkeys(combined, RISK), {"A": 0.05, "B": 0.10}, dict.fromkeys(combined, 5.0))

    assert weights["A"] > 0.05
    assert weights["B"] == 0.0


def test_held_name_keeps_its_slot_against_a_slightly_better_new_name() -> None:
    combined = {"HELD": 1.0, "NEW": 1.02}

    weights = target_weights(
        combined, dict.fromkeys(combined, RISK), {"HELD": 0.10}, dict.fromkeys(combined, 5.0), max_positions=1
    )

    assert weights["HELD"] > 0
    assert weights["NEW"] == 0.0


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
