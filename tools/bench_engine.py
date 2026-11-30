"""Engine cost per security-bar on a wide synthetic universe (spec/05 § 7.2).

    # the budget's case (spec/05 § 7.2): 4 000 names, about 3 years of daily bars
    python tools/bench_engine.py --symbols 4000 --years 3 --repeat 3 --json /tmp/bench_4000.json
    # the small case used while optimising (a few seconds)
    python tools/bench_engine.py --symbols 200 --bars 500

Scenarios, all on the same seeded bars (``--scenarios`` picks some):

* ``idle``: ``next`` does nothing -- the loop, the feeds, the broker pass and the mark;
* ``rebalance``: equal weight through ``order_target_percent`` on every name at each month's
  first bar -- the order path (batch acceptance, fills) on top;
* ``daily``: ``order_target_percent`` on every name at every bar, the weights rotating so
  that every name trades every bar -- the broker's worst case (phases 5 and 6 on a batch of
  one order per name);
* ``notified``: ``rebalance`` with ``notify_order`` and ``notify_trade`` defined, so every
  notification is built and delivered;
* ``reader``: ``next`` reads ``len(d)``, ``d.close[0]`` and ``d.close[-1]`` of every feed --
  what most strategies do on every bar;
* ``indicators``: an SMA(20) of every feed built in ``__init__``, read on every bar, and a
  weekly rotation into the names furthest above their average.

The figure is the wall time of ``Engine.run`` (feed start included, DataFrame building
excluded) divided by symbols × bars, best of ``--repeat``. The spec's budget is 3 µs per
security-bar on 4 000 names, about 0.6 µs of it for the engine.

``--engine backtrader`` times the reference engine on the same bars and the same strategy
classes, written against the compatible API (``Cerebro``, ``setcash``): run it **in the
oracle's own environment** (backtrader installed there, never in Tradewind's), for the
reference benchmark of spec/03 (``tools/bench_reference.sh``). Each scenario's final value
is recorded, so the two engines' runs can be checked equal as well as timed.

Each scenario runs in a fresh process (``--in-process`` to keep one), which records:

* ``rss_bars_mb``: the resident high-water mark once the bars are built, before any run;
* ``rss_peak_mb`` / ``rss_run_mb``: the high-water mark after the timed runs, and what the
  runs added to it (the engine's memory on top of the input DataFrames);
* ``nav`` and ``cash``: the account value and the cash after every ``next()``, from one more
  run outside the timing (``--no-nav`` skips it), with ``nav_sha256``, so the report compares
  the two engines bar by bar and not only at the end.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import types

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = "backtrader" if "--engine=backtrader" in sys.argv or (
    "--engine" in sys.argv[:-1] and sys.argv[sys.argv.index("--engine") + 1] == "backtrader") else "tradewind"
if ENGINE == "backtrader":
    # the reference engine, as a black box, in its own environment (clean-room rule 2)
    import backtrader as tw
else:
    # TRADEWIND_SRC points at another checkout's ``src`` to time it on the same bars
    sys.path.insert(0, os.environ.get("TRADEWIND_SRC") or os.path.join(os.path.dirname(HERE), "src"))
    import tradewind as tw


def frames(n_sym: int, n_bars: int, seed: int = 5):
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2018-01-01", periods=n_bars)
    rets = rng.normal(0.0003, 0.02, (n_bars, n_sym))
    close = 50 * np.exp(np.cumsum(rets, axis=0))
    openp = close * (1 + rng.normal(0, 0.003, (n_bars, n_sym)))
    high = np.maximum(openp, close) * 1.005
    low = np.minimum(openp, close) * 0.995
    # one name in ten lists up to 20 bars late, so the feeds are not all aligned
    late = np.where(rng.random(n_sym) < 0.1, rng.integers(1, 21, n_sym), 0)
    out = []
    for j in range(n_sym):
        s = late[j]
        out.append(pd.DataFrame({"open": openp[s:, j], "high": high[s:, j], "low": low[s:, j],
                                 "close": close[s:, j], "volume": 1e5}, index=index[s:]))
    return out


class Idle(tw.Strategy):
    def next(self):
        pass


class Rebalance(tw.Strategy):
    def __init__(self):
        self.month = None

    def next(self):
        m = self.datas[0].datetime.date(0).month
        if m != self.month:
            self.month = m
            w = 0.95 / len(self.datas)
            for d in self.datas:
                self.order_target_percent(d, target=w)


class Daily(tw.Strategy):
    def __init__(self):
        self.k = 0

    def next(self):
        self.k += 1
        w = 0.95 / len(self.datas)
        for i, d in enumerate(self.datas):
            self.order_target_percent(d, target=w * (0.5 + 0.5 * ((i + self.k) % 3)))


class Notified(Rebalance):
    def __init__(self):
        super().__init__()
        self.n_orders = 0
        self.n_trades = 0

    def notify_order(self, order):
        self.n_orders += 1

    def notify_trade(self, trade):
        self.n_trades += 1


class Reader(tw.Strategy):
    def next(self):
        total = 0.0
        for d in self.datas:
            if len(d) > 1:
                total += d.close[0] - d.close[-1]
        self.total = total


class Indicators(tw.Strategy):
    def __init__(self):
        self.sma = {d: tw.indicators.SMA(d, period=20) for d in self.datas}
        self.week = None

    def next(self):
        week = self.datetime.date(0).isocalendar()[1]
        scores = []
        for d in self.datas:
            m = self.sma[d][0]
            if not math.isnan(m) and len(d):
                scores.append((d.close[0] / m, d._name, d))
        if week == self.week or not scores:
            return
        self.week = week
        scores.sort(reverse=True)
        top = {id(d) for _, _, d in scores[: max(1, len(scores) // 10)]}
        w = 0.95 / max(1, len(scores) // 10)
        for _, _, d in scores:
            if id(d) in top:
                self.order_target_percent(d, target=w)
            elif self.getposition(d).size:
                self.order_target_percent(d, target=0.0)


SCENARIOS = {"idle": Idle, "rebalance": Rebalance, "daily": Daily, "notified": Notified, "reader": Reader,
             "indicators": Indicators}


def recording(strategy, nav, cash):
    """``strategy`` with its account value and its cash appended to ``nav`` and ``cash`` after
    each ``next()``: the check run, kept out of the timed runs, whose series are compared bar
    by bar between the two engines (``bench_report.py``). Equal cash with a value apart in its
    last bits is the known residual of the marked value (spec/02, ``cash + t``)."""
    def body(ns):
        def next(self):
            strategy.next(self)
            nav.append(self.broker.getvalue())
            cash.append(self.broker.getcash())

        ns["next"] = next

    return types.new_class(strategy.__name__ + "Nav", (strategy,), exec_body=body)


def run_once(strategy, fr, profile=None, nav=None, cash=None):
    if nav is not None:
        strategy = recording(strategy, nav, cash)
    engine = getattr(tw, "Engine", None) or tw.Cerebro
    engine = engine(stdstats=False)
    for i, f in enumerate(fr):
        engine.adddata(tw.feeds.PandasData(dataname=f), name=f"S{i}")
    engine.addstrategy(strategy)
    engine.broker.setcash(10_000_000)
    if profile is not None:
        engine.broker.set_profile(profile)
    gc.collect()
    t0 = time.perf_counter()
    engine.run()
    elapsed = time.perf_counter() - t0
    return elapsed, engine.broker.getvalue()


def peak_rss_mb() -> float:
    """The process's resident high-water mark, MB (``ru_maxrss``: bytes on macOS, KB on Linux)."""
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 2**10


def nav_digest(nav) -> str:
    return hashlib.sha256(np.asarray(nav, dtype=np.float64).tobytes()).hexdigest()


def one_scenario(name, args, n_bars):
    """One scenario in this process (a fresh one per scenario, so its memory is its own):
    the bars, ``--repeat`` timed runs, then one check run recording the value at every bar."""
    fr = frames(args.symbols, n_bars)
    gc.collect()
    base = peak_rss_mb()
    cls = SCENARIOS[name]
    times, value = [], None
    for _ in range(args.repeat):
        t, value = run_once(cls, fr, args.profile)
        times.append(t)
    peak = peak_rss_mb()
    out = {"seconds": min(times), "all_seconds": times, "final_value": value,
           "rss_bars_mb": base, "rss_peak_mb": peak, "rss_run_mb": max(0.0, peak - base)}
    if not args.no_nav:
        nav, cash = [], []
        _, check_value = run_once(cls, fr, args.profile, nav=nav, cash=cash)
        out.update(nav=nav, cash=cash, nav_sha256=nav_digest(nav), check_final_value=check_value)
    return out


def machine():
    """What the figures were measured on: they only compare within one machine."""
    import platform
    import subprocess

    cpu = platform.processor() or platform.machine()
    try:
        if sys.platform == "darwin":
            cpu = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True,
                                 text=True, check=False).stdout.strip() or cpu
        elif os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo") as fh:
                cpu = next((ln.split(":", 1)[1].strip() for ln in fh if ln.startswith("model name")), cpu)
    except OSError:
        pass
    try:
        version = tw.__version__
    except AttributeError:
        version = "?"
    info = {"cpu": cpu, "cores": os.cpu_count(), "os": platform.platform(), "python": platform.python_version(),
            "numpy": np.__version__, "pandas": pd.__version__, "engine_version": str(version)}
    if ENGINE == "tradewind":
        # the version string moves only at a release: the commit says which code was timed
        src = os.path.dirname(os.path.dirname(os.path.abspath(tw.__file__)))
        res = subprocess.run(["git", "-C", src, "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, check=False)
        if res.returncode == 0:
            info["engine_commit"] = res.stdout.strip()
    return info


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", type=int, default=4000)
    p.add_argument("--years", type=float, default=3.0)
    p.add_argument("--bars", type=int, default=None, help="bars per symbol (overrides --years)")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--scenarios", default=",".join(SCENARIOS), help="comma-separated, of: "
                   + ", ".join(SCENARIOS))
    p.add_argument("--json", default=None, help="write the figures there")
    p.add_argument("--profile", default=None, help="a model profile for the broker (``realistic``); "
                   "the default is the oracle's")
    p.add_argument("--engine", choices=("tradewind", "backtrader"), default="tradewind",
                   help="backtrader: the reference engine, in the oracle's environment only")
    p.add_argument("--no-nav", action="store_true",
                   help="skip the check run that records the value at every bar")
    p.add_argument("--in-process", action="store_true",
                   help="run every scenario in this process (faster to start; memory not per scenario)")
    p.add_argument("--child", default=None, help=argparse.SUPPRESS)
    p.add_argument("--child-out", default=None, help=argparse.SUPPRESS)
    args = p.parse_args()
    n_bars = args.bars or round(252 * args.years)
    if args.child:
        with open(args.child_out, "w") as fh:
            json.dump(one_scenario(args.child, args, n_bars), fh)
        return
    cells = args.symbols * n_bars
    out = {"symbols": args.symbols, "bars": n_bars, "engine": ENGINE, "repeat": args.repeat,
           "machine": machine()}
    for name in args.scenarios.split(","):
        if args.in_process:
            res = one_scenario(name, args, n_bars)
        else:
            # a fresh process per scenario: its resident peak is that scenario's alone
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "out.json")
                cmd = [sys.executable, os.path.abspath(__file__), "--engine", ENGINE,
                       "--symbols", str(args.symbols), "--bars", str(n_bars),
                       "--repeat", str(args.repeat), "--child", name, "--child-out", path]
                if args.profile:
                    cmd += ["--profile", args.profile]
                if args.no_nav:
                    cmd.append("--no-nav")
                subprocess.run(cmd, check=True)
                with open(path) as fh:
                    res = json.load(fh)
        best = res["seconds"]
        res["us_per_security_bar"] = best / cells * 1e6
        out[name] = res
        print(f"{name:10s} {args.symbols} x {n_bars}: {best:7.2f} s, "
              f"{best / cells * 1e6:.3f} us per security-bar, final value {res['final_value']!r}, "
              f"peak RSS {res['rss_peak_mb']:.0f} MB (+{res['rss_run_mb']:.0f} MB over the bars)")
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(out, fh, separators=(",", ":"))  # compact: the series are long


if __name__ == "__main__":
    main()
