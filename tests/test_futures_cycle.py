"""Rolls restricted to the liquid cycle of a root (spec/09 § 6.1), and the contract that stops
printing before its last trading date (platinum, April 2023). Synthetic data only."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

import tradewind as tw
from tradewind.futures import (
    LIQUID_CYCLES,
    MONTH_CODES,
    FutureContract,
    FutureExpiryError,
    FutureSpec,
    Roller,
    RollOnDate,
    RollOnVolume,
    add_futures,
    continuous,
    liquid_cycle,
)

START = 1_000_000.0


def _rows(root, contracts, start, days):
    """``contracts``: {symbol: (last_trade_date, {bar index: volume})}: a bar (close 100 + k)
    on each listed index only -- a session without a trade has no row, as in the catalogue."""
    idx = pd.bdate_range(start, periods=days)
    rows = []
    for sym, (ltd, bars) in contracts.items():
        for k, vol in bars.items():
            c = 100.0 + k
            rows.append((idx[k], sym, root, c, c, c, c, float(vol), pd.Timestamp(ltd)))
    return pd.DataFrame(rows, columns=["date", "symbol", "root", "open", "high", "low", "close", "volume",
                                       "last_trade_date"])


def test_month_code_and_cycle_lookup():
    c = FutureContract("GC", "GCM23", dt.date(2023, 6, 28), 100.0)
    assert c.month_code == "M"
    assert FutureContract("GC", "X1", dt.date(2023, 6, 28), 100.0, delivery_month=8).month_code == "Q"
    assert FutureContract("GC", "odd", dt.date(2023, 6, 28), 100.0).month_code is None
    with pytest.raises(ValueError):
        FutureContract("GC", "GCM23", dt.date(2023, 6, 28), 100.0, delivery_month=13)
    assert liquid_cycle("GC") == "GJMQVZ" == LIQUID_CYCLES["GC"]
    assert liquid_cycle("NIY") == "HMUZ"                     # yen Nikkei: quarterly, as NKD
    assert liquid_cycle("CL") == MONTH_CODES                # every month
    assert liquid_cycle("NOT_A_ROOT") == MONTH_CODES        # unknown root: every month
    assert liquid_cycle("GC", "all") == MONTH_CODES
    assert liquid_cycle("GC", {"GC": "mz"}) == "MZ"
    assert liquid_cycle("SI", {"GC": "MZ"}) == "HKNUZ"      # a mapping falls back to the table
    with pytest.raises(ValueError):
        liquid_cycle("GC", "MA")


def _gc_table():
    # GCG0 (Feb, in the cycle), GCH0 (Mar, serial), GCJ0 (Apr, in the cycle). From bar 2 the
    # serial month trades more than February; April only from bar 5.
    n = 30
    return _rows("GC", {
        "GCG0": ("2020-02-26", {k: (1000 if k < 2 else 100) for k in range(n)}),
        "GCH0": ("2020-03-27", {k: 500 for k in range(n)}),
        "GCJ0": ("2020-04-28", {k: (50 if k < 5 else 5000) for k in range(n)}),
    }, "2020-01-02", n)


def test_roll_on_volume_skips_serial_months():
    t = _gc_table()
    held = continuous(t, RollOnVolume(), "none")["symbol"]
    assert set(held) == {"GCG0", "GCJ0"}                    # never the serial March
    # J trades more than G from bar 5 (2020-01-09): decided there, held from the next session
    assert held.loc[pd.Timestamp("2020-01-09")] == "GCG0"
    assert held.loc[pd.Timestamp("2020-01-10")] == "GCJ0"
    # every month, as before the cycle: the serial month is held first
    every = continuous(t, RollOnVolume(cycle="all"), "none")["symbol"]
    assert every.loc[pd.Timestamp("2020-01-07")] == "GCH0"


def test_roll_on_date_skips_serial_months():
    t = _gc_table()
    # 30 days before February's last trading date (2020-01-27), the next contract in the
    # cycle is April, not March
    held = continuous(t, RollOnDate(30), "none")["symbol"]
    assert held.iloc[0] == "GCG0" and set(held) == {"GCG0", "GCJ0"}
    assert set(continuous(t, RollOnDate(30, cycle="all"), "none")["symbol"]) == {"GCG0", "GCH0"}


class _Hold(tw.Strategy):
    params = (("chain", None), ("rule", None))

    def __init__(self):
        self.roller = Roller(self, self.p.chain, self.p.rule)

    def next(self):
        self.roller.target(1)


def _platinum_april():
    """The shape of PLJ23: April trades into its delivery month, one lot a day, and prints
    nothing over its last four sessions (no trade, no row) before its last trading date
    (2020-04-28 here); May, a serial month, trades a lot or two on a few days; July, the
    next month of the cycle, trades every day."""
    idx = pd.bdate_range("2020-03-02", "2020-05-29")
    pos = {d: k for k, d in enumerate(idx)}
    last_print = pos[pd.Timestamp("2020-04-22")]
    april = {k: (2000 if k < 20 else 1) for k in range(last_print + 1)}
    may = {k: 1 for k in range(0, len(idx), 9)}
    july = {k: (300 if k < 20 else 20000) for k in range(len(idx))}
    return _rows("PL", {"PLJ0": ("2020-04-28", april), "PLK0": ("2020-05-27", may),
                        "PLN0": ("2020-07-29", july)}, "2020-03-02", len(idx))


def _run_platinum(rule):
    engine = tw.Engine()
    chain = add_futures(engine, _platinum_april(), {"PL": FutureSpec(multiplier=50.0)})["PL"]
    engine.addstrategy(_Hold, chain=chain, rule=rule)
    engine.broker.setcash(START)
    return engine.run()[0]


def test_contract_that_stops_printing_is_rolled_in_time_on_the_cycle():
    # every month: May is the next contract, it never trades more than April's one lot on
    # the same day (it has no bar on most days), April is held into its last week; the
    # forced roll five days before is placed on a contract that prints no more bar, so its
    # closing order never fills and the run stops at the expiry -- PLJ23 in the catalogue
    with pytest.raises(FutureExpiryError, match="PLJ0"):
        _run_platinum(RollOnVolume(cycle="all"))
    # on platinum's cycle (F, J, N, V) the next contract is July, which out-trades April
    # from mid-March: rolled weeks before the last trading date
    s = _run_platinum(RollOnVolume())
    assert [(r.old, r.new) for r in s.roller.rolls] == [("PLJ0", "PLN0")]
    assert tw.num2date(s.roller.rolls[0].time).date() < dt.date(2020, 4, 1)


def test_roll_on_volume_does_not_walk_out_a_strip():
    # a strip whose volume grows with the maturity (SOFR, fed funds): each contract out-trades
    # the one before it. The front may move to the second contract, never further out.
    n = 20
    t = _rows("XX", {f"XX{i}": (ltd, {k: 100 * (i + 1) for k in range(n)}) for i, ltd in enumerate(
        ["2020-03-18", "2020-06-17", "2020-09-16", "2020-12-16", "2021-03-17", "2021-06-16"])},
        "2020-01-02", n)
    held = continuous(t, RollOnVolume(), "none")["symbol"]
    assert set(held) <= {"XX0", "XX1"}
    # rank 2 follows: the contract after the front, never further
    second = continuous(t, RollOnVolume(rank=2), "none")["symbol"]
    assert set(second) <= {"XX1", "XX2"}
