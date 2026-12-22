"""Backtests on real historical data (Alpaca prices, rebuilt index membership).

    python -m ultralisk.backtest download --start 2021-12-01 --end 2026-12-01
    python -m ultralisk.backtest download-1m --start 2016-04-01 --end 2026-12-01   # 1-minute bars, research only
    python -m ultralisk.backtest run --start 2021-12-01 --end 2024-12-31 [--strategy rebound] [--interval 60] [--cash 10000] [--cost-bps 0]
    python -m ultralisk.backtest run --start 2016-04-01 --end 2024-12-31 --strategy noise_qqq   # 1-minute bars; --interval unused

Every run is appended to the research trial log (research/trials.jsonl).
"""

import argparse
from datetime import date

from ultralisk import strategies
from ultralisk.backtest import trials
from ultralisk.backtest.fees import TieredShareFee
from ultralisk.backtest.runner import DECISION_INTERVAL_MINUTES, run_backtest, run_noise_backtest
from ultralisk.data.alpaca_history import BENCHMARK, AlpacaHistoryProvider
from ultralisk.pipeline.noise import NoiseMomentum


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["download", "download-1m", "run"])
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--strategy", choices=sorted(strategies.STRATEGIES), default=strategies.LIVE_STRATEGY)
    parser.add_argument("--interval", type=int, default=DECISION_INTERVAL_MINUTES, help="minutes between decisions (a multiple of 5)")
    parser.add_argument("--cash", type=float, default=10_000.0)
    parser.add_argument("--cost-bps", type=float, default=None, help="flat cost per trade instead of half-spreads (0 = gross)")
    parser.add_argument("--fee", choices=["tradestation", "none"], default="tradestation",
                        help="noise strategies: TradeStation's clearing fee, tiered by monthly shares (default), or none")
    parser.add_argument("--workers", type=int, default=4, help="parallel downloads")
    args = parser.parse_args()

    provider = AlpacaHistoryProvider.from_env()
    if args.command == "download":
        provider.download(args.start, args.end, args.workers)
        return
    if args.command == "download-1m":
        provider.download_minute_bars(args.start, args.end, args.workers)
        return
    strategy = strategies.STRATEGIES[args.strategy]
    if isinstance(strategy, NoiseMomentum):
        fee = TieredShareFee() if args.fee == "tradestation" else None
        result = run_noise_backtest(
            provider, strategy, args.start, args.end, cost_bps=args.cost_bps, initial_cash=args.cash, benchmark=BENCHMARK, fee=fee
        )
        settings = {"bars": "1-minute", "initial_cash": args.cash, "cost_bps": args.cost_bps, "benchmark": BENCHMARK, "fee": args.fee}
    else:
        if args.interval % 5:
            parser.error("--interval must be a multiple of 5 (the cached bars are 5 minutes)")
        result = run_backtest(
            provider, strategy, args.start, args.end, args.interval, cost_bps=args.cost_bps, initial_cash=args.cash, benchmark=BENCHMARK
        )
        settings = {"interval_minutes": args.interval, "initial_cash": args.cash, "cost_bps": args.cost_bps, "benchmark": BENCHMARK}
    print(f"strategy: {strategy.name}")
    for key, value in result.summary.items():
        print(f"{key:20} {value:10.4f}")
    log = trials.record_trial("backtest", strategy, args.start, args.end, settings, result.summary)
    print(trials.describe(log))


if __name__ == "__main__":
    main()
