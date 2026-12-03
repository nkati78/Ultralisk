"""Research periods, declared on 2026-12-02 before any results on them were seen.

Adjust signals and settings only on IN_SAMPLE. Check changes on VALIDATION a few times at most.
Open HOLDOUT once, for the final verdict, and never change a signal after. Oct-Dec 2026 is
excluded from verdicts: a 40-day replay and the first paper day already looked at it.

IN_SAMPLE was extended back from 2021-12-01 to 2016-04-01 on 2026-12-02, before any data for
2016-2021 was downloaded: Alpaca's full-market (SIP) data starts in January 2016, and the screens
need 60 trading days of history, so 1 April 2016 is the first day a strategy can trade.
"""

from datetime import date

IN_SAMPLE = (date(2016, 4, 1), date(2024, 12, 31))
VALIDATION = (date(2025, 1, 1), date(2025, 12, 31))
HOLDOUT = (date(2026, 1, 1), date(2026, 9, 30))
EXCLUDED = (date(2026, 10, 1), date(2026, 12, 31))

PERIODS = {"in_sample": IN_SAMPLE, "validation": VALIDATION, "holdout": HOLDOUT, "excluded": EXCLUDED}


def touched(start: date, end: date) -> list[str]:
    """The periods a date range overlaps, in order."""
    return [name for name, (lo, hi) in PERIODS.items() if start <= hi and lo <= end]
