"""Trials 36-37 (declared 2026-12-11, before running): Tidewater on QLD, the 2x daily-levered QQQ fund.

The same two versions as trials 34-35 (scripts/measure_tqqq.py) on the 2x fund instead of the 3x,
same setup: `run_noise_backtest` at $10k, half-spread costs from QLD's own spreads,
2016-04-01..2025-12-31, regular Tidewater over the same days as the reference.

- Trial 36, `tidewater_qld`: the rule on QLD itself (day size shrinks with QLD's volatility; the
  overnight hold is about 2x QQQ).
- Trial 37, `tidewater_qqq_to_qld`: Tidewater's QQQ decisions and sizes, every order in QLD (about 2x
  everything).

Hypothesis as trials 34-35: leverage can't raise Sharpe, and the fund's costs lower it. QLD trades far
less than TQQQ (wider spreads in basis points: expected 1-3 bps vs QQQ's 0.3), charges 0.95%/yr, and
decays less than TQQQ at 2x. Expected: trial 36 28-33%/yr, Sharpe 1.3-1.5, worst drawdown 40-50%;
trial 37 35-45%/yr, Sharpe 1.2-1.4, worst drawdown 45-55%; both below trials 34-35's returns.
Pass (each): as trials 34-35 (revised 2026-12-11 before any run): annual return above Tidewater's,
Sharpe no more than 0.2 below it. Expected: both pass on return; 37 may miss the Sharpe margin.

Reported per year as trials 34-35, with QLD held in place of TQQQ held. Output also in
<data dir>/research/trial36_37_qld.txt.

    python scripts/measure_qld.py
"""

from measure_tqqq import run

from ultralisk.strategies import TIDEWATER_QLD, TIDEWATER_QQQ_TO_QLD

if __name__ == "__main__":
    run([(36, TIDEWATER_QLD), (37, TIDEWATER_QQQ_TO_QLD)], ["QQQ", "QLD"], "trial36_37_qld.txt")
