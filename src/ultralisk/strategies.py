"""Named strategies. Backtests, IC measurement and live trading pick one by name.

Add a new idea as a new Strategy here (or a `dataclasses.replace` variant of an existing one)
under a new name, and register it in STRATEGIES. Never change a strategy that has been traded
or tested on validation/holdout data in place: copy it under a new name, so every trial in
research/trials.jsonl still names exactly what was run.
"""

from ultralisk.pipeline.strategy import Strategy


def reversal_5d(returns_by_id: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    """Minus the last 5 days' summed return: recent losers are expected to bounce back."""
    return {"reversal_5d": {sid: -sum(r[-5:]) for sid, r in returns_by_id.items()}}


# Traded on paper from 2026-12-02. 20-day momentum was dropped on 2026-12-02: in-sample IC
# -0.008, and blending it in (or its reversed form) lowered the combined IC below reversal alone.
REBOUND = Strategy(
    name="rebound",
    description="Long-only 5-day reversal on S&P 500 / Nasdaq-100 names: buy recent losers, up to 10 names.",
    signals=reversal_5d,
    candidate_indexes=("SPX", "NDX"),  # NDX = the Nasdaq-100, the index QQQ tracks
    allowed_security_types=("common",),
    min_price=5.0,
    min_adv_usd=50_000_000.0,
    max_spread_bps=5.0,
    min_market_cap=1_000_000_000.0,
    # IC measured in-sample (Dec 2021 - Dec 2024, scripts/measure_ic.py): rank correlation of
    # the 5-day reversal score with the next 5 days' return.
    ic=0.019,
    horizon_days=5,
    risk_aversion=2.0,
    # Sized for a retail (~$10k) margin account.
    max_positions=10,
    max_weight=0.15,
    cash_buffer=0.03,
    min_trade_usd=100.0,
)

STRATEGIES: dict[str, Strategy] = {s.name: s for s in [REBOUND]}

LIVE_STRATEGY = REBOUND.name  # what the scheduled live run trades
