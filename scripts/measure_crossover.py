"""Edge per trade of an intraday EMA crossover on Nasdaq-100 stocks, before building a strategy.

    python scripts/measure_crossover.py [in_sample|validation|holdout] [--pairs 5,13 9,21 12,26 20,50]

For each stock, a fast and a slow EMA of 5-minute closes (carried across days). The rule: hold
while fast > slow (golden cross), sell when fast < slow (death cross), flat at the close. Decide
at each bar's close, fill at the next bar's open (the backtest's fill rule); a stock already in a
golden cross at the open is bought at the first decision (09:35, filled at the 09:35 bar's open).

Per trade: gross return, round-trip cost (the stock's 20-day average quoted spread = two
half-spreads, the backtest's cost model) and net return. (No comparison with the same stock's
average bar that day: a stock rising during the day both triggers golden crosses and raises that
average, so the comparison has lookahead bias.) t-stats are over days (each day's mean trade), since trades within a day are
correlated. "Screened" = average spread <= 5 bps, the stocks Rebound's screens would trade.
Every run is appended to the research trial log as a "study".
"""

import argparse
import math
from collections import defaultdict
from datetime import timedelta
from statistics import mean, stdev

import numpy as np

from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import SPREAD_KIND, AlpacaHistoryProvider, _load
from ultralisk.pipeline.strategy import ADV_DAYS

MAX_SPREAD_BPS = 5.0


def day_arrays(rows: dict[str, list], syms: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Opens and closes, symbols x bars, NaN where a bar had no trade."""
    n = max(len(rows[s]) for s in syms)
    opens = np.full((len(syms), n), np.nan)
    closes = np.full((len(syms), n), np.nan)
    for i, s in enumerate(syms):
        for k, bar in enumerate(rows[s]):
            if bar is not None:
                opens[i, k], closes[i, k] = bar
    return opens, closes


def ffill(a: np.ndarray, start: np.ndarray) -> np.ndarray:
    """Forward-fill NaNs along bars, starting from `start` per row (NaN = nothing yet)."""
    out = a.copy()
    last = start.copy()
    for k in range(a.shape[1]):
        col = out[:, k]
        missing = np.isnan(col)
        col[missing] = last[missing]
        last = col
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    parser.add_argument("--pairs", nargs="+", default=["5,13", "9,21", "12,26", "20,50"], help="fast,slow EMA lengths in 5-minute bars")
    args = parser.parse_args()
    pairs = [tuple(int(x) for x in p.split(",")) for p in args.pairs]
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    days = provider.trading_days(start, end)
    spread_days = provider.trading_days(provider.previous_trading_day(start) - timedelta(days=ADV_DAYS * 2 + 14), end)
    spreads = {d: provider._spreads.load(SPREAD_KIND, d) or {} for d in spread_days}
    position = {d: i for i, d in enumerate(spread_days)}

    ema: dict[tuple[int, int], dict[str, tuple[float, float]]] = {p: {} for p in pairs}
    # (pair, group) -> per-day lists of (gross, cost, bars) per trade
    daily: dict[tuple[tuple[int, int], str], list[list[tuple[float, float, int]]]] = defaultdict(list)
    by_year: dict[tuple[tuple[int, int], int], list[float]] = defaultdict(list)  # screened net per day

    for di, day in enumerate(days):
        rows = _load(provider._cache / "bars5" / f"{day.isoformat()}.json.gz") or {}
        syms = sorted(s for s in provider.index_constituents("NDX", day) if rows.get(s))
        if not syms:
            continue
        past = spread_days[position[day] - ADV_DAYS:position[day]]  # the 20 days before, as the cost model
        cost = np.array([
            mean(v) if (v := [x for d in past if (x := spreads[d].get(s)) is not None]) else np.nan for s in syms
        ])
        screened = cost <= MAX_SPREAD_BPS

        opens, closes = day_arrays(rows, syms)
        n = opens.shape[1]
        close_ff = ffill(closes, np.full(len(syms), np.nan))  # today's trades only
        # Price you could trade at the start of each bar: its open, else the last close today.
        px = opens.copy()
        px[:, 1:] = np.where(np.isnan(opens[:, 1:]), close_ff[:, :-1], opens[:, 1:])
        exit_px = np.concatenate([px[:, 1:], close_ff[:, -1:]], axis=1)  # where a bar held ends
        bar_ret = exit_px / px - 1  # NaN before a stock's first trade of the day
        valid = ~np.isnan(bar_ret)

        for pair in pairs:
            fast_a, slow_a = 2 / (pair[0] + 1), 2 / (pair[1] + 1)
            state = ema[pair]
            fast = np.array([state[s][0] if s in state else np.nan for s in syms])
            slow = np.array([state[s][1] if s in state else np.nan for s in syms])
            golden = np.zeros((len(syms), n), dtype=bool)
            for k in range(n):
                c = closes[:, k]
                have = ~np.isnan(c)
                new = have & np.isnan(fast)
                fast[new], slow[new] = c[new], c[new]
                upd = have & ~new
                fast[upd] += fast_a * (c[upd] - fast[upd])
                slow[upd] += slow_a * (c[upd] - slow[upd])
                golden[:, k] = fast > slow
            for i, s in enumerate(syms):
                if not np.isnan(fast[i]):
                    state[s] = (float(fast[i]), float(slow[i]))

            held = np.zeros((len(syms), n), dtype=bool)
            held[:, 1:] = golden[:, :-1]  # decided at bar k's close, held from bar k+1's open
            held &= valid
            trades = {"screened": [], "all": []}
            for i in range(len(syms)):
                if np.isnan(cost[i]):
                    continue
                h = np.concatenate([[False], held[i], [False]])
                edges = np.flatnonzero(np.diff(h.astype(int)))
                for a, b in zip(edges[::2], edges[1::2]):
                    gross = float(np.prod(1 + bar_ret[i, a:b]) - 1) * 1e4
                    t = (gross, float(cost[i]), int(b - a))
                    trades["all"].append(t)
                    if screened[i]:
                        trades["screened"].append(t)
            for group, ts in trades.items():
                if ts:
                    daily[(pair, group)].append(ts)
            if trades["screened"]:
                by_year[(pair, day.year)].append(mean(g - c for g, c, _ in trades["screened"]))

        if di % 250 == 0:
            print(f"  {day} ({di + 1}/{len(days)} days)", flush=True)

    def t_stat(xs: list[float]) -> float:
        return mean(xs) / (stdev(xs) / math.sqrt(len(xs))) if len(xs) > 1 and stdev(xs) > 0 else float("nan")

    print(f"\nIntraday EMA crossover on Nasdaq-100 members, {start} .. {end}, flat at the close")
    print("bps per trade; t over days\n")
    print(f"{'pair':>6} {'group':>9} {'trades/day':>10} {'bars held':>9} {'gross':>7} {'t':>6} {'cost':>6} {'net':>7} {'t':>6}")
    results: dict[str, dict[str, float]] = {}
    for pair in pairs:
        for group in ("screened", "all"):
            per_day = daily[(pair, group)]
            flat = [t for ts in per_day for t in ts]
            gross_d = [mean(t[0] for t in ts) for ts in per_day]
            net_d = [mean(t[0] - t[1] for t in ts) for ts in per_day]
            r = {
                "trades_per_day": len(flat) / len(days),
                "bars_held": mean(t[2] for t in flat),
                "gross_bps": mean(t[0] for t in flat),
                "gross_t": t_stat(gross_d),
                "cost_bps": mean(t[1] for t in flat),
                "net_bps": mean(t[0] - t[1] for t in flat),
                "net_t": t_stat(net_d),
            }
            results[f"ema_{pair[0]}_{pair[1]} {group}"] = r
            print(f"{pair[0]:>2},{pair[1]:<3} {group:>9} {r['trades_per_day']:>10.1f} {r['bars_held']:>9.1f} {r['gross_bps']:>7.2f} {r['gross_t']:>6.1f} "
                  f"{r['cost_bps']:>6.2f} {r['net_bps']:>7.2f} {r['net_t']:>6.1f}")

    years = sorted({y for (_, y) in by_year})
    print("\nScreened, net bps per trade by year (mean of daily means)")
    print(f"{'pair':>6} " + " ".join(f"{y:>6}" for y in years))
    for pair in pairs:
        print(f"{pair[0]:>2},{pair[1]:<3} " + " ".join(f"{mean(by_year[(pair, y)]):>6.2f}" if by_year[(pair, y)] else f"{'':>6}" for y in years))

    settings = {"universe": "NDX", "pairs": args.pairs, "bar_minutes": 5, "flat_at_close": True, "max_spread_bps": MAX_SPREAD_BPS}
    log = trials.record_trial("study", "ema_cross_intraday", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
