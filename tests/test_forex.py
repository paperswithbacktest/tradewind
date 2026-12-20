"""``set_leverage``, ``set_financing``, ``set_funding``: forex and perpetuals."""

import pandas as pd
import pytest

import tradewind as tw

DATES = ["2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09", "2024-01-10"]   # Thu .. Wed


def frame(closes, dates=DATES):
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes,
                         "volume": 0.0}, index=pd.DatetimeIndex(dates), dtype=float)


def run(closes, setup, size=None, cash=10_000.0, side="buy"):
    orders = []

    class Once(tw.Strategy):
        def next(self):
            if len(self) == 1 and size:
                orders.append(getattr(self, side)(size=size))

    engine = tw.Engine()
    data = engine.adddata(tw.feeds.PandasData(dataname=frame(closes)), name="EURUSD")
    engine.addstrategy(Once)
    engine.broker.setcash(cash)
    out = setup(engine.broker, data)
    strat = engine.run()[0]
    return engine.broker, data, orders, out, strat


def test_leverage_lets_a_position_exceed_the_cash():
    closes = [1.1] * 5
    broker, data, (order,), _, _ = run(closes, lambda b, d: None, size=100_000)
    assert order.status == order.Margin
    broker, data, (order,), _, _ = run(closes, lambda b, d: b.set_leverage(d, 30), size=100_000)
    assert order.status == order.Completed
    assert broker.getvalue() == pytest.approx(10_000)
    assert broker.getcash() == pytest.approx(10_000 - 110_000)
    broker, data, (order,), _, _ = run(closes, lambda b, d: b.set_leverage(d, 10), size=100_000)
    assert order.status == order.Margin


def test_margin_call_cuts_the_position():
    closes = [1.1, 1.1, 1.075, 1.075, 1.075]
    broker, data, _, _, _ = run(closes, lambda b, d: b.set_leverage(d, 30, lot=1000), size=250_000)
    left = broker.getposition(data).size
    assert 0 < left < 250_000 and left % 1000 == 0


def test_lots_round_the_size_down_and_reject_less_than_one():
    setup = lambda b, d: b.set_leverage(d, 30, lot=1000)   # noqa: E731
    broker, data, (order,), _, _ = run([1.1] * 5, setup, size=12_345)
    assert order.executed.size == 12_000 and order.status == order.Completed
    broker, data, (order,), _, _ = run([1.1] * 5, setup, size=999)
    assert order.status == order.Rejected and not broker.getposition(data).size
    broker, data, (order,), _, _ = run([1.1] * 5, setup, size=1_500, side="sell")
    assert order.executed.size == -1000


@pytest.mark.parametrize("side, sign", [("buy", 1), ("sell", -1)])
def test_financing_pays_calendar_days_on_the_previous_close(side, sign):
    closes = [1.0, 1.0, 1.2, 1.3, 1.3]
    setup = lambda b, d: (b.set_leverage(d, 30), b.set_financing(d, 0.0365))[1]   # noqa: E731
    broker, data, _, carry, _ = run(closes, setup, size=10_000, side=side)
    # filled on Friday at 1.0; nights to Monday (3 days, at 1.0), Tuesday (1.2), Wednesday (1.3)
    expected = sign * (10_000 * 1.0 * 3 + 10_000 * 1.2 + 10_000 * 1.3) * 0.0001
    assert carry.total == pytest.approx(expected)
    assert broker.getvalue() == pytest.approx(10_000 + sign * 10_000 * 0.3 + expected)


def test_short_rate_apart_and_a_rate_series():
    rates = pd.Series([0.0365, 0.073], index=pd.to_datetime(["2024-01-01", "2024-01-08"]))
    _, _, _, carry, _ = run([1.0] * 5, lambda b, d: b.set_financing(d, rates, short=-0.0365),
                            size=10_000)
    assert carry.total == pytest.approx(3 + 2 + 2)
    _, _, _, carry, _ = run([1.0] * 5, lambda b, d: b.set_financing(d, rates, short=-0.0365),
                            size=10_000, side="sell")
    assert carry.total == pytest.approx(-5)


@pytest.mark.parametrize("side, sign", [("buy", -1), ("sell", 1)])
def test_funding_payments_between_bars(side, sign):
    stamps = pd.to_datetime(["2024-01-05 08:00", "2024-01-05 16:00", "2024-01-06 00:00",
                             "2024-01-09 00:00"])
    rates = pd.Series([0.001, 0.001, -0.0005, 0.002], index=stamps)
    _, _, _, funding, _ = run([100.0] * 5, lambda b, d: b.set_funding(d, rates), size=10,
                              side=side)
    assert funding.total == pytest.approx(sign * 1000 * (0.001 + 0.001 - 0.0005 + 0.002))


def test_nothing_set_nothing_changes():
    broker, _, (order,), _, _ = run([1.1] * 5, lambda b, d: None, size=1_234.5)
    assert order.executed.size == 1_234.5 and broker.getvalue() == pytest.approx(10_000)
