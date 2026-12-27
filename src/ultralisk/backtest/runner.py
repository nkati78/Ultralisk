import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, time, timedelta
from statistics import mean, stdev

from ultralisk.backtest.fees import TieredShareFee
from ultralisk.data.base import BacktestDataProvider, MinuteDataProvider
from ultralisk.data.extended import ExtendedHours
from ultralisk.pipeline import noise
from ultralisk.pipeline.intraday import decide_orders
from ultralisk.pipeline.portfolio import Portfolio
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import ADV_DAYS, Strategy, build_premarket_pipeline, half_spread_bps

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
    benchmark_return: float | None = None


@dataclass(frozen=True)
class BacktestResult:
    daily: list[DailyRecord]
    summary: dict[str, float]


def run_backtest(
    provider: BacktestDataProvider,
    strategy: Strategy,
    start: date,
    end: date,
    interval_minutes: int = DECISION_INTERVAL_MINUTES,
    cost_bps: float | None = None,  # None: half each name's quoted spread; a number: flat cost (0 = gross)
    initial_cash: float = 10_000.0,
    benchmark: str | None = None,  # e.g. "SPY": its daily close-to-close return, compared in the summary
) -> BacktestResult:
    """For each trading day: the pre-market run, then the live decision schedule. Each decision
    uses the last trade before its time; its orders fill at the first trade after it, paying the
    cost. Holdings that left the universe are sold at the first decision, like live."""
    pipeline = build_premarket_pipeline(provider, strategy)
    portfolio = Portfolio(cash=initial_cash)
    nav = initial_cash
    daily: list[DailyRecord] = []

    for day in provider.trading_days(start, end):
        premarket = pipeline.run(PipelineState(as_of=day))
        ids = sorted(set(premarket.combined_signal) | set(portfolio.shares))
        costs = dict(premarket.cost_bps) if cost_bps is None else dict.fromkeys(premarket.combined_signal, cost_bps)
        for sid in [s for s in portfolio.shares if s not in costs]:
            spreads = provider.spreads([sid], day, ADV_DAYS)[sid]
            costs[sid] = cost_bps if cost_bps is not None else half_spread_bps(spreads) if spreads else strategy.max_spread_bps / 2
        # Last close, for holdings with no trade today (e.g. delisted): they are sold at it.
        last_close = {sid: closes[-1] for sid, closes in provider.prices(ids, provider.previous_trading_day(day), 1).items() if closes}

        traded, fills = 0.0, 0
        prices = dict(last_close)
        for point in provider.decision_prices(ids, day, interval_minutes):
            prices |= point.decide
            orders = decide_orders(premarket, strategy, prices, portfolio.shares, portfolio.value(prices), costs).orders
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
            benchmark_return=_daily_return(provider.prices([benchmark], day, 2)[benchmark]) if benchmark else None,
        ))
        nav = new_nav

    return BacktestResult(daily=daily, summary=summarize(daily, initial_cash))


def run_noise_backtest(
    provider: MinuteDataProvider,
    strategy: noise.NoiseMomentum,
    start: date,
    end: date,
    cost_bps: float | None = None,  # None: half the ETF's 20-day average quoted spread per trade
    initial_cash: float = 10_000.0,
    benchmark: str | None = None,
    margin_rate: float = 0.0,  # yearly interest on cash borrowed overnight, charged per calendar day / 360
    overnight_scale: Callable[[date], float] | None = None,  # day -> multiplier on `overnight` for that night's hold
    premarket_sale: Callable[[str, date, time], tuple[float, float] | None] | None = None,  # (price, cost bps); default ExtendedHours().sale_rebased on the day's open
    day_mode: Callable[[date], str] | None = None,  # day -> "long_short", "long_only" or "flat" (no day trades); default from the strategy
    checks: Callable[[int], list[int]] | None = None,  # session minutes -> check minutes; default noise.check_minutes
    vwap_exit: bool = True,  # False: exit on the band alone (trials 57-61)
    close_scale: Callable[[int], float] | None = None,  # side held at the close (1, -1, 0) -> multiplier on that night's hold (trial 66)
    exit_buffer: float = 0.0,  # fraction of the band's sigma a position gives back before its exit band (trial 67)
    entry_scale: Callable[[float, int], float] | None = None,  # (open / previous close - 1, side) -> multiplier on a day position's size (trial 68)
    band_scale: float = 1.0,  # multiplier on the noise per minute, so on the bands' distance from their anchors (trials 71-73)
    fee_bps: float = 0.0,  # broker fee per trade in bps of notional, on top of the spread cost, the pre-market sale included (trial 83)
    fee: TieredShareFee | None = None,  # per-share fee tiered by monthly volume (TradeStation's clearing fee), every fill
    fill_delay: int = 0,  # extra minutes between a check's decision and its fill (trials 90-92); the close trade is unchanged
    fractional: bool = True,  # False: longs in whole shares too, as TradeStation trades (trial 93)
    entry_ok: Callable[[date, int, int], bool] | None = None,  # (day, check minute, new side) -> enter? False = stay flat (trials 96-97)
    limit_window: int = 0,  # minutes a check's order rests as a limit at the traded fund's last price before going to market (trials 101-103)
) -> BacktestResult:
    """Noise-boundary momentum on 1-minute bars, with the live schedule: each check decides on the
    close of the minute before it and fills at the first trade after it (the next minute's open),
    sized from equity at the fill (longs fractional, shorts whole shares); anything held is sold or bought back at the
    first trade of the session's last minute (live flattens one minute before the close). With
    `strategy.overnight`, that last trade instead leaves `overnight` x equity long (fractional shares),
    sold at the next session's first trade (with `strategy.overnight_exit`, at the first pre-market trade from
    that time, at half that time's sampled spread, else at the open); NAV is marked at each session's last 1-minute close.
    With `limit_window` N, a check's order is a limit at the traded fund's last trade of the decision minute: it fills
    at the next minute's open, paying the half-spread, if that open is at or better than the limit (marketable);
    else at the limit, with no spread cost, in the first of the next N minutes whose low (buy) or high (sell) goes
    strictly through it; else it goes to market at the first trade N minutes after the check, paying the half-spread.
    With `strategy.trade_symbol`, decisions use `strategy.symbol`'s prices but the orders, fills,
    sizing, costs and marks are in the traded fund."""
    extended = None
    if strategy.overnight_exit and premarket_sale is None:
        extended = ExtendedHours()
    nav = cash = initial_cash
    shares = 0.0
    daily: list[DailyRecord] = []
    history: list[noise.Session] = []
    limit_counts = {"marketable": 0, "rested": 0, "to_market": 0}
    warmup = provider.trading_days(start - timedelta(days=strategy.history_days * 2 + 14), start - timedelta(days=1))
    for day in warmup[-strategy.history_days:] + provider.trading_days(start, end):
        rows = provider.minute_rows(strategy.symbol, day)
        session = noise.Session.from_rows(rows) if rows else None
        trows = rows if strategy.traded == strategy.symbol else provider.minute_rows(strategy.traded, day)
        tsession = noise.Session.from_rows(trows) if trows else None
        if day < start or len(history) < strategy.history_days or session is None or rows is None or tsession is None or trows is None:
            if session is not None:
                history.append(session)
            continue
        levels = noise.premarket_levels(strategy, history[-strategy.history_days:])
        if band_scale != 1.0:
            levels = replace(levels, sigma=[s * band_scale for s in levels.sigma])
        if cost_bps is None:
            spreads = provider.spreads([strategy.traded], provider.previous_trading_day(day), ADV_DAYS)[strategy.traded]
            cost = half_spread_bps(spreads) if spreads else 0.0
        else:
            cost = cost_bps
        # First trade at or after each minute's start: where an order sent at that time fills.
        fills: list[float | None] = [None] * len(trows)
        for k in range(len(trows) - 1, -1, -1):
            fills[k] = trows[k][0] if trows[k] else (fills[k + 1] if k + 1 < len(trows) else None)

        traded, n_fills = 0.0, 0

        def trade(quantity: float, price: float, spread: float | None = None) -> None:
            nonlocal cash, shares, traded, n_fills
            cash -= quantity * price + abs(quantity) * price * ((cost if spread is None else spread) + fee_bps) / 10_000
            if fee:
                cash -= fee.charge(day, quantity * price)
            shares += quantity
            traded += abs(quantity) * price
            n_fills += 1

        if cash < 0 and daily:  # interest on last night's borrowing, weekends included
            cash += cash * margin_rate * (day - daily[-1].day).days / 360
        sale = None
        if shares > 0 and strategy.overnight_exit:
            if extended:  # the default sale, on the same price basis as the minute bars
                sale = extended.sale_rebased(strategy.traded, day, strategy.overnight_exit, trows[0][0] if trows[0] else None)
            elif premarket_sale:
                sale = premarket_sale(strategy.traded, day, strategy.overnight_exit)
        if sale:
            price, sale_cost = sale  # the overnight hold, sold before the open
            cash += shares * price * (1 - (sale_cost + fee_bps) / 10_000)
            if fee:
                cash -= fee.charge(day, shares * price)
            traded += shares * price
            n_fills += 1
            shares = 0.0
        if shares:  # the overnight hold, sold at the open
            trade(-shares, fills[0] or tsession.open)

        mode = day_mode(day) if day_mode else ("long_short" if strategy.long_short else "long_only")
        schedule = checks(len(rows)) if checks else noise.check_minutes(len(rows), strategy.check_minutes)
        for k in schedule if mode != "flat" else []:
            price = session.closes[k]
            fill = fills[k + 1 + fill_delay] if k + 1 + fill_delay < len(fills) else None
            if fill is None:
                break
            upper, lower = noise.bands(levels, session.open, k)
            side = (shares > 0) - (shares < 0)
            vwap = (noise.vwap(rows[:k + 1]) or price) if vwap_exit else (upper + lower) / 2  # between the bands: the bands decide
            if exit_buffer and side:  # exit on looser bands; an exit is then a fresh decision on the entry bands
                high, low = max(session.open, levels.prev_close), min(session.open, levels.prev_close)
                give = exit_buffer * (upper / high - 1)
                held = noise.decide(side, price, upper - high * give, lower + low * give, vwap, mode == "long_short")
                new = side if held == side else noise.decide(0, price, upper, lower, vwap, mode == "long_short")
            else:
                new = noise.decide(side, price, upper, lower, vwap, mode == "long_short")
            if new and new != side and entry_ok and not entry_ok(day, k, new):
                new = 0  # entry refused: a held position still exits (or a reversal goes flat)
            if new != side:
                scale = entry_scale(session.open / levels.prev_close - 1, new) if entry_scale and new else 1.0
                target = noise.target_shares(new, levels.size * scale, cash + shares * fill, fill, fractional)
                if target != shares and limit_window:
                    quantity, limit = target - shares, tsession.closes[k]
                    buy = quantity > 0
                    first = trows[k + 1]
                    if first and (first[0] <= limit if buy else first[0] >= limit):
                        trade(quantity, first[0])  # marketable on arrival
                        limit_counts["marketable"] += 1
                    elif next((j for j in range(k + 1, min(k + 1 + limit_window, len(trows)))
                               if trows[j] and (trows[j][2] < limit if buy else trows[j][1] > limit)), None) is not None:
                        trade(quantity, limit, spread=0.0)  # rested and traded through
                        limit_counts["rested"] += 1
                    elif k + 1 + limit_window < len(fills) and (late := fills[k + 1 + limit_window]) is not None:
                        trade(quantity, late)  # unfilled: to market
                        limit_counts["to_market"] += 1
                elif target != shares:
                    trade(target - shares, fill)
        last = fills[-1] or tsession.close
        size = strategy.overnight * (overnight_scale(day) if overnight_scale else 1.0)
        if close_scale:
            size *= close_scale((shares > 0) - (shares < 0))
        overnight = noise.target_shares(1, size, cash + shares * last, last, fractional)
        if overnight != shares:
            trade(overnight - shares, last)
        close_nav = cash + shares * tsession.close
        daily.append(DailyRecord(
            day=day, nav=close_nav, daily_return=close_nav / nav - 1, turnover=traded / nav,
            gross_exposure=shares * tsession.close / close_nav, net_exposure=shares * tsession.close / close_nav, fills=n_fills,
            benchmark_return=_daily_return(provider.prices([benchmark], day, 2)[benchmark]) if benchmark else None,
        ))
        nav = close_nav
        history.append(session)
    summary = summarize(daily, initial_cash)
    if limit_window:
        summary |= {f"limit_{k}": float(v) for k, v in limit_counts.items()}
    return BacktestResult(daily=daily, summary=summary)


def _daily_return(closes: list[float]) -> float:
    return closes[-1] / closes[-2] - 1 if len(closes) == 2 else 0.0


def summarize(daily: list[DailyRecord], initial_cash: float) -> dict[str, float]:
    rets = [d.daily_return for d in daily]
    annual_return = mean(rets) * TRADING_DAYS_PER_YEAR
    annual_vol = stdev(rets) * math.sqrt(TRADING_DAYS_PER_YEAR)
    peak, max_drawdown = initial_cash, 0.0
    for d in daily:
        peak = max(peak, d.nav)
        max_drawdown = min(max_drawdown, d.nav / peak - 1)
    summary = {
        "total_return": daily[-1].nav / initial_cash - 1,
        "annual_return": annual_return,
        "annual_vol": annual_vol,
        "sharpe": annual_return / annual_vol if annual_vol else 0.0,  # 0 vol: never invested
        "max_drawdown": max_drawdown,
        "avg_daily_turnover": mean(d.turnover for d in daily),
    }
    if all(d.benchmark_return is not None for d in daily):
        bench = [d.benchmark_return or 0.0 for d in daily]
        excess = [r - b for r, b in zip(rets, bench)]
        bench_vol = stdev(bench) * math.sqrt(TRADING_DAYS_PER_YEAR)
        tracking_error = stdev(excess) * math.sqrt(TRADING_DAYS_PER_YEAR)
        summary |= {
            "benchmark_total_return": math.prod(1 + b for b in bench) - 1,
            "benchmark_annual_return": mean(bench) * TRADING_DAYS_PER_YEAR,
            "benchmark_sharpe": mean(bench) * TRADING_DAYS_PER_YEAR / bench_vol if bench_vol else 0.0,
            "excess_annual_return": mean(excess) * TRADING_DAYS_PER_YEAR,
            "information_ratio": mean(excess) * TRADING_DAYS_PER_YEAR / tracking_error if tracking_error else 0.0,
        }
    return summary
