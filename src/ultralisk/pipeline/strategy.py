"""The current strategy: signals, combination, target weights, and trade rules.

The pure functions here are used twice: by the pre-market pipeline on yesterday's closes,
and by the intraday session on closes plus the live price.
"""

import math
from statistics import mean, stdev

from ultralisk.data.base import DataProvider
from ultralisk.pipeline.orchestrator import Orchestrator, Stage
from ultralisk.pipeline.state import PipelineState

LOOKBACK_DAYS = 60

# Candidates: point-in-time members of the S&P 500 or Nasdaq-100 (the index QQQ tracks).
CANDIDATE_INDEXES = ("SPX", "NDX")

# Universe screens, all evaluated on data through the previous close.
ALLOWED_SECURITY_TYPES = ("common",)
MIN_PRICE = 5.0
ADV_DAYS = 20  # window for the liquidity and spread averages
MIN_ADV_USD = 50_000_000.0  # average daily dollar volume
MAX_SPREAD_BPS = 5.0  # average quoted bid-ask spread
MIN_MARKET_CAP = 1_000_000_000.0

# Return forecast. IC measured in-sample (Dec 2021 - Dec 2024, scripts/measure_ic.py): rank
# correlation of the 5-day reversal score with the next 5 days' return.
IC = 0.019  # correlation between the combined score and next-horizon returns
HORIZON_DAYS = 5  # holding horizon the forecast and risk are measured over
RISK_AVERSION = 2.0  # lambda: expected return given up per unit of variance

# Position sizing, for a retail-sized (~$10k) margin account. No leverage: invested weight < 100%.
MAX_POSITIONS = 10
MAX_WEIGHT = 0.15
CASH_BUFFER = 0.03
MIN_TRADE_USD = 100.0


def half_spread_bps(spreads_bps: list[float]) -> float:
    """Expected cost of one trade: crossing half the recent average quoted spread."""
    return mean(spreads_bps[-ADV_DAYS:]) / 2


def screen_failure(
    security_type: str | None,
    closes: list[float],
    volumes: list[float],
    spreads_bps: list[float],
    shares_outstanding: float | None,
) -> str | None:
    """The first screen a security fails, or None if it passes them all.

    A security type or share count of None means the data source doesn't provide it, and that
    screen is skipped (e.g. index members from ETF holdings, which are all large common stocks).
    Missing spread data fails the spread screen, since costs can't be estimated without it.
    """
    if security_type is not None and security_type not in ALLOWED_SECURITY_TYPES:
        return "security_type"
    if len(closes) < LOOKBACK_DAYS:
        return "history"
    if closes[-1] < MIN_PRICE:
        return "price"
    if mean(c * v for c, v in zip(closes[-ADV_DAYS:], volumes[-ADV_DAYS:])) < MIN_ADV_USD:
        return "liquidity"
    if not spreads_bps or mean(spreads_bps[-ADV_DAYS:]) > MAX_SPREAD_BPS:
        return "spread"
    if shares_outstanding is not None and closes[-1] * shares_outstanding < MIN_MARKET_CAP:
        return "market_cap"
    return None


def returns(prices: list[float]) -> list[float]:
    return [b / a - 1 for a, b in zip(prices, prices[1:])]


def zscore(values: dict[str, float]) -> dict[str, float]:
    mu, sd = mean(values.values()), stdev(values.values())
    return {k: (v - mu) / sd for k, v in values.items()}


def compute_signals(returns_by_id: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    """5-day reversal only. 20-day momentum was dropped on 2026-12-02: in-sample IC -0.008, and
    blending it in (or its reversed form) lowered the combined IC below reversal alone."""
    return {
        "reversal_5d": {sid: -sum(r[-5:]) for sid, r in returns_by_id.items()},
    }


def combine(signals: dict[str, dict[str, float]]) -> dict[str, float]:
    zscores = [zscore(s) for s in signals.values()]
    return {sid: mean(z[sid] for z in zscores) for sid in zscores[0]}


def expected_returns(
    combined: dict[str, float], risk: dict[str, float], ic: float = IC, horizon_days: int = HORIZON_DAYS
) -> dict[str, float]:
    """Forecast return over the holding horizon: alpha = IC x volatility x score (Grinold).

    The combined signal is a z-score, not a return; this converts it into one so it can be
    weighed against risk and costs in the same units.
    """
    return {sid: ic * risk[sid] * math.sqrt(horizon_days) * z for sid, z in combined.items()}


def target_weights(
    combined: dict[str, float],
    risk: dict[str, float],
    current: dict[str, float],
    cost_bps: dict[str, float],
    risk_aversion: float = RISK_AVERSION,
    horizon_days: int = HORIZON_DAYS,
    max_positions: int = MAX_POSITIONS,
    max_weight: float = MAX_WEIGHT,
    cash_buffer: float = CASH_BUFFER,
) -> dict[str, float]:
    """Long-only weights maximizing, per security over the horizon,

        alpha * w - risk_aversion * variance * w^2 - cost * |w - current|

    subject to 0 <= w <= max_weight, sum(w) <= 1 - cash_buffer, and at most `max_positions` names.

    The cost term makes current holdings sticky: a position only moves once the expected gain
    of moving exceeds the cost. For position slots, a held name is only displaced by one whose
    alpha beats it by more than the cost of switching (sell one, buy the other).
    """
    cost = {sid: cost_bps[sid] / 10_000 for sid in combined}
    alpha = expected_returns(combined, risk, horizon_days=horizon_days)
    variance = {sid: risk[sid] ** 2 * horizon_days for sid in combined}
    held = {sid for sid, w in current.items() if w > 0}
    slot_score = {sid: a + (2 * cost[sid] if sid in held else 0.0) for sid, a in alpha.items()}
    eligible = set(sorted(slot_score, key=lambda sid: -slot_score[sid])[:max_positions])

    def weights_at(mu: float) -> dict[str, float]:
        """Best weight per security when capital is charged `mu` per unit (the budget's shadow price)."""
        out: dict[str, float] = {}
        for sid in combined:
            if sid not in eligible:
                out[sid] = 0.0
                continue
            w0 = current.get(sid, 0.0)
            scale = 2 * risk_aversion * variance[sid]
            buy_up_to = (alpha[sid] - mu - cost[sid]) / scale  # buying beyond this costs more than it earns
            sell_down_to = (alpha[sid] - mu + cost[sid]) / scale  # selling below this saves less than it costs
            w = min(max(w0, buy_up_to), sell_down_to)
            out[sid] = min(max(w, 0.0), max_weight)
        return out

    budget = 1.0 - cash_buffer
    weights = weights_at(0.0)
    if sum(weights.values()) > budget:
        lo, hi = 0.0, max(alpha.values()) + max(cost.values())
        for _ in range(40):
            mid = (lo + hi) / 2
            if sum(weights_at(mid).values()) > budget:
                lo = mid
            else:
                hi = mid
        weights = weights_at(hi)
    return weights


def trades_to_make(
    targets: dict[str, float], current: dict[str, float], nav: float, min_trade_usd: float = MIN_TRADE_USD
) -> dict[str, float]:
    """Weight changes to make. Skips trades smaller than `min_trade_usd`, except exits of
    holdings that have no target (they left the universe, so they always trade)."""
    trades: dict[str, float] = {}
    for sid in sorted(targets.keys() | current.keys()):
        delta = targets.get(sid, 0.0) - current.get(sid, 0.0)
        if abs(delta) * nav >= min_trade_usd or sid not in targets:
            trades[sid] = delta
    return trades


def build_premarket_pipeline(provider: DataProvider) -> Orchestrator:
    def universe(state: PipelineState) -> None:
        members = (t for index in CANDIDATE_INDEXES for t in provider.index_constituents(index, state.as_of))
        state.universe = list(dict.fromkeys(members))  # union, without duplicates, in order

    def symbology(state: PipelineState) -> None:
        state.security_ids = provider.symbology(state.universe)

    def market_data(state: PipelineState) -> None:
        last_close = provider.previous_trading_day(state.as_of)
        sids = list(state.security_ids.values())
        state.prices = provider.prices(sids, last_close, LOOKBACK_DAYS)
        state.volumes = provider.volumes(sids, last_close, LOOKBACK_DAYS)
        state.spreads = provider.spreads(sids, last_close, ADV_DAYS)

    def screen(state: PipelineState) -> None:
        last_close = provider.previous_trading_day(state.as_of)
        for ticker, sid in list(state.security_ids.items()):
            failure = screen_failure(
                provider.security_type(sid),
                state.prices[sid],
                state.volumes[sid],
                state.spreads[sid],
                provider.shares_outstanding(sid, last_close),
            )
            if failure:
                state.excluded[sid] = failure
                state.universe.remove(ticker)
                del state.security_ids[ticker], state.prices[sid], state.volumes[sid], state.spreads[sid]

    def cost_model(state: PipelineState) -> None:
        state.cost_bps = {sid: half_spread_bps(s) for sid, s in state.spreads.items()}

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
        Stage("screen", screen, ("market_data",)),
        Stage("cost_model", cost_model, ("screen",)),
        Stage("risk_model", risk_model, ("screen",)),
        Stage("data_lake", data_lake, ("screen",)),
        Stage("signal_lake", signal_lake, ("data_lake",)),
        Stage("combined_signal", combined_signal, ("signal_lake",)),
        Stage("audit", audit, ("combined_signal", "risk_model", "cost_model")),
    ])
