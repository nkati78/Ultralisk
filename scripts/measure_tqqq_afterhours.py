"""TQQQ Tidewater with the noise bands kept running after the close, able to sell the overnight hold (stock trial 47).

    python scripts/download_extended_hours.py --symbol TQQQ --times 08:29,08:31,16:30,17:00,17:30,18:00,18:30,19:00,19:30
    python scripts/measure_tqqq_afterhours.py [--start 2016-04-01] [--end 2025-12-31]

Declared 2026-12-14 before any result was seen; the idea and the choice "bands can exit the hold" are
the user's. Tidewater's day trading follows QQQ out of its usual range (noise momentum) until 15:59,
then holds TQQQ long overnight whatever the day did. Hypothesis: a move that breaks down through the lower
band keeps going after the close too, so the hold should be out on nights when QQQ trades below the lower
band after hours, and back in when it recovers.

Rules: the hold is bought as now (TQQQ worth 100% of equity, first trade of the session's last minute).
After-hours checks at 16:30, 17:00 ... 19:30 ET (7 checks, the regular rule's 30-minute rhythm; none on
early-close days, whose after-hours session ends at 17:00). Each check reads QQQ's last trade before it
(from 09:30 on, so a quiet after-hours carries the last price forward) against the lower band extended
past the close with the regular rule's definition: min(today's open, yesterday's close) x (1 - noise),
noise = the average over the previous 14 sessions of |QQQ's last trade before that time / that day's open
- 1|. Below it: sell the hold (flat; no after-hours shorts). Flat and back at or above it: buy the hold
back with all equity. Fills at the first TQQQ trade from the check until the next check (20:00 after the
last); none: nothing happens at that check. Whatever is held after 19:30 is kept and sold the next morning
at 07:00 (trial 42's exit), or 09:30 for reference. Costs: half TQQQ's quoted spread at every trade, the
median over the previous 20 sampled days at that time (after-hours samples at each check time, every 2nd
trading day). Day leg = TQQQ Tidewater flat overnight, as trial 42.

Expected (before running): the hold is sold mainly on nights the session ended below the lower band (the
day rule was short into the close), perhaps 10-20% of nights, and rarely otherwise (after-hours moves seldom
reach a band set by a whole day's typical range). The overnight drift is broad, so out on those nights the
hold misses about its average return there, plus after-hours spreads (several bps on TQQQ): compounded
return 3-7 points below the plain 07:00 exit (69%), Sharpe within 0.05, worst drawdown a little smaller.
Pass (per the user's judging on real return): compounded annual return above the plain 07:00 exit's in the
same run, Sharpe no more than 0.2 below it.

Output also saved to <data dir>/research/trial47_afterhours.txt.
"""

import argparse
import io
from contextlib import redirect_stdout
from datetime import date, time
from functools import cache

import numpy as np

from overnight import OPEN, Minutes, Spreads, day_leg, line, minute_after, passes, stats, year_table
from ultralisk.backtest import trials
from ultralisk.data.paths import DataPaths

SYMBOL, SIGNAL = "TQQQ", "QQQ"
CHECKS = [time(16, 30), time(17), time(17, 30), time(18), time(18, 30), time(19), time(19, 30)]
END = time(20)
BAND_DAYS = 14
SEVEN = time(7)


def run(start: date, end: date) -> None:
    qqq, tqqq = Minutes(SIGNAL, start, end), Minutes(SYMBOL, start, end)
    spreads = Spreads(SYMBOL, set())
    leg = day_leg(start, end)
    days = leg.days
    regular = {d: leg.close[d] == time(16) for d in days}

    def session(day: date) -> tuple[float, float] | None:
        """QQQ's first regular-session trade and last regular-session close."""
        first = qqq.first_trade(day, OPEN, leg.close[day])
        last = qqq.last_close(day, leg.close[day], since=OPEN)
        return (first[1], last[1]) if first and last else None

    sessions = {d: session(d) for d in days}

    @cache
    def last_price(day: date, before: time) -> float | None:
        hit = qqq.last_close(day, before, since=OPEN)
        return hit[1] if hit else None

    def sale(day: date, exit_at: time) -> tuple[time, float] | None:
        return tqqq.first_trade(day, exit_at, OPEN) or tqqq.first_trade(day, OPEN, leg.close[day])

    def nightly(i: int, use_bands: bool, exit_at: time) -> tuple[float, int, int, float] | None:
        """Overnight multiplier - 1, after-hours sales, re-buys and cost paid, for the night after days[i-1]."""
        prev, day = days[i - 1], days[i]
        buy = tqqq.first_trade(prev, minute_after(leg.close[prev], -1), leg.close[prev])
        cost = spreads.half(prev, time(15, 59))
        if buy is None or cost is None:
            return None
        value, paid, sells, rebuys = 1 / (buy[1] * (1 + cost)), cost, 0, 0  # shares per $1; cash when flat
        cash, long = 0.0, True
        history = [d for d in days[max(0, i - 1 - BAND_DAYS):i - 1] if sessions[d]]
        today, yesterday = sessions[prev], sessions[days[i - 2]] if i >= 2 else None
        if use_bands and regular[prev] and today and yesterday and len(history) == BAND_DAYS:
            for k, at in enumerate(CHECKS):
                moves = [abs(p / sessions[d][0] - 1) for d in history if (p := last_price(d, at)) is not None]
                price = last_price(prev, at)
                if not moves or price is None:
                    continue
                lower = min(today[0], yesterday[1]) * (1 - sum(moves) / len(moves))
                if long == (price >= lower):
                    continue
                fill = tqqq.first_trade(prev, at, CHECKS[k + 1] if k + 1 < len(CHECKS) else END)
                c = spreads.half(prev, at)
                if fill is None or c is None:
                    continue
                if long:
                    cash, long, sells = value * fill[1] * (1 - c), False, sells + 1
                else:
                    value, long, rebuys = cash / (fill[1] * (1 + c)), True, rebuys + 1
                paid += c
        if not long:
            return cash - 1, sells, rebuys, paid
        sold = sale(day, exit_at)
        c = spreads.half(day, SEVEN if sold and sold[0] < OPEN else OPEN)
        if sold is None or c is None:
            return None
        return value * sold[1] * (1 - c) - 1, sells, rebuys, paid + c

    results: dict[str, dict] = {}
    for name, use_bands, exit_at in [("07:00", False, SEVEN), ("bands_07:00", True, SEVEN),
                                     ("09:30", False, OPEN), ("bands_09:30", True, OPEN)]:
        overnight = np.zeros(len(days))
        sells = rebuys = skipped = 0
        out_nights: list[int] = []
        costs = 0.0
        for i in range(1, len(days)):
            r = nightly(i, use_bands, exit_at)
            if r is None:
                skipped += 1
                continue
            overnight[i], s, b, c = r
            sells, rebuys, costs = sells + s, rebuys + b, costs + c
            if s:
                out_nights.append(i)
        extra = {"after_hours_sales": sells, "rebuys": rebuys, "nights_with_a_sale": len(out_nights),
                 "nights_skipped": skipped, "cost_per_year": costs / len(days) * 252}
        results[name] = stats(days, leg.returns + overnight, overnight) | extra
        print(line(name, results[name]) + f"  cost {extra['cost_per_year']:5.1%}/yr  nights sold {len(out_nights)}"
              f"  sales {sells}  rebuys {rebuys}  skipped {skipped}")
        if name == "bands_07:00":
            banded_nights = out_nights
    results["SPY"] = stats(days, leg.spy)
    print(line("SPY", results["SPY"]))

    plain = {i: r[0] for i in range(1, len(days)) if (r := nightly(i, False, SEVEN))}
    x = np.array([plain[i] for i in banded_nights if i in plain])
    print(f"\nplain hold on the {len(x)} nights the bands sold: mean {x.mean() * 1e4:.1f} bps, "
          f"{(x > 0).mean():.0%} up (all nights: {np.mean(list(plain.values())) * 1e4:.1f} bps)")
    results["missed_nights_mean_bps"] = float(x.mean() * 1e4) if len(x) else None
    print()
    print(year_table(results, ["07:00", "bands_07:00", "SPY"]))

    ok = passes(results["bands_07:00"], results["07:00"])
    t, b = results["bands_07:00"], results["07:00"]
    print(f"\nbands vs plain (07:00 exit): {t['compounded_annual']:.1%} vs {b['compounded_annual']:.1%}/yr, Sharpe {t['sharpe']:.2f} vs {b['sharpe']:.2f}: "
          f"{'PASS' if ok else 'FAIL'}")
    settings = {"symbol": SYMBOL, "signal": SIGNAL, "checks": [c.strftime("%H:%M") for c in CHECKS], "band_days": BAND_DAYS,
                "morning_exit": "07:00", "after_hours_shorts": False, "spread_days": 20, "initial_cash": 10_000.0, "passed": ok}
    log = trials.record_trial("study", "tidewater_qqq_to_tqqq_afterhours_bands", days[0], days[-1], settings, results)
    print(trials.describe(log))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    args = parser.parse_args()
    out = io.StringIO()
    with redirect_stdout(out):
        run(args.start, args.end)
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / "trial47_afterhours.txt").write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
