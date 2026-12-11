"""Trial 38 (declared 2026-12-11, before running): Tidewater at 2x on QQQ itself, borrowing on margin.

The leverage of trials 36-37 (QLD) without a levered fund: `tidewater_margin2x` is Tidewater with the
day size doubled (min(2, 4% / vol) = 2 x min(1, 2% / vol)) and 200% of equity held overnight, the most
Reg T allows overnight (intraday Alpaca allows 4x; 3x overnight, like TQQQ, isn't possible). Same setup
as trials 34-37: `run_noise_backtest` at $10k, QQQ half-spread costs, 2016-04-01..2025-12-31, regular
Tidewater over the same days as the reference. New cost: interest at a flat 6%/yr on cash borrowed
overnight (the overnight hold's second 100%), charged per calendar night / 360, weekends included, as
trial 25 assumed. Alpaca's real margin rate follows the Fed: 6% overstates 2016-2021's near-zero rates
and is about right for 2023-2025. Intraday borrowing costs nothing (positions are closed by the close).

Hypothesis: on QQQ itself the trades cost 0.3 bp instead of a levered fund's 1-3 bps, and there is no
fund fee or daily-rebalancing decay, but interest on about 1x equity each night costs about 6%/yr.
Expected: 38-44%/yr (2 x 24% less doubled costs and ~6% interest), Sharpe 1.3-1.45, worst drawdown
45-50%; similar to or better than QLD (trial 37) on Sharpe.
Pass: as trials 34-37 (revised 2026-12-11 before any run): annual return above Tidewater's, Sharpe
no more than 0.2 below it. Expected: pass. The comparison that matters is with trial 37: which way
to get 2x costs less.

Reported per year as trials 34-37 (no levered fund held). Output also in
<data dir>/research/trial38_margin.txt.

    python scripts/measure_margin.py
"""

from measure_tqqq import run

from ultralisk.strategies import TIDEWATER_MARGIN_2X

MARGIN_RATE = 0.06

if __name__ == "__main__":
    run([(38, TIDEWATER_MARGIN_2X)], ["QQQ"], "trial38_margin.txt", margin_rate=MARGIN_RATE)
