"""Options research: download Alpaca option history and backtest option strategies.

    python -m ultralisk.options download --start 2024-02-01 --end 2026-12-01 [--underlyings SPY QQQ] [--max-dte 7] [--band 0.04] [--workers 4]
    python -m ultralisk.options run --strategy NAME --start 2024-02-01 --end 2025-06-30 [--cash 100000] [--worst-fills]

Every run is appended to the options trial log (research/options_trials.jsonl).
"""

import argparse
from datetime import date

from ultralisk.data.alpaca import EASTERN, AlpacaCredentials
from ultralisk.options.data import BAND, MAX_DTE, UNDERLYINGS, OptionHistory


def sessions(start: date, end: date) -> list[tuple]:
    """(day, open, close) per trading day, from Alpaca's calendar."""
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetCalendarRequest

    c = AlpacaCredentials.from_env()
    cal = TradingClient(c.api_key, c.secret_key, paper=True).get_calendar(GetCalendarRequest(start=start, end=end))
    return [(s.date, s.open.replace(tzinfo=EASTERN), s.close.replace(tzinfo=EASTERN)) for s in cal if not isinstance(s, str)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["download", "run"])
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--underlyings", nargs="+", default=list(UNDERLYINGS))
    parser.add_argument("--max-dte", type=int, default=MAX_DTE, help="calendar days to the furthest expiry downloaded")
    parser.add_argument("--band", type=float, default=BAND, help="strikes within this fraction of the day's open")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--strategy")
    parser.add_argument("--cash", type=float, default=100_000.0)
    parser.add_argument("--worst-fills", action="store_true", help="buy at the minute's high, sell at its low")
    args = parser.parse_args()

    history = OptionHistory.from_env()
    if args.command == "download":
        history.download(sessions(args.start, args.end), tuple(args.underlyings), args.max_dte, args.band, args.workers)
        return

    from ultralisk.backtest import trials
    from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider
    from ultralisk.options import periods
    from ultralisk.options.backtest import CostModel, run_option_backtest
    from ultralisk.options.strategies import STRATEGIES

    if args.strategy not in STRATEGIES:
        parser.error(f"--strategy must be one of {sorted(STRATEGIES)}")
    strategy = STRATEGIES[args.strategy]
    costs = CostModel(worst=args.worst_fills)
    result = run_option_backtest(history, AlpacaHistoryProvider.from_env(), strategy, args.start, args.end, costs, args.cash, BENCHMARK)
    print(f"strategy: {strategy.name}")
    for key, value in result.summary.items():
        print(f"{key:24} {value:12.4f}")
    settings = {"initial_cash": args.cash, "costs": costs.describe(), "benchmark": BENCHMARK}
    log = trials.record_trial("backtest", strategy, args.start, args.end, settings, result.summary,
                              path=periods.TRIALS_PATH, period_map=periods.PERIODS)
    print(trials.describe(log, periods.TRIALS_PATH, periods.PERIODS))


if __name__ == "__main__":
    main()
