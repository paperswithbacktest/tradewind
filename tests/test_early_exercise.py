"""American early exercise, early assignment and the binomial price."""

import datetime as dt

import pandas as pd
import pytest

import tradewind as tw
from tradewind.options import EarlyAssignment, add_options, american_price, bsm_price

IDX = pd.date_range("2024-01-01", periods=10)


def test_american_price_against_the_european():
    put = float(american_price(100, 100, 1.0, 0.05, 0.0, 0.2, "put", steps=2000))
    assert put == pytest.approx(6.090, abs=2e-3)         # the textbook value
    assert put > float(bsm_price(100, 100, 1.0, 0.05, 0.0, 0.2, "put"))
    call = american_price([90, 100, 110], 100, 1.0, 0.05, 0.0, 0.2, "call")
    assert call == pytest.approx(bsm_price([90, 100, 110], 100, 1.0, 0.05, 0.0, 0.2, "call"),
                                 abs=1e-2)
    assert american_price(80, 100, [0.0, 1.0], 0.05, 0.0, [0.2, 0.0], "put").tolist() == [20, 20]


def run(option_close, action, right="call", assignment=None, style="american"):
    """The underlying closes at 110 every day; a 100 strike option expiring on the last one."""
    under = pd.DataFrame({"open": 110.0, "high": 110.0, "low": 110.0, "close": 110.0,
                          "volume": 1.0}, index=IDX)
    strike = 100.0 if right == "call" else 120.0
    table = pd.DataFrame([{
        "date": day, "symbol": "O", "underlying": "A", "expiration": IDX[-1], "strike": strike,
        "option_type": right, "open": option_close, "high": option_close, "low": option_close,
        "close": option_close, "volume": 1.0, "exercise_style": style} for day in IDX])
    seen = []

    class Trade(tw.Strategy):
        def next(self):
            action(self, self.datas[1])
            seen.append((self.getposition(self.datas[1]).size, self.getposition(self.data0).size))

    engine = tw.Engine()
    data = engine.adddata(tw.feeds.PandasData(dataname=under), name="A")
    add_options(engine, data, table, assignment=assignment)
    engine.addstrategy(Trade)
    engine.broker.setcash(100_000)
    engine.run()
    return engine.broker, seen


def test_exercise_delivers_at_the_next_bar():
    def action(s, option):
        if len(s) == 1:
            s.buy(option, size=2)
        if len(s) == 3:
            s.exercise(option, size=1)

    broker, seen = run(11.0, action)
    assert seen[2] == (2, 0) and seen[3] == (1, 100)
    assert broker.getcash() == 100_000 - 2 * 1100 - 10_000
    (event,) = broker.exercises
    assert (event.quantity, event.delivered, event.cash) == (1, 100, -10_000)


def test_only_a_long_american_contract_can_be_exercised():
    def short(s, option):
        if len(s) == 3:
            s.exercise(option)

    with pytest.raises(ValueError, match="held long"):
        run(11.0, short)

    def long(s, option):
        if len(s) == 1:
            s.buy(option, size=1)
        if len(s) == 3:
            s.exercise(option)

    with pytest.raises(ValueError, match="American"):
        run(11.0, long, style="european")


def sell_once(s, option):
    if len(s) == 1:
        s.sell(option, size=1)


@pytest.mark.parametrize("right, shares", [("call", -100), ("put", 100)])
def test_a_short_with_no_time_value_is_assigned(right, shares):
    broker, seen = run(10.0, sell_once, right=right, assignment=EarlyAssignment())
    assert seen[1] == (-1, 0) and seen[2] == (0, shares)
    assert [e.quantity for e in broker.exercises] == [-1]


def test_time_value_or_no_model_keeps_the_short_until_expiry():
    for price, model in ((11.0, EarlyAssignment()), (10.0, None)):
        broker, seen = run(price, sell_once, assignment=model)
        assert seen[-2] == (-1, 0) and not broker.exercises


def test_a_call_is_assigned_before_a_dividend_worth_more_than_its_time_value():
    model = EarlyAssignment(dividends={dt.date(2024, 1, 6): 1.5})
    broker, seen = run(11.0, sell_once, assignment=model)
    # decided at the close of 5 January, applied on the 6th
    assert seen[4] == (-1, 0) and seen[5] == (0, -100)
