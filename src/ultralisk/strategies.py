"""Named strategies. Backtests, IC measurement and live trading pick one by name.

Add a new idea as a new Strategy here (or a `dataclasses.replace` variant of an existing one)
under a new name, and register it in STRATEGIES. Never change a strategy that has been traded
or tested on validation/holdout data in place: copy it under a new name, so every trial in
research/trials.jsonl still names exactly what was run.
"""

from dataclasses import replace
from datetime import time

from ultralisk.pipeline.noise import NoiseMomentum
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

# Passed in-sample (trials 11, 14) and its one look at validation, 2025 (trial 15).
NOISE_QQQ = NoiseMomentum(
    name="noise_qqq",
    description="Noise-boundary momentum on QQQ, long and short, checked every 30 minutes, flat at the close.",
    symbol="QQQ",
    band_days=14,
    check_minutes=30,
    long_short=True,
    target_vol=0.02,
    vol_days=14,
    max_leverage=1.0,  # no leverage
)

# Trial 28: noise_qqq plus QQQ held long from the close to the next open on the same equity
# (trials 25, 28-30: beat SPY in-sample and on validation 2025). Kept under this name for the trial log.
NOISE_QQQ_OVERNIGHT = replace(
    NOISE_QQQ,
    name="noise_qqq_overnight",
    description="noise_qqq, plus 100% of equity long QQQ from the close to the next open.",
    overnight=1.0,
)

# Tidewater: noise_qqq_overnight renamed on 2026-12-07, same parameters, before it traded. Paper trading from 2026-12-08.
TIDEWATER = replace(
    NOISE_QQQ_OVERNIGHT,
    name="tidewater",
    description="Tidewater: noise-boundary momentum on QQQ during the day, plus 100% of equity long QQQ from the close to the next open.",
)

# Trial 31: Tidewater checking every 5 minutes instead of 30 (in-sample only).
TIDEWATER_5M = replace(
    TIDEWATER,
    name="tidewater_5m",
    description="Tidewater with checks every 5 minutes instead of 30.",
    check_minutes=5,
)

# Trial 34: Tidewater's rule run on TQQQ (3x daily QQQ) itself: bands and day size from TQQQ's own moves,
# so the day position shrinks to about a third and only the overnight hold is ~3x QQQ.
TIDEWATER_TQQQ = replace(
    TIDEWATER,
    name="tidewater_tqqq",
    description="Tidewater's rule on TQQQ: bands, size and orders all from TQQQ.",
    symbol="TQQQ",
)

# Trial 35: Tidewater deciding on QQQ exactly as now, but every order buys or sells TQQQ instead (~3x everything).
TIDEWATER_QQQ_TO_TQQQ = replace(
    TIDEWATER,
    name="tidewater_qqq_to_tqqq",
    description="Tidewater's QQQ signals and sizes, with every order in TQQQ instead of QQQ.",
    trade_symbol="TQQQ",
)

# Trials 42, 50, 52-53: TQQQ Tidewater with the overnight hold sold at 07:00 ET in pre-market instead of at the
# open (a marketable limit order; whatever doesn't fill is sold at the open). Chosen 2026-12-15 for TradeStation.
TIDEWATER_QQQ_TO_TQQQ_0700 = replace(
    TIDEWATER_QQQ_TO_TQQQ,
    name="tidewater_qqq_to_tqqq_0700",
    description="TQQQ Tidewater with the overnight hold sold at 07:00 ET pre-market instead of at the open.",
    overnight_exit=time(7),
)

# Ultralisk Strategy (named 2026-12-15, before it traded): the planned real-money strategy, TQQQ Tidewater with the
# 07:00 pre-market sale. Same parameters as tidewater_qqq_to_tqqq_0700, which stays registered so trials 53-54 resolve.
ULTRALISK_STRATEGY = replace(
    TIDEWATER_QQQ_TO_TQQQ_0700,
    name="ultralisk_strategy",
    description="Ultralisk Strategy: ultralisk_3x with the overnight hold sold at 07:00 ET pre-market instead of at the open.",
)

# Renamed ultralisk_strat on 2026-12-18 (same parameters); ultralisk_strategy stays registered for the trial log
# (trials 55-70 and their baselines ran under it).
ULTRALISK_STRAT = replace(
    ULTRALISK_STRATEGY,
    name="ultralisk_strat",
    description="ultralisk_3x with the overnight hold sold at 07:00 ET pre-market instead of at the open.",
)

# Trials 36-37: the same two versions on QLD (2x daily QQQ).
TIDEWATER_QLD = replace(TIDEWATER, name="tidewater_qld", description="Tidewater's rule on QLD: bands, size and orders all from QLD.", symbol="QLD")
TIDEWATER_QQQ_TO_QLD = replace(
    TIDEWATER,
    name="tidewater_qqq_to_qld",
    description="Tidewater's QQQ signals and sizes, with every order in QLD instead of QQQ.",
    trade_symbol="QLD",
)

# Trial 38: Tidewater at 2x on QQQ itself, borrowing on margin: twice the day size (min(2, 4% / vol)
# = 2 x min(1, 2% / vol)) and 200% of equity overnight, Reg T's overnight maximum.
TIDEWATER_MARGIN_2X = replace(
    TIDEWATER,
    name="tidewater_margin2x",
    description="Tidewater at 2x on QQQ with margin: twice the day size and 200% of equity overnight.",
    target_vol=0.04,
    max_leverage=2.0,
    overnight=2.0,
)

# The ultralisk_* family (named 2026-12-15): the Tidewater strategies above renamed for easier reference, same
# parameters. ultralisk_<leverage>[_<how>]; ultralisk_strat (above) is the 3x version with the 07:00 sale.
# The tidewater_* names stay registered so the trial log still resolves.
ULTRALISK_1X = replace(TIDEWATER, name="ultralisk_1x", description="Noise-boundary momentum on QQQ during the day, plus 100% of equity long QQQ from the close to the next open.")
ULTRALISK_1X_5MIN = replace(TIDEWATER_5M, name="ultralisk_1x_5min", description="ultralisk_1x with checks every 5 minutes instead of 30.")
ULTRALISK_2X_MARGIN = replace(TIDEWATER_MARGIN_2X, name="ultralisk_2x_margin", description="ultralisk_1x at 2x on QQQ with margin: twice the day size and 200% of equity overnight.")
ULTRALISK_2X_QLD = replace(TIDEWATER_QQQ_TO_QLD, name="ultralisk_2x_qld", description="ultralisk_1x's QQQ signals and sizes, with every order in QLD instead of QQQ.")
ULTRALISK_2X_QLD_OWN_BANDS = replace(TIDEWATER_QLD, name="ultralisk_2x_qld_own_bands", description="ultralisk_1x's rule on QLD: bands, size and orders all from QLD.")
ULTRALISK_3X = replace(TIDEWATER_QQQ_TO_TQQQ, name="ultralisk_3x", description="ultralisk_1x's QQQ signals and sizes, with every order in TQQQ instead of QQQ.")
ULTRALISK_3X_OWN_BANDS = replace(TIDEWATER_TQQQ, name="ultralisk_3x_own_bands", description="ultralisk_1x's rule on TQQQ: bands, size and orders all from TQQQ.")

STRATEGIES: dict[str, Strategy | NoiseMomentum] = {
    s.name: s
    for s in [
        REBOUND, NOISE_QQQ, NOISE_QQQ_OVERNIGHT, TIDEWATER, TIDEWATER_5M, TIDEWATER_TQQQ, TIDEWATER_QQQ_TO_TQQQ,
        TIDEWATER_QQQ_TO_TQQQ_0700, ULTRALISK_STRATEGY, ULTRALISK_STRAT, TIDEWATER_QLD, TIDEWATER_QQQ_TO_QLD, TIDEWATER_MARGIN_2X,
        ULTRALISK_1X, ULTRALISK_1X_5MIN, ULTRALISK_2X_MARGIN, ULTRALISK_2X_QLD, ULTRALISK_2X_QLD_OWN_BANDS,
        ULTRALISK_3X, ULTRALISK_3X_OWN_BANDS,
    ]
}

LIVE_STRATEGY = ULTRALISK_STRAT.name  # what the scheduled live run trades (Rebound to 2026-12-05; noise_qqq, then noise_qqq_overnight, never traded; tidewater 2026-12-08..10; tidewater_qqq_to_tqqq 2026-12-14..15, ultralisk_3x to 2026-12-17; ultralisk_strat on TradeStation SIM 2026-12-18, real money from 2026-12-21)
