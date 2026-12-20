"""The LSE, Xetra and Euronext calendars."""

import datetime as dt

import pytest

from tradewind.calendars import EURONEXT, LSE, XETRA, get_calendar

D = dt.date.fromisoformat


@pytest.mark.parametrize("cal, closed, traded", [
    (LSE, ["2024-03-29", "2024-04-01", "2020-05-08", "2022-06-02", "2022-06-03", "2022-09-19",
           "2021-12-27", "2021-12-28", "2022-12-27", "2023-01-02"],
     ["2020-05-04", "2022-05-30", "2024-05-01", "2024-07-04"]),
    (XETRA, ["2024-05-01", "2024-12-24", "2024-12-31", "2021-05-24", "2019-10-03"],
     ["2024-05-20", "2024-10-03", "2024-08-26"]),
    (EURONEXT, ["2024-05-01", "2024-12-26", "2024-03-29"], ["2024-05-08", "2024-07-15"]),
])
def test_holidays(cal, closed, traded):
    assert not any(cal.is_trading_day(D(d)) for d in closed)
    assert all(cal.is_trading_day(D(d)) for d in traded)


def test_hours_in_utc_follow_summer_time():
    opened, closed = LSE.session(D("2024-07-01"))
    assert str(opened.astype("datetime64[ns]"))[:16] == "2024-07-01T07:00"
    assert str(closed.astype("datetime64[ns]"))[:16] == "2024-07-01T15:30"
    assert str(XETRA.session(D("2024-01-02"))[0].astype("datetime64[ns]"))[11:16] == "08:00"
    assert str(LSE.session(D("2024-12-24"))[1].astype("datetime64[ns]"))[11:16] == "12:30"
    assert get_calendar("euronext") is EURONEXT
