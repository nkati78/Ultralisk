"""The options side of Ultralisk: strategies that trade listed options on SPY and QQQ.

Kept apart from the stock side (`ultralisk.strategies`, `ultralisk.pipeline`): its own strategies,
research periods, trial log (research/options_trials.jsonl), data cache (<data dir>/market/options),
backtester, broker and live runner, with records under <data dir>/runs/options. It reuses the shared
infrastructure: the underlying ETFs' 1-minute bars from the stock cache, the Alpaca credentials,
the trading calendar and the trial-log format. See docs/OPTIONS.md.
"""
