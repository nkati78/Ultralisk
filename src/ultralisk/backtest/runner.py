import math
from dataclasses import dataclass
from datetime import date
from statistics import mean, stdev

from ultralisk.data.base import BacktestDataProvider
from ultralisk.pipeline.intraday import IntradaySession
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import ADV_DAYS, MIN_TRADE_USD, build_premarket_pipeline, half_spread_bps

TRADING_DAYS_PER_YEAR = 252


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
    min_trade_usd: float = MIN_TRADE_USD,
    cost_bps: float | None = None,  # None: half each name's quoted spread; a number: flat cost (0 = gross)
    initial_cash: float = 10_000.0,
) -> BacktestResult:
    """For each trading day: pre-market run, exit holdings that left the universe at their last
    close, then trade the day bar by bar on intraday prices."""
    pipeline = build_premarket_pipeline(provider)
    portfolio = Portfolio(cash=initial_cash)
    nav = initial_cash
    daily: list[DailyRecord] = []

    for day in provider.trading_days(start, end):
        premarket = pipeline.run(PipelineState(as_of=day))
        universe = list(premarket.combined_signal)

        for sid in [s for s in portfolio.shares if s not in universe]:
            exit_cost = half_spread_bps(provider.spreads([sid], day, ADV_DAYS)[sid]) if cost_bps is None else cost_bps
            portfolio.trade(sid, -portfolio.shares[sid], provider.prices([sid], day, 1)[sid][-1], exit_cost)

        session = IntradaySession(premarket, portfolio, min_trade_usd, cost_bps)
        bars_by_id = {sid: provider.intraday_bars(sid, day) for sid in universe}
        for snapshot in zip(*bars_by_id.values()):
            session.on_market_events(list(snapshot))
        session.close()

        traded = sum(f.quantity * f.fill_price for f in session.fills)
        new_nav = portfolio.value(session.prices)
        weights = portfolio.weights(session.prices).values()
        daily.append(DailyRecord(
            day=day,
            nav=new_nav,
            daily_return=new_nav / nav - 1,
            turnover=traded / nav,
            gross_exposure=sum(abs(w) for w in weights),
            net_exposure=sum(weights),
            fills=len(session.fills),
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
        "sharpe": annual_return / annual_vol,
        "max_drawdown": max_drawdown,
        "avg_daily_turnover": mean(d.turnover for d in daily),
    }
