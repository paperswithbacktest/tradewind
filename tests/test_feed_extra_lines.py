"""A feed class may declare lines beyond OHLCV, as in backtrader.

``class F(PandasData): lines = ("pe",); params = (("pe", -1),)`` gives every bar
a ``data.pe`` read from the frame's ``pe`` column. pwb uses it for
``data.nominal``, the price a stock traded at on the date, next to the adjusted
close it trades on.
"""

import importlib.util
import unittest

import numpy as np
import pandas as pd

import tradewind as tw
from tradewind.feeds import LINE_ALIASES, declared_lines


def _frame(n=30):
    index = pd.bdate_range("2021-01-04", periods=n)
    close = 100 + np.arange(n, dtype=float)
    return pd.DataFrame(
        {
            "open": close, "high": close + 1, "low": close - 1, "close": close,
            "volume": 1e5, "nominal_close": close * 4, "pe": np.linspace(10, 20, n),
        },
        index=index,
    )


def _classes(engine):
    class Nominal(engine.feeds.PandasData):
        lines = ("nominal",)
        params = (("nominal", "nominal_close"),)

    class NominalPe(Nominal):
        lines = ("pe",)  # found by its own name: no parameter

    class Reader(engine.Strategy):
        def __init__(self):
            self.seen = []

        def next(self):
            d = self.datas[0]
            self.seen.append((d.close[0], d.nominal[0], d.lines.nominal[-1] if len(d) > 1 else None,
                              getattr(d, "pe", None) is not None and d.pe[0]))
            if len(d) == 5:
                self.order_target_percent(d, target=0.5)

    return Nominal, NominalPe, Reader


def _run(engine, feed_cls, frame):
    _, _, reader = _classes(engine)
    cerebro = engine.Cerebro(stdstats=False)
    cerebro.adddata(feed_cls(dataname=frame), name="X")
    cerebro.addstrategy(reader)
    cerebro.broker.set_cash(100_000)
    strat = cerebro.run()[0]
    return strat.seen, cerebro.broker.getvalue()


class FeedExtraLinesTest(unittest.TestCase):
    def test_the_flag_is_reachable_as_tradewind_feeds(self):
        self.assertTrue(tw.feeds.EXTRA_LINES)

    def test_declared_lines_merge_along_the_mro(self):
        nominal, nominal_pe, _ = _classes(tw)
        self.assertEqual(declared_lines(nominal), ("nominal",))
        self.assertEqual(declared_lines(nominal_pe), ("nominal", "pe"))
        self.assertEqual(declared_lines(tw.feeds.PandasData), ())
        self.assertEqual(nominal_pe(dataname=_frame()).getlinealiases(), LINE_ALIASES + ("nominal", "pe"))

    def test_extra_lines_are_read_bar_by_bar(self):
        frame = _frame()
        _, nominal_pe, _ = _classes(tw)
        seen, _ = _run(tw, nominal_pe, frame)
        self.assertEqual(len(seen), len(frame))
        for k, (close, nominal, previous, pe) in enumerate(seen):
            self.assertEqual(close, frame["close"].iloc[k])
            self.assertEqual(nominal, frame["nominal_close"].iloc[k])
            if k:
                self.assertEqual(previous, frame["nominal_close"].iloc[k - 1])
            self.assertAlmostEqual(pe, frame["pe"].iloc[k])

    def test_a_missing_column_is_nan(self):
        frame = _frame().drop(columns=["pe"])
        _, nominal_pe, _ = _classes(tw)
        seen, _ = _run(tw, nominal_pe, frame)
        self.assertTrue(all(np.isnan(pe) for *_, pe in seen))

    def test_extra_lines_do_not_change_the_run(self):
        frame = _frame()
        nominal, _, _ = _classes(tw)

        class Buy(tw.Strategy):
            def next(self):
                if len(self.data) == 5:
                    self.order_target_percent(self.data, target=0.5)

        def value(feed):
            cerebro = tw.Cerebro(stdstats=False)
            cerebro.adddata(feed, name="X")
            cerebro.addstrategy(Buy)
            cerebro.broker.set_cash(100_000)
            cerebro.run()
            return cerebro.broker.getvalue()

        plain = value(tw.feeds.PandasData(dataname=frame.drop(columns=["nominal_close", "pe"])))
        feed = nominal(dataname=frame)
        self.assertEqual(value(feed), plain)
        # the market state keeps the declared line's array next to the standard ones
        self.assertIn("nominal", feed._arrays)
        np.testing.assert_array_equal(feed._arrays["nominal"], frame["nominal_close"].to_numpy())

    @unittest.skipUnless(importlib.util.find_spec("backtrader"), "backtrader not installed")
    def test_same_lines_as_backtrader(self):
        import backtrader as bt

        frame = _frame()
        seen_tw, value_tw = _run(tw, _classes(tw)[0], frame)
        seen_bt, value_bt = _run(bt, _classes(bt)[0], frame)
        self.assertEqual([s[:3] for s in seen_tw], [s[:3] for s in seen_bt])
        self.assertAlmostEqual(value_tw, value_bt, places=6)


if __name__ == "__main__":
    unittest.main()
