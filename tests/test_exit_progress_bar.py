"""A strategy's progress bar is closed when the run ends, so the process exits cleanly.

A tqdm bar left open is closed by its ``__del__``, which calls ``datetime.now()``. A
strategy lives in reference cycles, so the bar is freed by the last collection of the
interpreter's shutdown, after the datetime C module is gone: on CPython 3.13 the process
then dies with a segmentation fault (exit 139) once the script is over. pwb-toolbox's
``BaseStrategy`` opens such a bar in ``__init__`` and never closes it.
"""

import os
import subprocess
import sys
import textwrap

import pandas as pd
import pytest

import tradewind as tw

tqdm = pytest.importorskip("tqdm").tqdm

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def frame(n=10):
    index = pd.bdate_range("2024-01-02", periods=n)
    close = [100.0 + i for i in range(n)]
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1e3},
                        index=index)


class WithBar(tw.Strategy):
    """The pattern of pwb-toolbox's BaseStrategy: a bar opened in __init__, updated in next."""

    params = (("fail_at", 0),)

    def __init__(self):
        self.pbar = tqdm(total=10, disable=False, file=open(os.devnull, "w"))  # noqa: SIM115

    def next(self):
        self.pbar.update(1)
        if self.p.fail_at and len(self) == self.p.fail_at:
            raise RuntimeError("boom")


def engine(**kw):
    e = tw.Engine(stdstats=False)
    e.adddata(tw.feeds.PandasData(dataname=frame()), name="A")
    e.addstrategy(WithBar, **kw)
    return e


def test_bar_closed_at_the_end_of_the_run():
    strat = engine().run()[0]
    assert strat.pbar.disable          # tqdm marks a closed bar disabled
    assert strat.pbar.n == 10          # the run's values are untouched


def test_bar_closed_when_the_run_raises():
    e = engine(fail_at=4)
    with pytest.raises(RuntimeError, match="boom"):
        e.run()
    strat = e.runstrats[0][0]
    assert strat.pbar.disable
    assert strat.pbar.n == 4


SCRIPT = textwrap.dedent("""
    import os
    import pandas as pd
    from tqdm import tqdm
    import tradewind as tw

    class WithBar(tw.Strategy):
        def __init__(self):
            self.pbar = tqdm(total=10, file=open(os.devnull, "w"))
        def next(self):
            self.pbar.update(1)

    index = pd.bdate_range("2024-01-02", periods=10)
    close = [100.0 + i for i in range(10)]
    df = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1e3},
                      index=index)
    e = tw.Engine()
    e.adddata(tw.feeds.PandasData(dataname=df), name="A")
    e.addstrategy(WithBar)
    result = e.run()          # kept referenced until the interpreter shuts down
    print("done", e.broker.getvalue())
""")


def test_process_exits_cleanly_after_a_run_with_a_progress_bar():
    env = dict(os.environ, PYTHONPATH=SRC + os.pathsep + os.environ.get("PYTHONPATH", ""))
    proc = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True,
                          timeout=120, check=False)
    assert "done" in proc.stdout, proc.stderr[-2000:]
    assert proc.returncode == 0, f"exit {proc.returncode}: {proc.stderr[-2000:]}"
