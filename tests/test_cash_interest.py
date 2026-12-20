"""``broker.set_cash_interest``: interest on idle cash from a rate series."""

import datetime as dt

import pandas as pd
import pytest

import tradewind as tw
from tradewind.margin import RateSeries


def frame(dates, price=100.0):
    idx = pd.DatetimeIndex(dates)
    return pd.DataFrame({"open": price, "high": price, "low": price, "close": price,
                         "volume": 1000.0}, index=idx)


def run(dates, rate=None, strategy=None, cash=100_000.0, **kwargs):
    class Idle(tw.Strategy):
        def next(self):
            pass

    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame(dates)), name="X")
    engine.addstrategy(strategy or Idle)
    engine.broker.setcash(cash)
    interest = engine.broker.set_cash_interest(rate, **kwargs) if rate is not None else None
    engine.run()
    return engine, interest


DATES = ["2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09"]     # Thu, Fri, Mon, Tue


def test_constant_rate_counts_calendar_days():
    engine, interest = run(DATES, 0.0365)
    value = 100_000.0
    for days in (1, 3, 1):
        value += value * 0.0365 * days / 365
    assert engine.broker.getcash() == pytest.approx(value, rel=1e-14)
    assert engine.broker.getvalue() == pytest.approx(value, rel=1e-14)
    assert interest.earned["USD"] == pytest.approx(value - 100_000.0)


def test_rate_series_uses_the_previous_date_and_percent():
    rates = pd.Series([3.65, 7.3], index=pd.to_datetime(["2024-01-01", "2024-01-08"]))
    engine, _ = run(DATES, RateSeries(rates, percent=True), day_count=365)
    value = 100_000.0
    for rate, days in ((0.0365, 1), (0.0365, 3), (0.073, 1)):
        value += value * rate * days / 365
    assert engine.broker.getcash() == pytest.approx(value, rel=1e-14)
    # a plain pandas Series is read as fractions
    engine2, _ = run(DATES, rates / 100)
    assert engine2.broker.getcash() == engine.broker.getcash()


def test_only_idle_cash_earns_and_a_debit_earns_nothing():
    class AllIn(tw.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=1000)

    engine, interest = run(DATES, 0.05, AllIn)
    # the first night pays on the whole cash (the order fills the next day), then only on the
    # interest left in cash
    assert interest.earned["USD"] == pytest.approx(100_000 * 0.05 / 365, rel=1e-2)
    engine, interest = run(DATES, 0.05, cash=-10.0)
    assert engine.broker.getcash() == -10.0 and not interest.earned


def test_intraday_bars_pay_once_a_day():
    times = [dt.datetime(2024, 1, 4, h) for h in (10, 11, 12)] + [dt.datetime(2024, 1, 5, 10)]
    _, interest = run(times, 0.0365)
    assert interest.earned["USD"] == pytest.approx(10.0)


def test_without_a_rate_nothing_changes():
    engine, _ = run(DATES)
    assert engine.broker.getcash() == 100_000.0
