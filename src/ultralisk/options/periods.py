"""Research periods and trial log for options strategies, declared 2026-12-05 before any option
strategy was run on them (trial 22 on the stock log, Feb-Dec 2024, was a study with a price bug).

Alpaca's option history starts in February 2024, so the stock side's split (in-sample from 2016)
cannot apply. IN_SAMPLE runs to mid-2025 to give about 17 months; VALIDATION is the second half of
2025 (the stock side has already looked at 2025 for noise momentum on the ETF, so this period is
not pristine for that signal); HOLDOUT and EXCLUDED are the same dates as the stock side's, and
the options holdout is opened once across all options candidates.
"""

from datetime import date

from ultralisk.backtest.trials import REPO_ROOT

IN_SAMPLE = (date(2024, 2, 1), date(2025, 6, 30))
VALIDATION = (date(2025, 7, 1), date(2025, 12, 31))
HOLDOUT = (date(2026, 1, 1), date(2026, 9, 30))
EXCLUDED = (date(2026, 10, 1), date(2026, 12, 31))

PERIODS = {"in_sample": IN_SAMPLE, "validation": VALIDATION, "holdout": HOLDOUT, "excluded": EXCLUDED}
TRIALS_PATH = REPO_ROOT / "research" / "options_trials.jsonl"
