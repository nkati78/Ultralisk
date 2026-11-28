from datetime import datetime

from ultralisk.core.events import FillEvent, MarketEvent, OrderSide
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import combine, compute_signals, returns, target_weights, trades_outside_band


class IntradaySession:
    """Trades one day on live prices, using the pre-market run for the universe, history, and risk.

    On each price update: fill the orders decided on the previous update at the new prices,
    recompute signals with the live price as today's provisional close, then queue orders for
    every position outside the no-trade band. Orders still pending at the close are cancelled.
    """

    def __init__(
        self,
        premarket: PipelineState,
        portfolio: Portfolio,
        no_trade_band: float = 0.02,
        cost_bps: float = 0.0,
    ) -> None:
        self._premarket = premarket
        self._universe = list(premarket.combined_signal)
        self.portfolio = portfolio
        self._no_trade_band = no_trade_band
        self._cost_bps = cost_bps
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
        live_returns = {
            sid: returns(self._premarket.prices[sid] + [self.prices[sid]]) for sid in self._universe
        }
        targets = target_weights(combine(compute_signals(live_returns)), self._premarket.risk)
        nav = self.portfolio.value(self.prices)
        current = self.portfolio.weights(self.prices)
        for sid, delta in trades_outside_band(targets, current, self._no_trade_band).items():
            self._pending[sid] = delta * nav / self.prices[sid]

    def _fill_pending(self, timestamp: datetime, prices: dict[str, float]) -> None:
        for sid, quantity in self._pending.items():
            price = prices[sid]
            self.portfolio.trade(sid, quantity, price, self._cost_bps)
            self.fills.append(FillEvent(
                symbol=sid,
                timestamp=timestamp,
                side=OrderSide.BUY if quantity > 0 else OrderSide.SELL,
                quantity=abs(quantity),
                fill_price=price,
            ))
        self._pending.clear()
