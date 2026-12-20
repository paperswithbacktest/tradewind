"""``Engine.adddata`` during a run: feeds loaded when needed."""

import numpy as np
import pandas as pd
import pytest

import tradewind as tw

IDX = pd.date_range("2024-01-01", periods=12)


def frame(start, index=IDX):
    close = start + np.arange(len(index), dtype=float)
    return pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close,
                         "volume": 100.0}, index=index)


def run(late_at=None, names=("B",), strategy_log=None, analyzers=True):
    """A buys on bar 1; each name joins at bar ``late_at`` (or before the run) and is bought."""
    log = []

    class Join(tw.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(self.data0, size=1)
            if len(self) == (late_at or 4):
                for k, name in enumerate(names):
                    if late_at:
                        data = self.cerebro.adddata(
                            tw.feeds.PandasData(dataname=frame(100.0 * (k + 2))), name=name)
                        assert data is self.getdatabyname(name) and data in self.datas
                    self.buy(self.getdatabyname(name), size=2)
            log.append((len(self), self.broker.getvalue(), self.broker.getcash(),
                        [(d.close[0], len(d), self.getposition(d).size) for d in self.datas
                         if d._name == "A" or len(self) >= (late_at or 4)]))

    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame(10.0)), name="A")
    if not late_at:
        for k, name in enumerate(names):
            engine.adddata(tw.feeds.PandasData(dataname=frame(100.0 * (k + 2))), name=name)
    engine.addstrategy(Join)
    if analyzers:
        engine.addanalyzer(tw.analyzers.Performance, _name="perf")
        engine.addanalyzer(tw.analyzers.TradeAnalyzer, _name="trades")
    strat = engine.run()[0]
    return log, strat, engine


@pytest.mark.parametrize("names", [("B",), tuple(f"S{i}" for i in range(40))])
def test_a_late_feed_runs_as_one_loaded_up_front(names):
    early, s_early, _ = run(names=names)
    late, s_late, engine = run(4, names=names)
    assert late == early
    assert len(engine.datas) == len(names) + 1
    np.testing.assert_allclose(s_late.analyzers.perf.nav, s_early.analyzers.perf.nav)
    assert len(engine.fingerprint.data) == len(names) + 1


def test_history_is_readable_and_dates_off_the_clock_are_left_out():
    seen = []

    class Join(tw.Strategy):
        def next(self):
            if len(self) == 5:
                extra = IDX.append(pd.DatetimeIndex(["2024-01-07 12:00", "2024-02-01"]))
                self.late = self.cerebro.adddata(
                    tw.feeds.PandasData(dataname=frame(50.0, extra.sort_values())), name="B")
                seen.append(list(self.late.close.get(size=3)))
            elif len(self) > 5:
                seen.append(self.late.datetime.date(0).day)

    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame(10.0)), name="A")
    engine.addstrategy(Join)
    engine.run()
    assert seen == [[52.0, 53.0, 54.0], 6, 7, 8, 9, 10, 11, 12]


def test_a_universe_provider_is_refused():
    class Join(tw.Strategy):
        def next(self):
            self.cerebro.adddata(tw.feeds.PandasData(dataname=frame(1.0)), name="B")

    class Nobody:
        def change(self, time):
            return None

    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=frame(10.0)), name="A")
    engine.set_universe(Nobody())
    engine.addstrategy(Join)
    with pytest.raises(NotImplementedError):
        engine.run()


def test_option_contracts_added_during_the_run_expire():
    under = frame(100.0)
    table = pd.DataFrame([
        {"date": day, "symbol": "A240109C00100000", "underlying": "A", "expiration": IDX[8],
         "strike": 100.0, "option_type": "call", "open": 5.0, "high": 5.0, "low": 5.0,
         "close": 5.0, "volume": 10.0} for day in IDX[:9]])

    class Join(tw.Strategy):
        def next(self):
            if len(self) == 3:
                chain = tw.options.add_options(self.cerebro, self.data0, table)
                self.buy(chain.feeds["A240109C00100000"], size=1)

    engine = tw.Engine()
    engine.adddata(tw.feeds.PandasData(dataname=under), name="A")
    engine.addstrategy(Join)
    engine.broker.setcash(100_000)
    strat = engine.run()[0]
    # bought at 5, exercised on 9 January (close 108): 100 shares received at 100
    assert strat.getposition(strat.data0).size == 100
    assert engine.broker.getcash() == 100_000 - 500 - 10_000
