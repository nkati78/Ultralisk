"""The current strategy: signals, combination, target weights, and trade rules.

The pure functions here are used twice: by the pre-market pipeline on yesterday's closes,
and by the intraday session on closes plus the live price.
"""

import math
from statistics import mean, stdev

from ultralisk.data.dummy import DummyDataProvider
from ultralisk.pipeline.orchestrator import Orchestrator, Stage
from ultralisk.pipeline.state import PipelineState

LOOKBACK_DAYS = 60


def returns(prices: list[float]) -> list[float]:
    return [b / a - 1 for a, b in zip(prices, prices[1:])]


def zscore(values: dict[str, float]) -> dict[str, float]:
    mu, sd = mean(values.values()), stdev(values.values())
    return {k: (v - mu) / sd for k, v in values.items()}


def compute_signals(returns_by_id: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    return {
        "momentum_20d": {sid: sum(r[-20:]) for sid, r in returns_by_id.items()},
        "reversal_5d": {sid: -sum(r[-5:]) for sid, r in returns_by_id.items()},
    }


def combine(signals: dict[str, dict[str, float]]) -> dict[str, float]:
    zscores = [zscore(s) for s in signals.values()]
    return {sid: mean(z[sid] for z in zscores) for sid in zscores[0]}


def target_weights(combined: dict[str, float], risk: dict[str, float]) -> dict[str, float]:
    """Signal / volatility, scaled so gross exposure is 100% of the book."""
    raw = {sid: s / risk[sid] for sid, s in combined.items()}
    gross = sum(abs(w) for w in raw.values())
    return {sid: w / gross for sid, w in raw.items()}


def trades_outside_band(
    targets: dict[str, float], current: dict[str, float], no_trade_band: float
) -> dict[str, float]:
    """Weight changes to make. Skips changes smaller than the band, except exits of
    holdings that have no target (they always trade)."""
    trades: dict[str, float] = {}
    for sid in sorted(targets.keys() | current.keys()):
        delta = targets.get(sid, 0.0) - current.get(sid, 0.0)
        if abs(delta) >= no_trade_band or sid not in targets:
            trades[sid] = delta
    return trades


def build_premarket_pipeline(provider: DummyDataProvider) -> Orchestrator:
    def universe(state: PipelineState) -> None:
        state.universe = provider.constituents(state.as_of)

    def symbology(state: PipelineState) -> None:
        state.security_ids = provider.symbology(state.universe)

    def market_data(state: PipelineState) -> None:
        last_close = provider.previous_trading_day(state.as_of)
        state.prices = {
            sid: provider.price_history(sid, last_close, LOOKBACK_DAYS)
            for sid in state.security_ids.values()
        }

    def risk_model(state: PipelineState) -> None:
        state.risk = {sid: stdev(returns(p)) for sid, p in state.prices.items()}

    def data_lake(state: PipelineState) -> None:
        state.returns = {sid: returns(p) for sid, p in state.prices.items()}

    def signal_lake(state: PipelineState) -> None:
        state.signals = compute_signals(state.returns)

    def combined_signal(state: PipelineState) -> None:
        state.combined_signal = combine(state.signals)

    def audit(state: PipelineState) -> None:
        failures: list[str] = []
        missing = set(state.security_ids.values()) - state.combined_signal.keys()
        if missing:
            failures.append(f"no combined signal for {sorted(missing)}")
        bad_risk = [sid for sid, vol in state.risk.items() if not vol > 0]
        if bad_risk:
            failures.append(f"non-positive volatility for {bad_risk}")
        non_finite = [sid for sid, s in state.combined_signal.items() if not math.isfinite(s)]
        if non_finite:
            failures.append(f"non-finite combined signal for {non_finite}")
        if failures:
            raise ValueError("audit failed: " + "; ".join(failures))

    return Orchestrator([
        Stage("universe", universe),
        Stage("symbology", symbology, ("universe",)),
        Stage("market_data", market_data, ("symbology",)),
        Stage("risk_model", risk_model, ("market_data",)),
        Stage("data_lake", data_lake, ("market_data",)),
        Stage("signal_lake", signal_lake, ("data_lake",)),
        Stage("combined_signal", combined_signal, ("signal_lake",)),
        Stage("audit", audit, ("combined_signal", "risk_model")),
    ])
