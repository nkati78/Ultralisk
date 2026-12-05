"""Monthly momentum ranking on liquid large caps, bought at once or on pullbacks: a portfolio simulation.

    python scripts/measure_momentum_pullback.py [in_sample|validation|holdout]

Declared 2026-12-04 before any result was seen. The ranking: smooth momentum plus residual 12-1
momentum (the z-score sum of the two best signals of the ten-signal study, defined exactly as in
measure_signals.py), computed on the previous close, over the screened universe (S&P 500 /
Nasdaq-100 members, price >= $5, 20-day dollar volume >= $50M, 20-day spread <= 5 bps). On the
first trading day of each month the top 10 form the buy list. Two variants:

  momentum_monthly   at the first close of the month, sell holdings off the list and buy every
                     list name not held
  momentum_pullback  the same sells; a list name not held is bought at the first close (that day
                     or later in the month) when its RSI(2) is below 20

Hypothesis: momentum is a slow edge (months); buying a name on a short dip gets a better price
on a stock wanted anyway. Expected: momentum_monthly about level with SPY (the signals were weak:
IC ~0.01); momentum_pullback slightly better per name bought, but holding fewer names (strong
names may not dip), so total return close to momentum_monthly. The difference between the two is
what the pullback rule adds.

Each buy uses 10% of the account's value at the time (holdings are not rebalanced while on the
list); unused money sits in cash (no interest). RSI(2) uses closes through the previous day plus
the 15:55 price; trades fill at the close (market-on-close). A holding with no close (delisted, or a price break
in price_breaks.csv: a new security from that day)
is sold at its last close. Cost: half the 20-day average spread per side (5 bps if unknown).
Starts with $10k; compared with SPY. Logged as one "study" holding both variants.
"""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from measure_signals import WINDOW, signals_at, zscore  # noqa: E402
from study_data import DEFAULT_SPREAD_BPS, load_daily, nav_stats, provisional, returns_by_year, wilder_rsi  # noqa: E402

from ultralisk.backtest import periods, trials  # noqa: E402
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider  # noqa: E402

LIST_SIZE = 10
RSI_DAYS, PULLBACK_BELOW = 2, 20.0
INITIAL_CASH = 10_000.0
VARIANTS = ("momentum_monthly", "momentum_pullback")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("period", nargs="?", default="in_sample", choices=["in_sample", "validation", "holdout"])
    args = parser.parse_args()
    start, end = getattr(periods, args.period.upper())

    provider = AlpacaHistoryProvider.from_env()
    data = load_daily(provider, end)
    C, V, col, symbols = data.C, data.V, data.col, data.symbols
    with np.errstate(divide="ignore", invalid="ignore"):
        R = np.vstack([np.full(len(symbols), np.nan), np.log(C[1:] / C[:-1])])
    m = R[:, col[BENCHMARK]]
    spy = C[:, col[BENCHMARK]]

    run = [t for t, d in enumerate(data.days) if start <= d <= end and t - 1 >= WINDOW]
    print(f"{data.days[run[0]]} .. {data.days[run[-1]]}, {len(run)} days")

    state = {v: {"cash": INITIAL_CASH, "held": {}, "nav": [], "invested": [], "buys": 0, "list_filled": []} for v in VARIANTS}
    buy_list: list[int] = []
    for t in run:
        new_month = t == run[0] or data.days[t].month != data.days[t - 1].month
        screened, spread = data.screened(provider, t)
        if new_month:
            prev_screened, _ = data.screened(provider, t - 1)
            with np.errstate(divide="ignore", invalid="ignore"):
                sig = signals_at(t - 1, C, V, R, m)
            score = zscore(np.where(prev_screened, sig["smooth_mom"], np.nan)) + zscore(np.where(prev_screened, sig["resid_mom_12_1"], np.nan))
            ok = np.flatnonzero(~np.isnan(score))
            buy_list = list(ok[np.argsort(-score[ok])][:LIST_SIZE])
        held_cols = {j for v in VARIANTS for j in state[v]["held"]}
        p = provisional(provider, data, t, set(buy_list) | held_cols)
        rsi = np.full(len(symbols), np.nan)
        for j in buy_list:
            hist = np.append(C[t - RSI_DAYS * 10:t, j], p[j])
            if not np.isnan(hist).any():
                rsi[j] = wilder_rsi(hist[:, None], RSI_DAYS)[-1, 0]

        for v in VARIANTS:
            st = state[v]
            held: dict[int, float] = st["held"]  # column -> shares
            for j in list(held):
                gone = np.isnan(C[t, j])
                if gone or (new_month and j not in buy_list):
                    price = C[:t, j][~np.isnan(C[:t, j])][-1] if gone else C[t, j]
                    half = (spread[j] if not np.isnan(spread[j]) else DEFAULT_SPREAD_BPS) / 2 / 1e4
                    st["cash"] += held.pop(j) * price * (1 - half)
            nav = st["cash"] + sum(sh * C[t, j] for j, sh in held.items())
            for j in buy_list:
                if j in held or np.isnan(C[t, j]):
                    continue
                if v == "momentum_monthly" and not new_month:
                    continue
                if v == "momentum_pullback" and not (rsi[j] < PULLBACK_BELOW):
                    continue
                budget = min(nav / LIST_SIZE, st["cash"])
                if budget <= 1:
                    break
                half = (spread[j] if not np.isnan(spread[j]) else DEFAULT_SPREAD_BPS) / 2 / 1e4
                held[j] = budget * (1 - half) / C[t, j]
                st["cash"] -= budget
                st["buys"] += 1
            value = sum(sh * C[t, j] for j, sh in held.items())
            st["nav"].append(st["cash"] + value)
            st["invested"].append(value / (st["cash"] + value))
            st["list_filled"].append(sum(j in held for j in buy_list) / max(len(buy_list), 1))
        if run.index(t) % 250 == 0:
            print(f"  {data.days[t]}", flush=True)

    years = len(run) / 252
    run_days = [data.days[t] for t in run]
    results: dict[str, dict[str, float]] = {}
    navs = {v: np.array(state[v]["nav"]) for v in VARIANTS}
    navs["SPY"] = spy[run] / spy[run[0]]
    for v in VARIANTS:
        st = state[v]
        results[v] = {**nav_stats(navs[v]), "buys_per_year": st["buys"] / years, "avg_invested": float(np.mean(st["invested"])),
                      "avg_list_held": float(np.mean(st["list_filled"]))}
    results["SPY"] = nav_stats(navs["SPY"])
    print(f"\n{'':>18} {'annual':>7} {'vol':>6} {'Sharpe':>6} {'maxDD':>7} {'buys/yr':>7} {'invested':>8} {'list held':>9}")
    for name, r in results.items():
        extra = f"{r['buys_per_year']:>7.0f} {r['avg_invested']:>8.0%} {r['avg_list_held']:>9.0%}" if name != "SPY" else ""
        print(f"{name:>18} {r['annual_return']:>7.1%} {r['annual_vol']:>6.1%} {r['sharpe']:>6.2f} {r['max_drawdown']:>7.1%} {extra}")
    by_year = {name: returns_by_year(run_days, nav) for name, nav in navs.items()}
    years_list = sorted(by_year["SPY"])
    print("\nReturn by year")
    print(f"{'':>18} " + " ".join(f"{y:>6}" for y in years_list))
    for name, ys in by_year.items():
        print(f"{name:>18} " + " ".join(f"{ys[y]:>6.1%}" for y in years_list))
        results[name] |= {f"return_{y}": x for y, x in ys.items()}

    settings = {"variants": list(VARIANTS), "ranking": "z(smooth_mom) + z(resid_mom_12_1), previous close", "list_size": LIST_SIZE,
                "rebalance": "first trading day of the month", "rsi_days": RSI_DAYS, "pullback_below": PULLBACK_BELOW,
                "universe": "SPX+NDX screened", "fill": "close, decided on the 15:55 price", "cost": "half the 20-day average spread per side"}
    log = trials.record_trial("study", "momentum_pullback", start, end, settings, results)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
