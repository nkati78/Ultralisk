from dataclasses import dataclass
from datetime import datetime

from ultralisk.core.events import FillEvent, MarketEvent, OrderSide
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import (
    MIN_TRADE_USD,
    combine,
    compute_signals,
    returns,
    target_weights,
    trades_to_make,
)

MIN_MARGIN_EQUITY_USD = 2_000.0  # FINRA minimum equity for a margin account


@dataclass(frozen=True)
class Decision:
    scores: dict[str, float]  # combined signal at live prices
    targets: dict[str, float]  # target weight per security (fraction of equity)
    orders: dict[str, float]  # shares to trade now, negative = sell


def decide_orders(
    premarket: PipelineState,
    prices: dict[str, float],
    shares: dict[str, float],
    nav: float,
    cost_bps: dict[str, float],
    min_trade_usd: float = MIN_TRADE_USD,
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
    scores = combine(compute_signals(live_returns))
    targets = target_weights(scores, premarket.risk, current, cost_bps)
    orders = {
        sid: delta * nav / prices[sid]
        for sid, delta in trades_to_make(targets, current, nav, min_trade_usd).items()
    }
    return Decision(scores, targets, orders)


class IntradaySession:
    """Trades one day on live prices, using the pre-market run for the universe, history, and risk.

    On each price update: fill the orders decided on the previous update at the new prices,
    recompute signals with the live price as today's provisional close, then queue orders for
    every trade of at least `min_trade_usd`. Orders still pending at the close are cancelled.

    Assumes a margin account: sale proceeds can be reused immediately (no settlement wait) and
    intraday round trips are allowed. Below the margin minimum equity, no new orders are placed.
    """

    def __init__(
        self,
        premarket: PipelineState,
        portfolio: Portfolio,
        min_trade_usd: float = MIN_TRADE_USD,
        cost_bps: float | None = None,
    ) -> None:
        self._premarket = premarket
        self._universe = list(premarket.combined_signal)
        self.portfolio = portfolio
        self._min_trade_usd = min_trade_usd
        # Per-security half-spread from the pre-market cost model, unless a flat cost overrides it.
        self._cost_bps = premarket.cost_bps if cost_bps is None else dict.fromkeys(self._universe, cost_bps)
        self.prices: dict[str, float] = {}
        self._pending: dict[str, float] = {}
        self.fills: list[FillEvent] = []

    def on_market_events(self, events: list[MarketEvent]) -> None:
        """One batch of price updates for the same moment."""
        if not events:
            return
        timestamp = events[0].timestamp
        new_prices = {e.symbol: e.price for e in events}
        self._fill_pending(timestamp, new_prices)
        self.prices.update(new_prices)
        if all(sid in self.prices for sid in self._universe):
            self._decide()

    def close(self) -> None:
        self._pending.clear()

    def _decide(self) -> None:
        self._pending = decide_orders(
            self._premarket,
            self.prices,
            self.portfolio.shares,
            self.portfolio.value(self.prices),
            self._cost_bps,
            self._min_trade_usd,
        ).orders

    def _fill_pending(self, timestamp: datetime, prices: dict[str, float]) -> None:
        for sid, quantity in self._pending.items():
            price = prices[sid]
            self.portfolio.trade(sid, quantity, price, self._cost_bps[sid])
            self.fills.append(FillEvent(
                symbol=sid,
                timestamp=timestamp,
                side=OrderSide.BUY if quantity > 0 else OrderSide.SELL,
                quantity=abs(quantity),
                fill_price=price,
            ))
        self._pending.clear()
