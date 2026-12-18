from datetime import date, datetime

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.calendar import NyseCalendar


def test_hours_holidays_and_early_closes():
    cal = NyseCalendar()
    assert cal.market_hours(date(2026, 12, 18)) == (datetime(2026, 12, 18, 9, 30, tzinfo=EASTERN),
                                                    datetime(2026, 12, 18, 16, 0, tzinfo=EASTERN))
    assert cal.market_hours(date(2026, 11, 27))[1] == datetime(2026, 11, 27, 13, 0, tzinfo=EASTERN)  # day after Thanksgiving
    assert cal.market_hours(date(2026, 12, 25)) is None
    assert cal.market_hours(date(2026, 12, 19)) is None  # Saturday


def test_trading_days():
    days = NyseCalendar().trading_days(date(2026, 11, 23), date(2026, 11, 30))
    assert days == [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30)]
