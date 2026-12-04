"""The recursive smoothings (EMA, MACD, RSI, ATR) on a series that starts late.

A feed listed after the start of the panel carries NaN until its first real bar (the panel
no longer back-fills it with that bar). Seeded on those NaN, an exponential or Wilder
smoothing stayed NaN for the whole run and the strategy never traded the name, without an
error. The smoothing now starts on the first value: NaN before it, then exactly the
indicator of the series that starts on that bar (valid after ``period`` values), computed
from bars up to the one it fills. A series whose first bar has a value is unchanged, bit
for bit.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import tradewind as tw
from tradewind.indicator import _ema, _first_value, _mean

N = 90
LEAD = 23


def _frame(lead=0, seed=5):
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2021-01-04", periods=N)
    close = 50 * np.exp(np.cumsum(rng.normal(0, 0.02, N)))
    openp = close * (1 + rng.normal(0, 0.005, N))
    high = np.maximum(openp, close) * 1.004
    low = np.minimum(openp, close) * 0.996
    frame = pd.DataFrame({"open": openp, "high": high, "low": low, "close": close, "volume": 1e5},
                         index=index)
    if lead:
        frame.iloc[:lead] = np.nan
    return frame


BUILT = {
    "ema": lambda d: tw.ind.EMA(d.close, period=9),
    "ema_alpha": lambda d: tw.ind.EMA(d.close, period=9, alpha=0.3),
    "rsi": lambda d: tw.ind.RSI(d.close, period=6),
    "rsi_safe": lambda d: tw.ind.RSI_Safe(d.close, period=6),
    "atr": lambda d: tw.ind.ATR(d, period=6),
    "macd": lambda d: tw.ind.MACD(d.close, period_me1=5, period_me2=11, period_signal=4),
    "ema_of_sma": lambda d: tw.ind.EMA(tw.ind.SMA(d.close, period=5), period=7),
}


class Holder(tw.Strategy):
    def __init__(self):
        self.inds = {name: make(self.data) for name, make in BUILT.items()}


def _lines(frame):
    cerebro = tw.Cerebro(stdstats=False)
    cerebro.adddata(tw.feeds.PandasData(dataname=frame), name="X")
    cerebro.addstrategy(Holder)
    strat = cerebro.run()[0]
    return {name: [np.array(buf.array, copy=True) for buf in ind.lines]
            for name, ind in strat.inds.items()}


def _same(a, b):
    return np.array_equal(a, b, equal_nan=True)


def test_first_value():
    nan = np.nan
    assert _first_value(np.array([1.0, nan])) == 0
    assert _first_value(np.array([nan, nan, 2.0, nan])) == 2
    assert _first_value(np.array([nan, nan])) == 2
    assert _first_value(np.array([])) == 0
    assert _first_value(np.array([np.inf, 1.0])) == 0          # infinite is a value
    assert _first_value(np.array([1.0, 2.0, 3.0]), np.array([nan, 1.0, 1.0])) == 1


def test_a_late_series_reads_like_the_series_that_starts_on_its_first_bar():
    """Every line, bit for bit: NaN before the first real bar, then the values a run on
    the series cut at that bar computes."""
    late = _lines(_frame(LEAD))
    cut = _lines(_frame(LEAD).iloc[LEAD:])
    for name, lines in late.items():
        for k, line in enumerate(lines):
            assert np.isnan(line[:LEAD]).all(), name
            assert _same(line[LEAD:], cut[name][k]), (name, k)
            assert np.isfinite(line[-30:]).all(), (name, k)   # it recovers


def test_the_ema_is_valid_after_period_real_bars_and_seeded_on_their_mean():
    x = _frame(LEAD)["close"].to_numpy()
    out = _ema(x, 9)
    assert np.isnan(out[:LEAD + 8]).all()
    assert out[LEAD + 8] == _mean(x[LEAD:LEAD + 9])
    a = 2.0 / 10.0
    assert out[LEAD + 9] == out[LEAD + 8] * (1.0 - a) + x[LEAD + 9] * a


def test_first_values_of_rsi_atr_macd_on_a_late_series():
    lines = _lines(_frame(LEAD))
    first = {name: [int(np.argmax(np.isfinite(line))) for line in ls] for name, ls in lines.items()}
    assert first["ema"] == [LEAD + 8]
    assert first["rsi"] == [LEAD + 6]               # period moves after the first close
    assert first["atr"] == [LEAD + 6]               # period true ranges after the first bar
    assert first["macd"] == [LEAD + 10, LEAD + 13]  # slow EMA, then the signal's period
    assert first["ema_of_sma"] == [LEAD + 4 + 6]


def test_a_series_without_leading_nan_is_unchanged():
    """The path of a series whose first bar has a value: the recursion as it was written
    before the change, reproduced here, bit for bit."""
    def ema_before(x, period, alpha=None):
        out = np.full(len(x), np.nan)
        if len(x) < period:
            return out
        a = 2.0 / (period + 1.0) if alpha is None else alpha
        out[period - 1] = _mean(x[:period])
        keep = 1.0 - a
        for i in range(period, len(x)):
            out[i] = out[i - 1] * keep + x[i] * a
        return out

    x = _frame()["close"].to_numpy()
    for period, alpha in ((3, None), (9, None), (20, None), (9, 0.3)):
        assert _same(_ema(x, period, alpha), ema_before(x, period, alpha))
    lines = _lines(_frame())
    for name in ("ema", "rsi", "atr", "macd"):
        for line in lines[name]:
            assert np.isfinite(line).sum() > N - 20, name


def test_once_equals_bar_by_bar_on_a_late_series():
    """Causal: the value at bar t is the one a run that stops at t computes."""
    frame = _frame(LEAD)
    whole = _lines(frame)
    for t in range(LEAD, N, 7):        # (a feed without any close is refused)
        prefix = _lines(frame.iloc[: t + 1])
        for name, lines in whole.items():
            for k, line in enumerate(lines):
                a, b = float(line[t]), float(prefix[name][k][t])
                assert a == b or (np.isnan(a) and np.isnan(b)), (name, k, t, a, b)


def test_a_hole_after_the_first_value_is_carried_as_before():
    """Not a late start, so not restarted: a NaN after the first value stays in the EMA
    from that bar on, as it always has (the panel forward-fills holes after a series'
    first bar, so a feed does not carry one)."""
    x = _frame()["close"].to_numpy().copy()
    x[40] = np.nan
    out = _ema(x, 9)
    assert np.isfinite(out[8:40]).all()
    assert np.isnan(out[40:]).all()
    # and a NaN inside the seed window seeds NaN, as for a series that starts there
    y = _frame()["close"].to_numpy().copy()
    y[:LEAD] = np.nan
    y[LEAD + 3] = np.nan
    assert np.isnan(_ema(y, 9)).all()


def test_fewer_values_than_the_period_give_no_value():
    assert np.isnan(_ema(np.full(N, np.nan), 9)).all()
    lines = _lines(_frame(N - 4))             # four real bars: below every period here
    for name, ls in lines.items():
        for line in ls:
            assert np.isnan(line).all(), name
