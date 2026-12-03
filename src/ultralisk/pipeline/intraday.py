from dataclasses import dataclass

from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import Strategy, combine, returns, target_weights, trades_to_make

MIN_MARGIN_EQUITY_USD = 2_000.0  # FINRA minimum equity for a margin account


@dataclass(frozen=True)
class Decision:
    scores: dict[str, float]  # combined signal at live prices
    targets: dict[str, float]  # target weight per security (fraction of equity)
    orders: dict[str, float]  # shares to trade now, negative = sell


def decide_orders(
    premarket: PipelineState,
    strategy: Strategy,
    prices: dict[str, float],
    shares: dict[str, float],
    nav: float,
    cost_bps: dict[str, float],
) -> Decision:
    """Shares to trade now (negative = sell), given live prices and current holdings, plus the
    scores and targets behind them.

    Shared by the backtest session and live trading, so both decide with the same code.
    Signals use the live price as today's provisional close. Universe names without a live
    price sit out this decision. Holdings outside the universe are sold. Below the margin
    minimum equity, nothing trades.
    """
    if nav < MIN_MARGIN_EQUITY_USD:
        return Decision({}, {}, {})
    universe = [sid for sid in premarket.combined_signal if sid in prices]
    live_returns = {sid: returns(premarket.prices[sid] + [prices[sid]]) for sid in universe}
    current = {sid: q * prices[sid] / nav for sid, q in shares.items()}
    scores = combine(strategy.signals(live_returns))
    targets = target_weights(scores, premarket.risk, current, cost_bps, strategy)
    orders = {
        sid: delta * nav / prices[sid]
        for sid, delta in trades_to_make(targets, current, nav, strategy.min_trade_usd).items()
    }
    return Decision(scores, targets, orders)
