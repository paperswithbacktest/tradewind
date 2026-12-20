"""``Engine.optstrategy``: a parameter grid, one run per combination."""

import numpy as np
import pandas as pd

import tradewind as tw

IDX = pd.date_range("2024-01-01", periods=40)
CLOSE = 100 + 5 * np.sin(np.arange(40) / 3)
FRAME = pd.DataFrame({"open": CLOSE, "high": CLOSE + 1, "low": CLOSE - 1, "close": CLOSE,
                      "volume": 1.0}, index=IDX)


class Cross(tw.Strategy):
    params = (("period", 5), ("size", 1), ("tag", ""))

    def __init__(self):
        self.sma = tw.indicators.SMA(self.data.close, period=self.p.period)

    def next(self):
        want = self.p.size if self.data.close[0] > self.sma[0] else 0
        self.order_target_size(target=want)


def engine():
    e = tw.Engine()
    e.adddata(tw.feeds.PandasData(dataname=FRAME), name="X")
    e.broker.setcommission(commission=0.001)
    e.broker.setcash(10_000)
    e.addanalyzer(tw.analyzers.TradeAnalyzer, _name="trades")
    return e


def test_each_combination_is_the_single_run():
    grid = engine()
    grid.optstrategy(Cross, period=range(3, 6), size=[1, 10], tag="abc")
    results = grid.run()
    assert [(r[0].p.period, r[0].p.size, r[0].p.tag) for r in results] == [
        (p, s, "abc") for p in (3, 4, 5) for s in (1, 10)]
    for (strat,) in results:
        single = engine()
        single.addstrategy(Cross, period=strat.p.period, size=strat.p.size)
        alone = single.run()[0]
        assert strat.broker.getvalue() == alone.broker.getvalue()
        assert strat.analyzers.trades.get_analysis() == alone.analyzers.trades.get_analysis()
    assert len({r[0].broker.getvalue() for r in results}) > 1
    # the engine can be run again, with the same results
    again = grid.run()
    assert [r[0].broker.getvalue() for r in again] == [r[0].broker.getvalue() for r in results]
