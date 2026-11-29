"""Several contracts of one futures root held at once (spec/09 § 11): positions, margin,
settlement and expiry per contract; rank rules; a ``Roller`` with legs; a Goldman-style roll
spread over five days from the first to the second contract; calendar spreads placed as one
all-or-none group. Synthetic data only."""

from __future__ import annotations

import pandas as pd
import pytest

import tradewind as tw
from tradewind.futures import (
    CalendarSpread,
    FutureExpiryError,
    FutureSpec,
    Roller,
    RollOnDate,
    RollOnVolume,
    add_futures,
    calendar_spread,
)

START = 100_000.0
SPEC = FutureSpec(multiplier=1000.0, tick_size=0.01, initial_margin=6000.0, maintenance_margin=5000.0,
                  commission=2.5)


def _table(contracts, start="2020-01-02"):
    """``contracts``: {symbol: (last_trade_date, closes, volumes or None)}; one row per
    business day from ``start``; open = close."""
    rows = []
    idx = pd.bdate_range(start, periods=max(len(v[1]) for v in contracts.values()))
    for sym, (ltd, closes, vols) in contracts.items():
        for k, (d, c) in enumerate(zip(idx, closes)):
            if c is None:
                continue
            rows.append((d, sym, "CL", c, c + 1.0, c - 1.0, c, vols[k] if vols else 100.0, pd.Timestamp(ltd)))
    return pd.DataFrame(rows, columns=["date", "symbol", "root", "open", "high", "low", "close", "volume",
                                       "last_trade_date"])


class _Each(tw.Strategy):
    """Calls ``step(strategy, bar)`` each bar; records value, cash and positions."""

    params = (("step", None), ("chain", None), ("make", None))

    def __init__(self):
        self.values, self.cash, self.held, self.statuses = [], [], [], []
        self.roller = self.p.make(self) if self.p.make is not None else None

    def notify_order(self, order):
        self.statuses.append((order.data._name, order.getstatusname()))

    def next(self):
        self.p.step(self, len(self) - 1)
        self.values.append(self.broker.getvalue())
        self.cash.append(self.broker.getcash())
        self.held.append({c.symbol: self.broker.getposition(self.p.chain.feed(c)).size
                          for c in self.p.chain.contracts})


def _run(table, step, make=None, cash=START, spec=SPEC, **kw):
    engine = tw.Engine()
    chain = add_futures(engine, table, {"CL": spec}, **kw)["CL"]
    engine.addstrategy(_Each, step=step, chain=chain, make=make)
    engine.broker.setcash(cash)
    return engine, engine.run()[0], chain


# -- compatibility and rank rules ------------------------------------------------------------------------


def test_rank_one_rules_read_as_before():
    assert repr(RollOnDate()) == "RollOnDate(days_before=7, cycle=None)"
    assert repr(RollOnVolume(5, "all")) == "RollOnVolume(days_before=5, cycle='all')"
    assert repr(RollOnDate(rank=2)) == "RollOnDate(days_before=7, cycle=None, rank=2)"
    assert RollOnDate() == RollOnDate(7, None, 1)
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            RollOnDate(rank=bad)


def _three():
    return _table({"CLG0": ("2020-01-20", [50.0] * 30, None),
                   "CLH0": ("2020-02-20", [51.0] * 30, None),
                   "CLJ0": ("2020-03-20", [52.0] * 30, None)})


def test_rank_rules_pick_the_kth_contract_of_the_cycle():
    from tradewind.futures import _TableChain, future_table

    chain = _TableChain("CL", future_table(_three()))
    day = pd.Timestamp("2020-01-06").date()
    assert RollOnDate(3).choose(chain, day, None).symbol == "CLG0"
    assert RollOnDate(3, rank=2).choose(chain, day, None).symbol == "CLH0"
    assert RollOnDate(3, rank=3).choose(chain, day, None).symbol == "CLJ0"
    assert RollOnDate(3, rank=4).choose(chain, day, None) is None
    late = pd.Timestamp("2020-01-17").date()                     # CLG0 within 3 days
    assert RollOnDate(3, rank=2).choose(chain, late, None).symbol == "CLJ0"


def test_volume_rank_two_rolls_on_the_bar_the_front_does():
    # CLH0 out-trades CLG0 from bar 3: the front moves G -> H, rank 2 H -> J on the same day
    vol_g = [1000, 1000, 900, 400] + [300] * 26
    vol_h = [100, 200, 500, 800] + [900] * 26
    t = _table({"CLG0": ("2020-01-31", [50.0] * 30, vol_g),
                "CLH0": ("2020-02-28", [51.0] * 30, vol_h),
                "CLJ0": ("2020-03-31", [52.0] * 30, [10.0] * 30)})
    picks = []

    def step(s, bar):
        legs = s.roller.active_legs()
        picks.append((legs["r1"].symbol, legs["r2"].symbol))
        s.roller.target({"r1": 1, "r2": -1})

    make = lambda s: Roller(s, s.p.chain, legs={"r1": RollOnVolume(1), "r2": RollOnVolume(1, rank=2)})
    _e, s, _c = _run(t, step, make)
    assert picks[:3] == [("CLG0", "CLH0")] * 3
    assert picks[3:6] == [("CLH0", "CLJ0")] * 3
    # each leg rolled once; the near leg's new contract is the far leg's old one: one order
    # on CLH0 (from -1 to +1, a buy of 2)
    assert [(r.leg, r.old, r.new, r.quantity) for r in s.roller.rolls] == [
        ("r1", "CLG0", "CLH0", 1.0), ("r2", "CLH0", "CLJ0", -1.0)]
    assert s.held[-1] == {"CLG0": 0, "CLH0": 1, "CLJ0": -1}
    orders = s.roller.rolls[0].orders
    assert sorted((o.data._name, o.size) for o in orders) == [("CLG0", -1), ("CLH0", 2)]


# -- per-contract positions, margin, settlement, expiry ----------------------------------------------------


def test_two_contracts_of_a_root_are_two_positions():
    t = _table({"CLG0": ("2020-01-10", [50.0, 50.0, 51.0, 52.0, 52.0, 52.0, 52.0], None),
                "CLH0": ("2020-02-20", [55.0, 55.0, 55.5, 55.0, 56.0, 56.0, 56.0, 57.0, 57.0], None)})

    def step(s, bar):
        if bar == 0:
            s.roller.target({"CLG0": 2, "CLH0": -1})

    engine, s, _chain = _run(t, step, make=lambda s: Roller(s, s.p.chain), at_expiry="close")
    book = engine.broker.futures
    # both held from bar 1, each with its own settlement reference
    assert s.held[1] == {"CLG0": 2, "CLH0": -1}
    # the initial margin is per contract: 3 x 6 000
    assert s.cash[1] == pytest.approx(START - 3 * 2.5)
    by = {}
    for v in book.variation:
        by.setdefault(engine.broker.securities[v.security].feed._name, []).append(v.amount)
    # filled at the open of bar 1, which is its close: no variation that day
    assert by["CLG0"][:3] == pytest.approx([0.0, 2 * 1.0 * 1000, 2 * 1.0 * 1000])
    assert by["CLH0"][:3] == pytest.approx([0.0, -1 * 0.5 * 1000, -1 * -0.5 * 1000])
    # CLG0 expires (closed by force at its last settlement); CLH0 stays, untouched
    forced = [e for e in book.expiries if e.forced]
    assert len(forced) == 1 and engine.broker.securities[forced[0].security].feed._name == "CLG0"
    assert s.held[-1] == {"CLG0": 0, "CLH0": -1}
    assert book.requirement(engine.broker, "initial") == pytest.approx(6000.0)
    # the account adds up: G from 50 to 52 on 2, H from 55 to 57 short 1; fees on 2 + 1
    # contracts opened and 2 closed by force (H is still open)
    assert s.values[-1] == pytest.approx(START + 2 * 2 * 1000 - 2 * 1000 - 5 * 2.5)


def test_expiry_of_one_leg_still_stops_the_run_by_default():
    t = _table({"CLG0": ("2020-01-06", [50.0] * 4, None), "CLH0": ("2020-02-20", [51.0] * 8, None)})

    def step(s, bar):
        if bar == 0:
            s.roller.target({"CLG0": 1, "CLH0": -1})

    with pytest.raises(FutureExpiryError, match="CLG0"):
        _run(t, step, make=lambda s: Roller(s, s.p.chain))


def test_margin_requirement_sums_the_legs():
    t = _table({"CLG0": ("2020-02-10", [50.0] * 5, None), "CLH0": ("2020-03-20", [51.0] * 5, None)})

    def step(s, bar):
        if bar == 0:
            s.roller.target({"CLG0": 1, "CLH0": 1})
        if bar == 1:
            s.roller.target({"CLG0": 2, "CLH0": 1})     # a third contract: 18 000 > 17 000

    engine, s, _chain = _run(t, step, make=lambda s: Roller(s, s.p.chain), cash=17_000.0)
    assert s.held[-1] == {"CLG0": 1, "CLH0": 1}
    assert ("CLG0", "Margin") in s.statuses
    assert engine.broker.futures.requirement(engine.broker, "initial") == pytest.approx(12_000.0)


# -- a Goldman-style roll: rank 1 to rank 2 over five days --------------------------------------------------


def _goldman_table():
    # CLG0 expires 2020-01-31; the roll runs on bars 5 to 9 (2020-01-09 .. 01-15)
    g = [50.0 + 0.1 * k for k in range(22)]
    h = [51.0 + 0.2 * k for k in range(30)]
    return _table({"CLG0": ("2020-01-31", g, None), "CLH0": ("2020-02-28", h, None),
                   "CLJ0": ("2020-03-31", [53.0] * 30, None)})


def _goldman_step(n=10, first=5, days=5):
    def step(s, bar):
        if bar == 0:
            s.pinned = s.roller.active_legs()            # the contracts of ranks 1 and 2 now
            s.roller.target({"front": n})
        elif first <= bar < first + days:
            k = bar - first + 1                          # 1 .. 5: a fifth of the book a day
            old, new = s.pinned["front"].symbol, s.pinned["next"].symbol
            s.roller.target({old: n * (days - k) // days, new: n * k // days})
    return step


def _goldman_roller(s):
    return Roller(s, s.p.chain, legs={"front": RollOnDate(3), "next": RollOnDate(3, rank=2)})


def test_goldman_roll_moves_a_fifth_a_day_from_rank_one_to_rank_two():
    t = _goldman_table()
    engine, s, chain = _run(t, _goldman_step(), _goldman_roller)
    held = [(h["CLG0"], h["CLH0"]) for h in s.held]
    # the orders of bar b fill at the open of bar b + 1
    assert held[1:6] == [(10, 0)] * 5
    assert held[6:11] == [(8, 2), (6, 4), (4, 6), (2, 8), (0, 10)]
    assert held[-1] == (0, 10) and s.held[-1]["CLJ0"] == 0
    # five days, two orders each (sell 2 of the old, buy 2 of the new); the margin is
    # constant at 10 contracts through the roll
    pf = engine.broker.portfolio
    fills = [o for o in engine.broker.orders if o.status == o.Completed]
    assert len(fills) == 1 + 2 * 5
    assert all(abs(o.executed.size) == 2 for o in fills[1:])
    assert engine.broker.futures.requirement(engine.broker, "initial") == pytest.approx(10 * 6000.0)
    # the account adds up: each fifth of the book earned its own contract's moves
    g = t[t.symbol == "CLG0"].set_index("date")["close"].to_numpy()
    h = t[t.symbol == "CLH0"].set_index("date")["close"].to_numpy()
    pnl = 0.0
    for k in range(1, 6):                                # sold 2 G and bought 2 H at bar 5 + k
        pnl += 2 * (g[5 + k] - g[1]) * 1000 + 2 * (h[-1] - h[5 + k]) * 1000
    fees = 10 * 2.5 + 5 * 2 * 2 * 2.5
    assert s.values[-1] == pytest.approx(START + pnl - fees)
    realised = sum(pf.realized_pnl[chain.feed(c).security.id] for c in ("CLG0",))
    assert realised == pytest.approx(sum(2 * (g[5 + k] - g[1]) * 1000 for k in range(1, 6)))


# -- calendar spreads -----------------------------------------------------------------------------------------


def _spread_table():
    return _table({"CLG0": ("2020-02-10", [50.0, 50.0, 50.5, 51.0, 51.5, 52.0], None),
                   "CLH0": ("2020-03-20", [51.0, 51.0, 51.2, 51.4, 51.6, 51.8], None)})


def test_calendar_spread_is_two_legs_margined_as_outrights():
    def step(s, bar):
        if bar == 0:
            s.spread = calendar_spread(s, "CLG0", "CLH0", 2, chain=s.p.chain)
        if bar == 3:
            s.out = calendar_spread(s, "CLG0", "CLH0", -2, chain=s.p.chain)

    _engine, s, _chain = _run(_t := _spread_table(), step)
    assert isinstance(s.spread, CalendarSpread)
    assert [(o.data._name, o.size) for o in s.spread.orders] == [("CLG0", 2), ("CLH0", -2)]
    assert s.spread.accepted and s.spread.filled and not s.spread.legged
    assert s.held[1] == {"CLG0": 2, "CLH0": -2}
    assert s.held[-1] == {"CLG0": 0, "CLH0": 0}
    # long the near from 50.0 to 51.5, short the far from 51.0 to 51.6; four fills of 2
    pnl = 2 * (51.5 - 50.0) * 1000 - 2 * (51.6 - 51.0) * 1000
    assert s.values[-1] == pytest.approx(START + pnl - 4 * 2 * 2.5)


def test_calendar_spread_is_all_or_none_at_acceptance():
    # 20 000 of cash: one leg of 2 (12 000) fits, both (24 000) do not -> both refused
    def step(s, bar):
        if bar == 0:
            s.spread = calendar_spread(s, "CLG0", "CLH0", 2, chain=s.p.chain)

    _engine, s, _chain = _run(_spread_table(), step, cash=20_000.0)
    assert s.spread.accepted is False
    assert [st for name, st in s.statuses if st == "Margin"] == ["Margin", "Margin"]
    assert s.held[-1] == {"CLG0": 0, "CLH0": 0}
    assert s.values[-1] == pytest.approx(20_000.0)


def test_spread_is_refused_as_a_group_at_the_fill():
    # accepted at phase 5 against the book then open (CLJ0), refused at the fill: an order on
    # CLK0 accepted earlier, waiting for a bar, fills first in the same pass and takes the
    # margin the spread counted on
    t = _table({"CLG0": ("2020-02-10", [50.0] * 5, None),
                "CLH0": ("2020-03-20", [51.0] * 5, None),
                "CLJ0": ("2020-04-20", [60.0] * 5, None),
                "CLK0": ("2020-05-20", [61.0, 61.0, None, 61.0, 61.0], None)})

    def step(s, bar):
        if bar == 0:
            s.buy(data=s.p.chain.feed("CLJ0"), size=1)
        if bar == 1:
            s.buy(data=s.p.chain.feed("CLK0"), size=1)
        if bar == 2:
            s.spread = calendar_spread(s, "CLG0", "CLH0", 1, chain=s.p.chain)

    _engine, s, _chain = _run(t, step, cash=21_000.0)
    assert s.spread.accepted is True and s.spread.filled is False
    assert s.held[-1] == {"CLG0": 0, "CLH0": 0, "CLJ0": 1, "CLK0": 1}
    assert [name for name, st in s.statuses if st == "Margin"] == ["CLG0", "CLH0"]


def test_linked_roller_target_is_one_group():
    # 17 000 of cash: one contract more fits (12 000), the two-leg change does not
    t = _spread_table()

    def step(s, bar):
        if bar == 0:
            s.roller.target({"CLG0": 1})
        if bar == 1:
            s.roller.target({"CLG0": 2, "CLH0": -1}, link=True)

    _engine, s, _chain = _run(t, step, make=lambda s: Roller(s, s.p.chain), cash=17_000.0)
    group = s.roller.spreads[0]
    assert group.accepted is False and len(group.orders) == 2
    assert s.held[-1] == {"CLG0": 1, "CLH0": 0}


def test_spread_needs_two_contracts_and_a_size():
    t = _spread_table()

    def step(s, bar):
        if bar == 0:
            with pytest.raises(ValueError):
                calendar_spread(s, "CLG0", "CLG0", 1, chain=s.p.chain)
            with pytest.raises(ValueError):
                calendar_spread(s, "CLG0", "CLH0", 0, chain=s.p.chain)

    _run(t, step)


def test_roller_with_legs_refuses_a_bare_number():
    t = _spread_table()

    def step(s, bar):
        if bar == 0:
            with pytest.raises(ValueError, match="legs"):
                s.roller.target(1)

    _run(t, step, make=lambda s: Roller(s, s.p.chain, legs={"a": RollOnDate(1)}))
