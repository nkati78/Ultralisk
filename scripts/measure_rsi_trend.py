"""RSI(14) oversold entries on liquid large caps, alone and with trend rules: a portfolio simulation.

    python scripts/measure_rsi_trend.py [in_sample|validation|holdout]

Declared 2026-12-04 before any result was seen. Three variants, textbook settings, none tuned:

  rsi            buy when RSI(14) < 30; sell when RSI(14) > 70 or after 60 trading days held
  rsi_sma50_200  the same, only buying while the 50-day SMA is above the 200-day (golden cross);
                 also sells on the death cross (50-day below 200-day)
  rsi_dip_ema_turn  buy when the 9-day EMA crosses above the 21-day EMA (today, not yesterday)
                 and RSI(14) was below 30 on any of the last 10 days: buy the turn after a dip,
                 not the bottom; sells on RSI(14) > 70, the 9-day EMA crossing back below the
                 21-day, or 60 trading days held

Hypothesis: buying sharp dips (short-term reversal) in large caps beats the S&P 500, and more so
when the long-term trend is up. Expected: rsi near SPY with more drawdown; rsi_sma50_200 better
per trade than rsi but often in cash; rsi_dip_ema_turn trades more often than
rsi_sma50_200, with shorter holds (the 9/21 EMAs cross back often).

Universe each day: S&P 500 / Nasdaq-100 members with price >= $5, 20-day dollar volume >= $50M and
20-day average quoted spread <= 5 bps (Rebound's screens). Indicators use daily closes through the
previous day plus the 15:55 price as a provisional close (the last 5-minute close, scaled to the
daily series), as the live engine would just before the close; trades fill at the close
(market-on-close). RSI is Wilder's (14-day smoothing), SMAs/EMAs are of closes; all over the last
200 days plus today, so a stock needs 201 days of history. Up to 10 names, each bought with 10% of
the account's value at the time; when more qualify than slots are free, lowest RSI first (lowest RSI of the
last 10 days for rsi_dip_ema_turn); unused
slots sit in cash (no interest). Exits are checked before entries each day; a sold name can be
bought again the next day. A holding with no close (delisted) is sold at its last close. Cost: half
the 20-day average spread on each buy and sell (5 bps if unknown). Positions still open at the end
are valued at the last close. Starts with $10k.

Reported per variant: trades, trades a year, average net return per trade and vs SPY over the
same days (t-stat naive: trades overlap), win rate, days held, portfolio annual return, volatility,
Sharpe, max drawdown, average share invested, and the same for SPY; return by year. Logged to the
research trial log as one "study" holding all three variants.
"""

import argparse
import warnings
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from statistics import mean, stdev

import numpy as np

from ultralisk.backtest import periods, trials
from ultralisk.data.alpaca_history import BENCHMARK, SPREAD_KIND, AlpacaHistoryProvider, _load

MIN_PRICE, MIN_ADV, MAX_SPREAD = 5.0, 50_000_000.0, 5.0
RSI_DAYS, BUY_BELOW, SELL_ABOVE = 14, 30.0, 70.0
MAX_HOLD_DAYS = 60
SLOTS = 10
WINDOW = 200  # days of history before today that the indicators read
DEFAULT_SPREAD_BPS = 5.0
DIP_DAYS = 10  # rsi_dip_ema_turn: RSI below BUY_BELOW on any of the last DIP_DAYS days
INITIAL_CASH = 10_000.0
VARIANTS = ("rsi", "rsi_sma50_200", "rsi_dip_ema_turn")


def wilder_rsi(closes: np.ndarray, n: int = RSI_DAYS) -> np.ndarray:
    """RSI per column of a (days, symbols) close matrix, one row per day from the (n+1)-th close on."""
    diff = np.diff(closes, axis=0)
    gain, loss = np.clip(diff, 0, None), np.clip(-diff, 0, None)
    avg_gain, avg_loss = gain[:n].mean(axis=0), loss[:n].mean(axis=0)
    rows = [(avg_gain, avg_loss)]
    for k in range(n, len(diff)):
        avg_gain = (avg_gain * (n - 1) + gain[k]) / n
        avg_loss = (avg_loss * (n - 1) + loss[k]) / n
        rows.append((avg_gain, avg_loss))
    g, l = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(l == 0, 100.0, 100 - 100 / (1 + g / l))


def ema(closes: np.ndarray, n: int) -> np.ndarray:
    """EMA per column, one row per day, started from the first close."""
    a = 2 / (n + 1)
    out = np.empty_like(closes)
    out[0] = closes[0]
    for k in range(1, len(closes)):
        out[k] = out[k - 1] + a * (closes[k] - out[k - 1])
    return out


@dataclass
class Position:
    shares: float
    cost_basis: float  # cash paid, including the buy cost
    entry: int  # day index
    spy_entry: float


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    warnings.filterwarnings("ignore", "Mean of empty slice")  # stocks with no volume or spread data in a window
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    all_days = provider.trading_days(date(2015, 1, 1), end)
    daily = {d: b for d in all_days if (b := _load(provider._cache / "daily" / f"{d.isoformat()}.json.gz"))}
    days = sorted(daily)
    symbols = sorted({s for b in daily.values() for s in b})
    col = {s: i for i, s in enumerate(symbols)}
    C = np.full((len(days), len(symbols)), np.nan)
    V = np.full((len(days), len(symbols)), np.nan)
    for i, d in enumerate(days):
        for s, (c, v) in daily[d].items():
            C[i, col[s]], V[i, col[s]] = c, v
    S = np.full((len(days), len(symbols)), np.nan)  # daily average spread, bps
    for i, d in enumerate(days):
        for s, x in (provider._spreads.load(SPREAD_KIND, d) or {}).items():
            if x is not None and s in col:
                S[i, col[s]] = x
    spy = C[:, col[BENCHMARK]]

    run_days = [i for i, d in enumerate(days) if start <= d <= end and i >= WINDOW]
    print(f"{days[run_days[0]]} .. {days[run_days[-1]]}, {len(run_days)} days, {len(symbols)} symbols")

    state = {v: {"cash": INITIAL_CASH, "held": {}, "nav": [], "invested": [], "trades": []} for v in VARIANTS}
    for n, t in enumerate(run_days):
        d = days[t]
        with np.errstate(invalid="ignore", divide="ignore"):
            adv = np.nanmean(C[t - 19:t + 1] * V[t - 19:t + 1], axis=0)
            spread = np.nanmean(S[t - 19:t + 1], axis=0)
        members = {s for ix in ("SPX", "NDX") for s in provider.index_constituents(ix, d)}
        universe = np.zeros(len(symbols), dtype=bool)
        universe[[col[s] for s in members if s in col]] = True
        with np.errstate(invalid="ignore"):
            universe &= (C[t] >= MIN_PRICE) & (adv >= MIN_ADV) & (spread <= MAX_SPREAD)

        # Provisional close: the 15:55 price, scaled onto the daily (adjusted) series.
        bars = _load(provider._cache / "bars5" / f"{d.isoformat()}.json.gz") or {}
        held_any = {s for v in VARIANTS for s in state[v]["held"]}
        need = set(np.flatnonzero(universe)) | {col[s] for s in held_any}
        p = np.full(len(symbols), np.nan)
        for j in need:
            row = bars.get(symbols[j])
            if not row or np.isnan(C[t, j]):
                continue
            decide = next((b[1] for b in reversed(row[:len(row) - 1]) if b), None)
            last = next((b[1] for b in reversed(row) if b), None)
            if decide and last:
                p[j] = C[t, j] * decide / last
        hist = np.vstack([C[t - WINDOW:t], p])
        full = ~np.isnan(hist).any(axis=0)
        idx = np.flatnonzero(full)
        rsi = np.full(len(symbols), np.nan)
        dip = np.full(len(symbols), np.nan)  # lowest RSI of the last DIP_DAYS days
        up = {v: np.zeros(len(symbols), dtype=bool) for v in VARIANTS}  # trend intact (exits)
        entry = {v: np.zeros(len(symbols), dtype=bool) for v in VARIANTS}
        if len(idx):
            h = hist[:, idx]
            series = wilder_rsi(h)
            rsi[idx] = series[-1]
            dip[idx] = series[-DIP_DAYS:].min(axis=0)
            fast, slow = ema(h, 9), ema(h, 21)
            up["rsi"][idx] = True
            up["rsi_sma50_200"][idx] = h[-50:].mean(axis=0) > h[-200:].mean(axis=0)
            up["rsi_dip_ema_turn"][idx] = fast[-1] > slow[-1]
            crossed = (fast[-1] > slow[-1]) & (fast[-2] <= slow[-2])
            for v in ("rsi", "rsi_sma50_200"):
                entry[v][idx] = up[v][idx] & (series[-1] < BUY_BELOW)
            entry["rsi_dip_ema_turn"][idx] = crossed & (dip[idx] < BUY_BELOW)

        for v in VARIANTS:
            st = state[v]
            held: dict[str, Position] = st["held"]
            for s in list(held):
                j = col[s]
                pos = held[s]
                if np.isnan(C[t, j]):  # no trade today: delisted, sell at the last close
                    last = C[:t, j][~np.isnan(C[:t, j])][-1]
                    reason = "no price"
                else:
                    last = C[t, j]
                    reason = None
                    if not np.isnan(rsi[j]) and rsi[j] > SELL_ABOVE:
                        reason = "rsi"
                    elif v != "rsi" and full[j] and not up[v][j]:
                        reason = "trend"
                    elif t - pos.entry >= MAX_HOLD_DAYS:  # day indices are consecutive trading days
                        reason = "time"
                if reason is None:
                    continue
                cost = (spread[j] if not np.isnan(spread[j]) else DEFAULT_SPREAD_BPS) / 2 / 1e4
                proceeds = pos.shares * last * (1 - cost)
                st["cash"] += proceeds
                st["trades"].append((pos.entry, t, proceeds / pos.cost_basis - 1, spy[t] / pos.spy_entry - 1, reason))
                del held[s]

            nav = st["cash"] + sum(pos.shares * C[t, col[s]] for s, pos in held.items())
            rank = dip if v == "rsi_dip_ema_turn" else rsi
            candidates = [j for j in np.flatnonzero(universe & entry[v]) if symbols[j] not in held]
            for j in sorted(candidates, key=lambda j: rank[j])[:SLOTS - len(held)]:
                budget = min(nav / SLOTS, st["cash"])
                if budget <= 1:
                    break
                cost = (spread[j] if not np.isnan(spread[j]) else DEFAULT_SPREAD_BPS) / 2 / 1e4
                held[symbols[j]] = Position(budget * (1 - cost) / C[t, j], budget, t, spy[t])
                st["cash"] -= budget
            value = sum(pos.shares * C[t, col[s]] for s, pos in held.items())
            st["nav"].append(st["cash"] + value)
            st["invested"].append(value / (st["cash"] + value))
        if n % 250 == 0:
            print(f"  {d}", flush=True)

    last_t = run_days[-1]
    spy_ret = np.diff(spy[run_days]) / spy[run_days][:-1]
    results: dict[str, dict[str, float]] = {}
    print(f"\n{'variant':>14} {'trades':>6} {'/yr':>5} {'net/trade':>9} {'vs SPY':>7} {'t':>5} {'win':>5} {'days':>5} | "
          f"{'annual':>7} {'vol':>6} {'Sharpe':>6} {'maxDD':>6} {'invested':>8}")
    years = len(run_days) / 252
    for v in VARIANTS:
        st = state[v]
        for s, pos in st["held"].items():  # still open: value at the last close
            j = col[s]
            px = C[:last_t + 1, j][~np.isnan(C[:last_t + 1, j])][-1]
            st["trades"].append((pos.entry, last_t, pos.shares * px / pos.cost_basis - 1, spy[last_t] / pos.spy_entry - 1, "open"))
        tr = st["trades"]
        rets = [r for _, _, r, _, _ in tr]
        excess = [r - b for _, _, r, b, _ in tr]
        held_days = [b - a for a, b, *_ in tr]
        nav = np.array(st["nav"])
        daily_ret = np.diff(nav) / nav[:-1]
        annual = (nav[-1] / INITIAL_CASH) ** (1 / years) - 1
        vol = float(np.std(daily_ret) * math.sqrt(252))
        sharpe = float(np.mean(daily_ret) / np.std(daily_ret) * math.sqrt(252)) if np.std(daily_ret) > 0 else float("nan")
        max_dd = float(np.min(nav / np.maximum.accumulate(nav) - 1))
        t_ex = mean(excess) / (stdev(excess) / math.sqrt(len(excess))) if len(excess) > 1 else float("nan")
        reasons = defaultdict(int)
        for *_, reason in tr:
            reasons[reason] += 1
        r = {
            "trades": len(tr), "trades_per_year": len(tr) / years,
            "net_return_per_trade": mean(rets) if rets else float("nan"),
            "excess_vs_spy_per_trade": mean(excess) if excess else float("nan"), "excess_t_naive": t_ex,
            "win_rate": float(np.mean([x > 0 for x in rets])) if rets else float("nan"),
            "avg_days_held": mean(held_days) if held_days else float("nan"),
            "annual_return": annual, "annual_vol": vol, "sharpe": sharpe, "max_drawdown": max_dd,
            "avg_invested": float(np.mean(st["invested"])),
            **{f"exits_{k}": c for k, c in reasons.items()},
        }
        by_year: dict[int, list[float]] = defaultdict(list)
        for k, x in enumerate(daily_ret, 1):
            by_year[days[run_days[k]].year].append(x)
        r |= {f"return_{y}": float(np.prod([1 + x for x in xs]) - 1) for y, xs in by_year.items()}
        results[v] = r
        print(f"{v:>14} {len(tr):>6} {len(tr) / years:>5.0f} {r['net_return_per_trade']:>9.2%} {r['excess_vs_spy_per_trade']:>7.2%} "
              f"{t_ex:>5.1f} {r['win_rate']:>5.0%} {r['avg_days_held']:>5.1f} | {annual:>7.1%} {vol:>6.1%} {sharpe:>6.2f} "
              f"{max_dd:>6.1%} {r['avg_invested']:>8.0%}")

    spy_nav = spy[run_days] / spy[run_days[0]]
    spy_annual = spy_nav[-1] ** (1 / years) - 1
    spy_sharpe = float(np.mean(spy_ret) / np.std(spy_ret) * math.sqrt(252))
    spy_dd = float(np.min(spy_nav / np.maximum.accumulate(spy_nav) - 1))
    print(f"{'SPY':>14} {'':>6} {'':>5} {'':>9} {'':>7} {'':>5} {'':>5} {'':>5} | {spy_annual:>7.1%} "
          f"{np.std(spy_ret) * math.sqrt(252):>6.1%} {spy_sharpe:>6.2f} {spy_dd:>6.1%} {'100%':>8}")
    spy_years: dict[int, list[float]] = defaultdict(list)
    for k, x in enumerate(spy_ret, 1):
        spy_years[days[run_days[k]].year].append(x)
    results["SPY"] = {"annual_return": spy_annual, "sharpe": spy_sharpe, "max_drawdown": spy_dd,
                      **{f"return_{y}": float(np.prod([1 + x for x in xs]) - 1) for y, xs in spy_years.items()}}

    year_list = sorted(spy_years)
    print("\nReturn by year")
    print(f"{'':>14} " + " ".join(f"{y:>7}" for y in year_list))
    for name, r in results.items():
        print(f"{name:>14} " + " ".join(f"{r.get(f'return_{y}', float('nan')):>7.1%}" for y in year_list))
    for v in VARIANTS:
        print(f"{v}: exits " + ", ".join(f"{k[6:]} {c}" for k, c in results[v].items() if k.startswith("exits_")))

    settings = {"variants": list(VARIANTS), "rsi_days": RSI_DAYS, "buy_below": BUY_BELOW, "sell_above": SELL_ABOVE,
                "max_hold_days": MAX_HOLD_DAYS, "dip_days": DIP_DAYS, "ema_turn": [9, 21], "slots": SLOTS, "window": WINDOW, "universe": "SPX+NDX",
                "min_price": MIN_PRICE, "min_adv_usd": MIN_ADV, "max_spread_bps": MAX_SPREAD,
                "fill": "close, decided on the 15:55 price", "cost": "half the 20-day average spread per side"}
    log = trials.record_trial("study", "rsi_oversold_trend", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
