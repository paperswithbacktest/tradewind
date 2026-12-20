"""``StopTrail`` / ``StopTrailLimit`` (spec/02, "Trailing stops"): the expected prices and fills
were read off the oracle run as a black box on these bars."""

import pandas as pd
import pytest

import tradewind as tw

UP = [(100, 101, 99, 100), (100, 101, 99, 100), (101, 106, 100, 105), (105, 111, 104, 110),
      (110, 111, 108, 109), (109, 110, 103, 104), (104, 105, 100, 101), (100, 101, 99, 100)]
DOWN = [(100, 101, 99, 100), (100, 101, 99, 100), (99, 100, 94, 95), (95, 96, 89, 90),
        (90, 93, 89, 92), (92, 97, 91, 96), (96, 100, 95, 99), (99, 100, 98, 99)]


def run(rows, side="sell", **order):
    """Open 10 units, then place the exit order; returns (order, stop by bar, fills)."""
    stops, fills = [], []

    class Trail(tw.Strategy):
        def next(self):
            if len(self) == 1:
                entry, leave = (self.buy, self.sell) if side == "sell" else (self.sell, self.buy)
                entry(size=10)
                self.exit = leave(size=10, **order)
            stops.append(self.exit.created.price)

        def notify_order(self, o):
            if o.status == o.Completed and o.exectype != o.Market:
                fills.append((len(self), o.executed.price))

    frame = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float,
                         index=pd.date_range("2020-01-01", periods=len(rows))).assign(volume=1000.0)
    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame), name="X")
    engine.addstrategy(Trail)
    engine.broker.setcash(100_000)
    strat = engine.run()[0]
    return strat.exit, stops, fills


def test_sell_amount_trails_the_close_and_never_moves_back():
    order, stops, fills = run(UP, exectype=tw.Order.StopTrail, trailamount=5)
    assert stops[:6] == [95, 95, 100, 105, 105, 105]
    assert fills == [(6, 105)] and order.status == order.Completed


def test_sell_percent_and_amount_takes_precedence():
    _, stops, fills = run(UP, exectype=tw.Order.StopTrail, trailpercent=0.05)
    assert stops[2:4] == pytest.approx([99.75, 104.5]) and fills == [(6, pytest.approx(104.5))]
    _, _, fills = run(UP, exectype=tw.Order.StopTrail, trailamount=2, trailpercent=0.1)
    assert fills == [(5, 108)]


def test_buy_side():
    _, stops, fills = run(DOWN, side="buy", exectype=tw.Order.StopTrail, trailamount=5)
    assert stops[:6] == [105, 105, 100, 95, 95, 95] and fills == [(6, 95)]


def test_price_argument_starts_the_stop_and_a_gap_fills_at_the_open():
    _, stops, _ = run(UP, exectype=tw.Order.StopTrail, trailamount=5, price=97)
    assert stops[:2] == [92, 95]
    gap = [UP[0], UP[0], UP[0], (80, 82, 79, 81), (81, 82, 80, 81)]
    _, _, fills = run(gap, exectype=tw.Order.StopTrail, trailamount=5)
    assert fills == [(4, 80)]


def test_the_bar_is_checked_before_the_stop_moves():
    rows = [UP[0], UP[0], (100, 121, 100, 120), (120, 121, 114, 118), (118, 119, 117, 118)]
    _, _, fills = run(rows, exectype=tw.Order.StopTrail, trailamount=5)
    assert fills == [(4, 115)]


def test_trail_limit_keeps_its_offset_and_stops_trailing_once_touched():
    order, stops, fills = run(UP, exectype=tw.Order.StopTrailLimit, trailamount=5, price=96,
                              plimit=94)
    assert stops[:4] == [91, 95, 100, 105] and order.created.pricelimit == 103
    assert fills == [(6, 105)]
    # a limit above the stop: the touching bar (falling) does not fill; the limit waits
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (100, 102, 99, 101), (101, 101, 94, 95),
            (95, 100, 94, 99), (99, 105, 98, 104), (104, 106, 103, 105), (105, 130, 104, 129)]
    order, stops, fills = run(rows, exectype=tw.Order.StopTrailLimit, trailamount=5, price=100,
                              plimit=125)
    assert stops[2:] == [96] * 6 and order.created.pricelimit == 121
    assert fills == [(8, 121)]


def test_bracket_with_a_trailing_stop_leg():
    class Bracket(tw.Strategy):
        def next(self):
            if len(self) == 1:
                self.legs = self.buy_bracket(size=10, exectype=tw.Order.Market, limitprice=200,
                                             stopprice=95, stopexec=tw.Order.StopTrail,
                                             stopargs={"trailamount": 5})

    frame = pd.DataFrame(UP, columns=["open", "high", "low", "close"], dtype=float,
                         index=pd.date_range("2020-01-01", periods=len(UP))).assign(volume=1000.0)
    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame), name="X")
    engine.addstrategy(Bracket)
    engine.broker.setcash(100_000)
    _, stop, limit = engine.run()[0].legs
    assert (stop.status, stop.executed.price, limit.status) == (stop.Completed, 105, limit.Canceled)
