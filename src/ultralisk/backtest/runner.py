import math
from dataclasses import dataclass
from datetime import date
from statistics import mean, stdev

from ultralisk.data.base import BacktestDataProvider
from ultralisk.pipeline.intraday import decide_orders
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import (
    ADV_DAYS,
    MAX_SPREAD_BPS,
    MIN_TRADE_USD,
    build_premarket_pipeline,
    half_spread_bps,
)

TRADING_DAYS_PER_YEAR = 252
DECISION_INTERVAL_MINUTES = 5  # the live default


@dataclass(frozen=True)
class DailyRecord:
    day: date
    nav: float
    daily_return: float
    turnover: float
    gross_exposure: float
    net_exposure: float
    fills: int


@dataclass(frozen=True)
class BacktestResult:
    daily: list[DailyRecord]
    summary: dict[str, float]


def run_backtest(
    provider: BacktestDataProvider,
    start: date,
    end: date,
    interval_minutes: int = DECISION_INTERVAL_MINUTES,
    min_trade_usd: float = MIN_TRADE_USD,
    cost_bps: float | None = None,  # None: half each name's quoted spread; a number: flat cost (0 = gross)
    initial_cash: float = 10_000.0,
) -> BacktestResult:
    """For each trading day: the pre-market run, then the live decision schedule. Each decision
    uses the last trade before its time; its orders fill at the first trade after it, paying the
    cost. Holdings that left the universe are sold at the first decision, like live."""
    pipeline = build_premarket_pipeline(provider)
    portfolio = Portfolio(cash=initial_cash)
    nav = initial_cash
    daily: list[DailyRecord] = []

    for day in provider.trading_days(start, end):
        premarket = pipeline.run(PipelineState(as_of=day))
        ids = sorted(set(premarket.combined_signal) | set(portfolio.shares))
        costs = dict(premarket.cost_bps) if cost_bps is None else dict.fromkeys(premarket.combined_signal, cost_bps)
        for sid in [s for s in portfolio.shares if s not in costs]:
            spreads = provider.spreads([sid], day, ADV_DAYS)[sid]
            costs[sid] = cost_bps if cost_bps is not None else half_spread_bps(spreads) if spreads else MAX_SPREAD_BPS / 2
        # Last close, for holdings with no trade today (e.g. delisted): they are sold at it.
        last_close = {sid: closes[-1] for sid, closes in provider.prices(ids, provider.previous_trading_day(day), 1).items() if closes}

        traded, fills = 0.0, 0
        prices = dict(last_close)
        for point in provider.decision_prices(ids, day, interval_minutes):
            prices |= point.decide
            orders = decide_orders(premarket, prices, portfolio.shares, portfolio.value(prices), costs, min_trade_usd).orders
            for sid, quantity in orders.items():
                price = point.fill.get(sid, prices[sid])
                portfolio.trade(sid, quantity, price, costs[sid])
                traded += abs(quantity) * price
                fills += 1

        held = list(portfolio.shares)
        closes = {sid: c[-1] for sid, c in provider.prices(held, day, 1).items() if c}
        new_nav = portfolio.value({**prices, **closes})
        weights = portfolio.weights({**prices, **closes}).values()
        daily.append(DailyRecord(
            day=day,
            nav=new_nav,
            daily_return=new_nav / nav - 1,
            turnover=traded / nav,
            gross_exposure=sum(abs(w) for w in weights),
            net_exposure=sum(weights),
            fills=fills,
        ))
        nav = new_nav

    return BacktestResult(daily=daily, summary=_summarize(daily, initial_cash))


def _summarize(daily: list[DailyRecord], initial_cash: float) -> dict[str, float]:
    rets = [d.daily_return for d in daily]
    annual_return = mean(rets) * TRADING_DAYS_PER_YEAR
    annual_vol = stdev(rets) * math.sqrt(TRADING_DAYS_PER_YEAR)
    peak, max_drawdown = initial_cash, 0.0
    for d in daily:
        peak = max(peak, d.nav)
        max_drawdown = min(max_drawdown, d.nav / peak - 1)
    return {
        "total_return": daily[-1].nav / initial_cash - 1,
        "annual_return": annual_return,
        "annual_vol": annual_vol,
        "sharpe": annual_return / annual_vol if annual_vol else 0.0,  # 0 vol: never invested
        "max_drawdown": max_drawdown,
        "avg_daily_turnover": mean(d.turnover for d in daily),
    }
