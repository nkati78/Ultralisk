"""Information coefficient (IC) of each signal on real data: the cross-sectional rank correlation
between a signal at one close and the return over the next `h` trading days.

    python scripts/measure_ic.py [in_sample|validation|holdout] [--strategy rebound] [--spread]

Universe each day: S&P 500 / Nasdaq-100 members passing the history, price and liquidity screens.
The spread screen is NOT applied (pass --spread once spreads are cached). Forward returns stay
inside the period. Stocks that stop trading within the horizon are dropped. t-stats use
non-overlapping days (every h-th day), since overlapping forward returns are not independent.
Every run is appended to the research trial log (research/trials.jsonl).
"""

import argparse
import math
from collections import defaultdict
from statistics import mean, stdev

from ultralisk import strategies
from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.pipeline.strategy import ADV_DAYS, LOOKBACK_DAYS, Strategy, combine, returns, screen_failure

HORIZONS = (1, 5, 20)


def ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2  # ties share the average rank
        i = j + 1
    return out


def rank_corr(xs: list[float], ys: list[float]) -> float:
    rx, ry = ranks(xs), ranks(ys)
    mx, my = mean(rx), mean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    return cov / math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    parser.add_argument("--strategy", choices=sorted(n for n, s in strategies.STRATEGIES.items() if isinstance(s, Strategy)), default=strategies.LIVE_STRATEGY)
    parser.add_argument("--spread", action="store_true", help="also apply the spread screen (needs cached spreads)")
    args = parser.parse_args()
    strategy = strategies.STRATEGIES[args.strategy]
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    days = provider.trading_days(start, end)
    closes_on = {d: {s: v[0] for s, v in provider._daily_bars(d).items()} for d in days}

    ics: dict[tuple[str, int], list[tuple[int, float]]] = defaultdict(list)  # (signal, h) -> [(day index, ic)]
    sizes = []
    for i, day in enumerate(days):
        members = sorted({s for index in strategy.candidate_indexes for s in provider.index_constituents(index, day)})
        closes = provider.prices(members, day, LOOKBACK_DAYS + 1)
        volumes = provider.volumes(members, day, LOOKBACK_DAYS + 1)
        spreads = provider.spreads(members, day, ADV_DAYS) if args.spread else {s: [0.0] for s in members}
        eligible = [
            s for s in members
            if closes[s] and screen_failure(strategy, None, closes[s][-LOOKBACK_DAYS:], volumes[s][-LOOKBACK_DAYS:], spreads[s], None) is None
        ]
        if len(eligible) < 10:
            continue
        sizes.append(len(eligible))
        rets = {s: returns(closes[s]) for s in eligible}
        signals = strategy.signals(rets)
        signals["combined"] = combine(signals)
        # Candidates and retired signals, measured for the record.
        signals["momentum_20d"] = {s: sum(r[-20:]) for s, r in rets.items()}  # retired 2026-12-02
        signals["reversal_20d"] = {s: -v for s, v in signals["momentum_20d"].items()}
        signals["blend_5d_20d_rev"] = combine({"r5": strategies.reversal_5d(rets)["reversal_5d"], "r20": signals["reversal_20d"]})
        for h in HORIZONS:
            if i + h >= len(days):
                continue
            later = closes_on[days[i + h]]
            fwd = {s: later[s] / closes[s][-1] - 1 for s in eligible if s in later}
            for name, scores in signals.items():
                names = [s for s in fwd if s in scores]
                ics[(name, h)].append((i, rank_corr([scores[s] for s in names], [fwd[s] for s in names])))

    print(f"{strategy.name}, {args.period}: {days[0]} .. {days[-1]}, {len(days)} days, {mean(sizes):.0f} eligible stocks/day"
          f"{'' if args.spread else ' (no spread screen)'}")
    print(f"{'signal':14} {'h':>3} {'mean IC':>8} {'t-stat':>7} {'% days > 0':>10}")
    results: dict[str, dict[str, float]] = {}
    for (name, h), series in sorted(ics.items()):
        values = [ic for _, ic in series]
        independent = [ic for i, ic in series if i % h == 0]
        t = mean(independent) / (stdev(independent) / math.sqrt(len(independent)))
        positive = 100 * sum(v > 0 for v in values) / len(values)
        print(f"{name:14} {h:>3} {mean(values):>8.4f} {t:>7.2f} {positive:>9.0f}%")
        results[f"{name} h={h}"] = {"mean_ic": mean(values), "t_stat": t, "pct_days_positive": positive}

    print("\nmean IC at h=5 by year")
    for name in sorted({name for name, _ in ics}):
        by_year: dict[int, list[float]] = defaultdict(list)
        for i, ic in ics[(name, 5)]:
            by_year[days[i].year].append(ic)
        print(f"{name:14} " + "  ".join(f"{y}: {mean(v):+.4f}" for y, v in sorted(by_year.items())))

    settings = {"spread_screen": args.spread, "horizons": list(HORIZONS), "mean_eligible": mean(sizes)}
    log = trials.record_trial("ic", strategy, start, end, settings, results)
    print("\n" + trials.describe(log))


if __name__ == "__main__":
    main()
