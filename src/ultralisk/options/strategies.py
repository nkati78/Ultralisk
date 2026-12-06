"""Named options strategies. Backtests and live trading pick one by name.

As on the stock side: add a new idea under a new name; never change one in place once it has been
traded or tested on validation/holdout data, so research/options_trials.jsonl names what ran.
"""

from dataclasses import dataclass
from typing import Any

from ultralisk.options.contracts import MULTIPLIER, Contract, bs_delta, implied_vol, years_to_expiry
from ultralisk.options.strategy import MarketView, OptionOrder, OptionStrategy, Ticket
from ultralisk.pipeline import noise
from ultralisk.strategies import NOISE_QQQ


@dataclass(frozen=True)
class NoiseOptions:
    """Noise-boundary momentum (pipeline/noise.py) expressed with options: a call while the signal is
    long, a put while it is short, in whole contracts whose delta matches the ETF exposure the signal
    would take at up to `max_leverage`: min(max_leverage, target_vol / daily vol) of equity."""

    name: str
    description: str
    signal: noise.NoiseMomentum
    dte: int = 0  # 0 = the nearest listed expiry on or after today, 1 = the one after
    moneyness: float = 0.0  # strike nearest to price x (1 + side x moneyness): 0.005 = 0.5% out of the money
    max_leverage: float = 4.0
    flat_at_close: bool = True

    @property
    def underlyings(self) -> tuple[str, ...]:
        return (self.signal.symbol,)

    @property
    def check_minutes(self) -> int:
        return self.signal.check_minutes

    @property
    def history_days(self) -> int:
        return self.signal.history_days

    def premarket(self, history: dict[str, list[noise.Session]]) -> noise.NoiseLevels:
        return noise.premarket_levels(self.signal, history[self.signal.symbol])

    def decide(self, view: MarketView, state: Any, positions: dict[str, int], equity: float) -> list[Ticket]:
        levels: noise.NoiseLevels = state
        rows = view.underlying(self.signal.symbol)
        session = noise.Session.from_rows(rows)
        if session is None:
            return []
        price = session.closes[-1]
        mine = {s: q for s, q in positions.items() if s.startswith(self.signal.symbol) and q > 0}
        side = 0
        for s in mine:  # holding calls = long, puts = short
            side = 1 if s[-9] == "C" else -1
        upper, lower = noise.bands(levels, session.open, view.minute)
        new = noise.decide(side, price, upper, lower, noise.vwap(rows) or price, self.signal.long_short)
        if new == side:
            return []
        tickets: list[Ticket] = [(OptionOrder(s, -q),) for s, q in mine.items()]
        if new and (order := self._open(view, levels, new, price, equity)) is not None:
            tickets.append((order,))
        return tickets

    def _open(self, view: MarketView, levels: noise.NoiseLevels, side: int, price: float, equity: float) -> OptionOrder | None:
        kind = "call" if side == 1 else "put"
        chain = view.chain(self.signal.symbol)
        expiries = sorted(e for e, sides in chain.items() if e >= view.day and sides.get(kind))
        if len(expiries) <= self.dte:
            return None
        expiry = expiries[self.dte]
        strike = min(chain[expiry][kind], key=lambda k: abs(k - price * (1 + side * self.moneyness)))
        contract = Contract(self.signal.symbol, expiry, kind, strike)
        premium = view.price(contract.symbol)
        if not premium:
            return None
        t = years_to_expiry(view.day, view.minute + 1, expiry, view.session_minutes)
        vol = implied_vol(kind, premium, price, strike, t)
        delta = abs(bs_delta(kind, price, strike, t, vol)) if vol else (1.0 if contract.intrinsic(price) > 0 else 0.0)
        if delta < 0.05:
            return None
        lev = min(self.max_leverage, self.signal.target_vol / levels.daily_vol) if levels.daily_vol > 0 else self.max_leverage
        exposure = lev * equity
        contracts = round(exposure / (delta * MULTIPLIER * price))
        return OptionOrder(contract.symbol, contracts) if contracts > 0 else None


# Reference strategy: the best delta-matched variant family from the options study, kept as the
# engine's check against the study script (same signal and fills).
NOISE_QQQ_0DTE = NoiseOptions(
    name="noise_qqq_0dte",
    description="Noise-boundary momentum on QQQ with same-day at-the-money calls and puts, delta-matched to up to 4x the ETF.",
    signal=NOISE_QQQ,
    dte=0,
    moneyness=0.0,
    max_leverage=4.0,
)

STRATEGIES: dict[str, OptionStrategy] = {s.name: s for s in [NOISE_QQQ_0DTE]}
