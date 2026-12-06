"""Intraday VWAP reversion on the index ETFs (SPY, QQQ): fade moves far from the day's VWAP.

    python scripts/measure_vwap_reversion.py [in_sample|validation|holdout]

Declared 2026-12-04 before any result was seen. From 1-minute bars (market/stocks/bars1): VWAP since
the open uses the typical price (high + low + close) / 3 weighted by volume; the band width sigma
is the volume-weighted standard deviation of the typical price around that VWAP, since the open
(the usual "VWAP bands"). Rules, per ETF, one position at a time:

  enter long when a bar closes below VWAP - 2 sigma (short when above VWAP + 2 sigma, in the
  long_short variant); only from 10:00 (sigma needs half an hour to settle) until 30 minutes
  before the close; decide at a bar's close, fill at the next bar's open
  exit when a bar closes back at or beyond VWAP (fill at the next bar's open), else at the day's
  last 1-minute close; flat overnight; can enter again after an exit

Hypothesis: large orders worked through the day push the price away from the average traded
price for a while; liquidity providers and VWAP-benchmarked funds pull it back. Expected: a
small positive gross edge per trade (1-3 bps), a high win rate, losses concentrated on trend
days (the market walks away from VWAP and never returns), close to zero after costs. The
intraday momentum study predicts the opposite late in the day: at most one can hold.

Cost per round trip: the ETF's average quoted spread over the 20 days before. Reported per ETF
and variant: trades a day, gross and net bps per trade, t over days (each day's summed net),
win rate, the return of trading 100% of capital per trade (annualized), Sharpe of daily P&L, by
year, and by day type (trend days = the top third of |open-to-close return|). Logged as one
"study".
"""

import argparse
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from study_data import minute_bars, t_stat  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import MINUTE_ETFS, SPREAD_KIND, AlpacaHistoryProvider  # noqa: E402

BAND = 2.0
FIRST_ENTRY_BAR = 30  # 10:00
LAST_ENTRY_BARS_BEFORE_CLOSE = 30
VARIANTS = ("long_only", "long_short")


def day_trades(row: list, long_short: bool) -> list[tuple[float, int]]:
    """(gross return, direction) per trade for one ETF-day."""
    n = len(row)
    o = np.array([b[0] if b else np.nan for b in row])
    h = np.array([b[1] if b else np.nan for b in row])
    lo = np.array([b[2] if b else np.nan for b in row])
    c = np.array([b[3] if b else np.nan for b in row])
    v = np.array([b[4] if b else 0.0 for b in row])
    tp = np.nan_to_num((h + lo + c) / 3)
    cv = np.cumsum(v)
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap = np.cumsum(tp * v) / cv
        sigma = np.sqrt(np.maximum(np.cumsum(tp * tp * v) / cv - vwap ** 2, 0))
    last_close = c[~np.isnan(c)][-1]
    trades: list[tuple[float, int]] = []
    side, entry = 0, 0.0
    for k in range(FIRST_ENTRY_BAR, n - 1):
        if np.isnan(c[k]) or np.isnan(o[k + 1]):
            continue
        if side == 0 and k < n - LAST_ENTRY_BARS_BEFORE_CLOSE:
            if c[k] < vwap[k] - BAND * sigma[k]:
                side, entry = 1, o[k + 1]
            elif long_short and c[k] > vwap[k] + BAND * sigma[k]:
                side, entry = -1, o[k + 1]
        elif side and ((side == 1 and c[k] >= vwap[k]) or (side == -1 and c[k] <= vwap[k])):
            trades.append((side * (o[k + 1] / entry - 1), side))
            side = 0
    if side:
        trades.append((side * (last_close / entry - 1), side))
    return trades


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    days = provider.trading_days(start, end)
    spread_days = provider.trading_days(date(2016, 3, 1), end)
    spreads = {d: provider._spreads.load(SPREAD_KIND, d) or {} for d in spread_days}
    pos = {d: i for i, d in enumerate(spread_days)}

    # (etf, variant) -> per day: (day, [net bps per trade], [gross bps], trend day flag)
    out: dict[tuple[str, str], list[tuple[date, list[float], list[float], float]]] = defaultdict(list)
    for d in days:
        bars = minute_bars(provider, d)
        if bars is None:
            continue
        for e in MINUTE_ETFS:
            row = bars.get(e)
            if not row:
                continue
            past = [x for p in spread_days[max(pos[d] - 20, 0):pos[d]] if (x := spreads[p].get(e)) is not None]
            if not past:
                continue
            cost = float(np.mean(past))
            closes = [b[3] for b in row if b]
            opens = [b[0] for b in row if b]
            move = abs(closes[-1] / opens[0] - 1)
            for v in VARIANTS:
                tr = day_trades(row, v == "long_short")
                out[(e, v)].append((d, [g * 1e4 - cost for g, _ in tr], [g * 1e4 for g, _ in tr], move))

    results: dict[str, dict[str, float]] = {}
    print(f"VWAP reversion, {start} .. {end}; band {BAND} sigma; bps per trade; cost = 20-day average spread per round trip\n")
    print(f"{'':>15} {'trades/day':>10} {'gross':>6} {'net':>6} {'t(day)':>6} {'win':>5} {'%/yr':>6} {'Sharpe':>6} | {'trend days net':>14} {'other net':>9}")
    for (e, v), rows in out.items():
        net = [x for _, ns, _, _ in rows for x in ns]
        gross = [x for _, _, gs, _ in rows for x in gs]
        daily = np.array([sum(ns) for _, ns, _, _ in rows])  # bps of capital per day, fully used per trade
        cut = np.quantile([m for *_, m in rows], 2 / 3)
        trend = [x for _, ns, _, m in rows if m >= cut for x in ns]
        other = [x for _, ns, _, m in rows if m < cut for x in ns]
        r = {
            "trades_per_day": len(net) / len(rows), "gross_bps": float(np.mean(gross)) if gross else float("nan"),
            "net_bps": float(np.mean(net)) if net else float("nan"), "t_daily": t_stat(daily),
            "win_rate": float(np.mean([x > 0 for x in net])) if net else float("nan"),
            "annual_return": float(daily.mean() * 252 / 1e4), "sharpe": float(daily.mean() / daily.std() * np.sqrt(252)) if daily.std() > 0 else float("nan"),
            "trend_days_net_bps": float(np.mean(trend)) if trend else float("nan"), "other_days_net_bps": float(np.mean(other)) if other else float("nan"),
        }
        by_year: dict[int, list[float]] = defaultdict(list)
        for (d, ns, _, _), x in zip(rows, daily):
            by_year[d.year].append(float(x))
        r |= {f"daily_bps_{y}": float(np.mean(xs)) for y, xs in by_year.items()}
        results[f"{e}_{v}"] = r
        print(f"{e + ' ' + v:>15} {r['trades_per_day']:>10.2f} {r['gross_bps']:>6.2f} {r['net_bps']:>6.2f} {r['t_daily']:>6.1f} {r['win_rate']:>5.0%} "
              f"{r['annual_return']:>6.1%} {r['sharpe']:>6.2f} | {r['trend_days_net_bps']:>14.2f} {r['other_days_net_bps']:>9.2f}")
        print(f"{'':>15} net bps a day by year: " + "  ".join(f"{y} {np.mean(xs):+.1f}" for y, xs in sorted(by_year.items())))

    settings = {"etfs": list(MINUTE_ETFS), "variants": list(VARIANTS), "band_sigma": BAND, "first_entry": "10:00",
                "last_entry": "30 minutes before the close", "exit": "back at VWAP, else the close",
                "fill": "next 1-minute bar's open", "cost": "20-day average quoted spread per round trip"}
    log = trials.record_trial("study", "vwap_reversion_etf", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
