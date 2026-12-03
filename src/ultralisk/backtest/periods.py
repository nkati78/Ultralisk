"""Research periods, declared on 2026-12-02 before any results on them were seen.

Adjust signals and settings only on IN_SAMPLE. Check changes on VALIDATION a few times at most.
Open HOLDOUT once, for the final verdict, and never change a signal after. Oct-Dec 2026 is
excluded from verdicts: a 40-day replay and the first paper day already looked at it.
"""

from datetime import date

IN_SAMPLE = (date(2021, 12, 1), date(2024, 12, 31))
VALIDATION = (date(2025, 1, 1), date(2025, 12, 31))
HOLDOUT = (date(2026, 1, 1), date(2026, 9, 30))
EXCLUDED = (date(2026, 10, 1), date(2026, 12, 31))

PERIODS = {"in_sample": IN_SAMPLE, "validation": VALIDATION, "holdout": HOLDOUT, "excluded": EXCLUDED}


def touched(start: date, end: date) -> list[str]:
    """The periods a date range overlaps, in order."""
    return [name for name, (lo, hi) in PERIODS.items() if start <= hi and lo <= end]
