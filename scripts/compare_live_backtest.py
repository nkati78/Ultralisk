"""Live trading next to the backtest engine over the same days (a check, not a trial: nothing is chosen from it).

    python scripts/compare_live_backtest.py [--start 2026-12-29] [--end YYYY-MM-DD]

For each real-money day of `LIVE_STRATEGY` in `runs/stocks/decisions/<day>.jsonl` (dry runs and tagged journals
skipped): the engine's check-by-check bands, decision and fill from the cache (Alpaca SIP, adjusted)
beside the live run's (the broker's prices), the 07:00 sale and the 15:59 buy, then each day's return both ways:
live = close equity / the previous close's (the first day from its starting equity), engine = `run_noise_backtest`
from the first day, flat at its start, its overnight hold scaled to the fraction of equity live held that night
(`--max-hold-shares`).
Fills come from `runs/stocks/fills/<day>.json`. Needs the cache topped up to `--end`
(`scripts/update_market_data.py`). The engine sizes from its own equity ($10k at the start), so compare returns,
not dollars; live longs are whole shares, the engine's fractional.
"""

import argparse
import json
from datetime import date, datetime

from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.backtest.study import StudyHooks
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.extended import ExtendedHours
from ultralisk.data.paths import DataPaths
from ultralisk.pipeline import noise
from ultralisk.strategies import LIVE_STRATEGY, STRATEGIES

FIRST_LIVE = date(2026, 12, 29)  # at Schwab; the days before, at the first broker, are archived
START_EQUITY = 9998.60  # Schwab's, at the 2026-12-28 close
CHECK_MINUTE = {f"{9 + (30 + k) // 60:02}:{(30 + k) % 60:02}": k for k in range(390)}  # "HH:MM" -> minutes since 09:30


def journal(runs, day: date) -> list[dict]:
    path = runs / "decisions" / f"{day}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def held_overnight(runs, day: date) -> float:
    """The fraction of equity live held over `day`'s night."""
    line = next((x for x in reversed(journal(runs, day)) if x.get("overnight_target") is not None), None)
    return line["overnight_target"] * line["price"] / line["equity"] if line else 0.0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=FIRST_LIVE)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    strategy = STRATEGIES[LIVE_STRATEGY]
    provider = AlpacaHistoryProvider.from_env()
    runs = DataPaths().runs("stocks")
    days = [d for d in provider.trading_days(args.start, args.end or date.today()) if journal(runs, d)]
    days = [d for d in days if not any(line.get("dry_run") for line in journal(runs, d))]
    result = run_noise_backtest(provider, strategy, days[0], days[-1],
                                study=StudyHooks(overnight_scale=lambda day: held_overnight(runs, day)))
    engine = {r.day: r for r in result.daily}

    warmup = provider.trading_days(date(days[0].year - 1, 1, 1), days[0])[:-1]
    history = [s for d in warmup[-strategy.history_days:] if (s := noise.Session.from_rows(provider.minute_rows(strategy.symbol, d) or []))]
    extended = ExtendedHours()
    previous_equity, side = None, 0
    totals = {"live": 1.0, "engine": 1.0}
    for day in days:
        lines = journal(runs, day)
        fills = {f["id"]: f for f in json.loads(p.read_text())} if (p := runs / "fills" / f"{day}.json").exists() else {}
        rows = provider.minute_rows(strategy.symbol, day)
        session = noise.Session.from_rows(rows)
        levels = noise.premarket_levels(strategy, history[-strategy.history_days:])
        trows = provider.minute_rows(strategy.traded, day)
        print(f"\n{day}  engine: prev close {levels.prev_close}, open {session.open}, daily vol {levels.daily_vol:.4%}, size {levels.size:.4f}")
        for line in lines:
            at = datetime.fromisoformat(line["time"]).strftime("%H:%M")
            orders = [f"{o['quantity']:+.0f} @ {fills[o['order_id']]['fill_price'] if o.get('order_id') in fills else o.get('price')}"
                      for o in line.get("orders", [])]
            if line.get("premarket_sale"):
                engine_sale = extended.sale_rebased(strategy.traded, day, strategy.overnight_exit, trows[0][0] if trows and trows[0] else None)
                print(f"  07:00 sale  live bid {line.get('bid')}, {', '.join(orders) or 'no order'} | engine "
                      + (f"first pre-market trade {engine_sale[0]} (cost {engine_sale[1]:.2f} bps)" if engine_sale else "no pre-market trade"))
            elif "upper" in line:
                k = CHECK_MINUTE[at] - 1
                upper, lower = noise.bands(levels, session.open, k)
                price = session.closes[k]
                vwap = noise.vwap(rows[:k + 1]) or price
                new = noise.decide(side, price, upper, lower, vwap, strategy.long_short)
                fill = next((r[0] for r in trows[k + 1:] if r), None)
                flag = "" if new == line["new_side"] else "   <-- differs"
                print(f"  {at}  bands live {line['lower']:.4f}/{line['upper']:.4f} engine {lower:.4f}/{upper:.4f} | QQQ live "
                      f"{line['price']} engine {price} | side live {line['side']:+d}->{line['new_side']:+d} engine {side:+d}->{new:+d}"
                      + (f" | TQQQ live {', '.join(orders)} engine fill {fill}" if orders or new != side else "") + flag)
                side = new
            elif line.get("flatten"):
                print(f"  15:59 buy   live {', '.join(orders)} (target {line.get('overnight_target')}) | engine fill "
                      f"{next((r[0] for r in reversed(trows) if r), None)} (fractional, the same share of its equity)")
                side = 0
            elif line.get("close"):
                start = previous_equity if previous_equity is not None else START_EQUITY
                live_ret = line["equity"] / start - 1
                engine_ret = engine[day].daily_return
                totals["live"] *= 1 + live_ret
                totals["engine"] *= 1 + engine_ret
                print(f"  day: live {live_ret:+.4%} (equity {start} -> {line['equity']}) | engine {engine_ret:+.4%} "
                      f"| gap {live_ret - engine_ret:+.4%}")
                previous_equity = line["equity"]
        history.append(session)
    print(f"\n{days[0]}..{days[-1]}: live {totals['live'] - 1:+.4%}, engine {totals['engine'] - 1:+.4%}")


if __name__ == "__main__":
    main()
