"""Backtests on real historical data (Alpaca prices, rebuilt index membership).

    python -m ultralisk.backtest download --start 2021-12-01 --end 2026-12-01
    python -m ultralisk.backtest run --start 2021-12-01 --end 2026-12-01 --interval 60 [--cash 10000] [--cost-bps 0]
"""

import argparse
from datetime import date

from ultralisk.backtest.runner import DECISION_INTERVAL_MINUTES, run_backtest
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["download", "run"])
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--interval", type=int, default=DECISION_INTERVAL_MINUTES, help="minutes between decisions (a multiple of 5)")
    parser.add_argument("--cash", type=float, default=10_000.0)
    parser.add_argument("--cost-bps", type=float, default=None, help="flat cost per trade instead of half-spreads (0 = gross)")
    parser.add_argument("--workers", type=int, default=4, help="parallel downloads")
    args = parser.parse_args()

    provider = AlpacaHistoryProvider.from_env()
    if args.command == "download":
        provider.download(args.start, args.end, args.workers)
        return
    if args.interval % 5:
        parser.error("--interval must be a multiple of 5 (the cached bars are 5 minutes)")
    result = run_backtest(provider, args.start, args.end, args.interval, cost_bps=args.cost_bps, initial_cash=args.cash, benchmark=BENCHMARK)
    for key, value in result.summary.items():
        print(f"{key:20} {value:10.4f}")


if __name__ == "__main__":
    main()
