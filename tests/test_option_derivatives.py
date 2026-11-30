"""Options as derivatives (spec/14): exercise and assignment in and out of the money, AM
cash settlement of an index option, options on futures delivering futures contracts, the
margin of short options, and the cost of a futures roll read from a cost-parameters table.
Synthetic data only."""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

import tradewind as tw
from tradewind.futures import FutureSpec, Roller, RollOnDate, add_futures
from tradewind.option_margin import BROAD_INDEX, EQUITY, OptionMargin, short_option_requirement
from tradewind.options import CALL, CASH, OPEN, PUT, OptionContract, OptionExpiry, add_options
from tradewind.realistic import CostTable, SpreadFeeModel

START = 100_000.0


def _underlying(closes, opens=None, start="2019-01-02"):
    idx = pd.bdate_range(start, periods=len(closes))
    c = np.asarray(closes, dtype=float)
    o = c if opens is None else np.asarray(opens, dtype=float)
    return pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c,
                         "volume": 1e6}, index=idx)


def _table(dates, contracts, prices, multiplier=100.0):
    rows = []
    for c, px in zip(contracts, prices):
        for d, p in zip(dates, px):
            if d.date() > c.expiry:
                break
            rows.append((c.symbol, d, c.underlying, pd.Timestamp(c.expiry), c.strike, c.right, p, p, p, p, 5.0,
                         multiplier))
    return pd.DataFrame(rows, columns=["symbol", "date", "underlying", "expiration", "strike", "option_type",
                                       "open", "high", "low", "close", "volume", "shares_per_contract"])


class _Script(tw.Strategy):
    params = (("script", None),)

    def __init__(self):
        self.values, self.cash, self.actions, self.statuses = [], [], [], []

    def notify_corporate_action(self, action):
        self.actions.append(action)

    def notify_order(self, order):
        if order.status in (order.Completed, order.Margin, order.Rejected):
            self.statuses.append((order.data._name, order.getstatusname()))

    def next(self):
        for name, size in self.p.script.get(len(self) - 1, ()):
            data = self.getdatabyname(name)
            (self.buy if size > 0 else self.sell)(data, size=abs(size))
        self.values.append(self.broker.getvalue())
        self.cash.append(self.broker.getcash())


def _run_stock(und, contracts, prices, script, cash=START, **kw):
    engine = tw.Engine()
    stock = engine.adddata(tw.feeds.PandasData(dataname=und), name="X")
    u = add_options(engine, stock, _table(und.index, contracts, prices), **kw)
    engine.addstrategy(_Script, script=script)
    engine.broker.setcash(cash)
    return engine, engine.run()[0], u


# -- exercise and assignment ------------------------------------------------------------------------


def test_long_call_in_the_money_is_exercised_and_out_of_the_money_expires():
    # expiry Friday 2019-01-04 (bar 2), the underlying closes at 108 that day
    und = _underlying([100, 104, 108, 109, 110])
    itm = OptionContract("X", dt.date(2019, 1, 4), 105.0, CALL)
    otm = OptionContract("X", dt.date(2019, 1, 4), 110.0, CALL)
    engine, s, u = _run_stock(und, [itm, otm], [[1.0, 1.5, 3.0], [0.5, 0.4, 0.1]],
                              {0: [(itm.symbol, 1), (otm.symbol, 1)]})
    by = {engine.broker.securities[a.security].symbol: a for a in s.actions}
    a, b = by[itm.symbol], by[otm.symbol]
    assert a.exercised and a.settle_price == 108.0 and a.delivered == 100 and a.cash == pytest.approx(-10_500)
    assert not b.exercised and b.delivered == 0 and b.cash == 0.0
    pos = engine.broker.getposition(engine.datas[0])
    assert (pos.size, pos.price) == (100, 105.0)
    # 150 + 40 paid at bar 1; the call worth 300 just before exercise is worth 100 x (108 - 105) after
    assert s.cash[3] == pytest.approx(START - 150 - 40 - 10_500)
    assert s.values[3] == pytest.approx(s.cash[3] + 100 * 109)
    # the out-of-the-money call is a loss of its premium
    assert engine.broker.portfolio.realized_pnl[u.feeds[otm.symbol].security.id] == pytest.approx(-40)


def test_naked_short_call_assigned_delivers_short_shares():
    und = _underlying([100, 100, 107, 106])
    c = OptionContract("X", dt.date(2019, 1, 4), 100.0, CALL)
    engine, s, _u = _run_stock(und, [c], [[2.0, 3.0, 7.0]], {0: [(c.symbol, -2)]})
    (a,) = [x for x in s.actions if isinstance(x, OptionExpiry)]
    assert a.exercised and a.quantity == -2 and a.delivered == -200 and a.cash == pytest.approx(20_000)
    pos = engine.broker.getposition(engine.datas[0])
    assert (pos.size, pos.price) == (-200, 100.0)
    # premium 600 in, shares sold at 100: marked at 106 the next bar
    assert s.values[3] == pytest.approx(START + 600 + 20_000 - 200 * 106)


def test_index_option_am_settlement_is_cash_at_the_next_open():
    # SPX-like monthly: cash settled on the open after the expiry date (Friday 01-04);
    # the index closes 3 000 on Friday and opens 3 040 on Monday
    und = _underlying([3000, 3000, 3000, 3020], opens=[3000, 3000, 3000, 3040])
    am = OptionContract("SPX", dt.date(2019, 1, 4), 3010.0, CALL, style="european", settlement=CASH,
                        settle_at=OPEN)
    pm = OptionContract("SPX", dt.date(2019, 1, 4), 2990.0, CALL, style="european", settlement=CASH)
    engine = tw.Engine()
    index = engine.adddata(tw.feeds.PandasData(dataname=und), name="SPX")
    t = _table(und.index, [am, pm], [[5.0, 5.0, 5.0], [12.0, 11.0, 10.0]])
    add_options(engine, index, t[t["symbol"] == am.symbol], settlement=CASH, settle_at=OPEN, symbol="SPX")
    add_options(engine, index, t[t["symbol"] == pm.symbol], settlement=CASH, symbol="SPX")
    engine.addstrategy(_Script, script={0: [(am.symbol, 1), (pm.symbol, 1)]})
    engine.broker.setcash(START)
    s = engine.run()[0]
    by = {engine.broker.securities[a.security].symbol: a for a in s.actions}
    assert by[am.symbol].settle_price == 3040.0 and by[am.symbol].cash == pytest.approx(30 * 100)
    assert by[pm.symbol].settle_price == 3000.0 and by[pm.symbol].cash == pytest.approx(10 * 100)
    assert engine.broker.getposition(index).size == 0
    assert s.cash[-1] == pytest.approx(START - 500 - 1_100 + 3_000 + 1_000)


def test_settle_at_is_checked():
    with pytest.raises(ValueError):
        OptionContract("X", dt.date(2019, 1, 4), 100.0, CALL, settle_at="noon")


# -- options on futures ---------------------------------------------------------------------------


SPEC = FutureSpec(multiplier=50.0, tick_size=0.25, initial_margin=12_000.0, maintenance_margin=11_000.0)


def _futures(closes, ltd="2019-03-15", symbol="ESH9"):
    idx = pd.bdate_range("2019-01-02", periods=len(closes))
    rows = [(d, symbol, "ES", c, c, c, c, 1e5, pd.Timestamp(ltd)) for d, c in zip(idx, closes)]
    return pd.DataFrame(rows, columns=["date", "symbol", "root", "open", "high", "low", "close", "volume",
                                       "last_trade_date"])


def _run_future_options(closes, contracts, prices, script, cash=START, **kw):
    engine = tw.Engine()
    chain = add_futures(engine, _futures(closes), {"ES": SPEC})["ES"]
    fut = chain.feed("ESH9")
    dates = pd.bdate_range("2019-01-02", periods=len(closes))
    u = add_options(engine, fut, _table(dates, contracts, prices, multiplier=50.0), symbol="ESH9", **kw)
    engine.addstrategy(_Script, script=script)
    engine.broker.setcash(cash)
    return engine, engine.run()[0], fut, u


def test_option_on_a_future_delivers_futures_at_the_strike():
    # quarterly option expiring 2019-01-04 on the March future, which settles 2 520 that day
    closes = [2500.0, 2510.0, 2520.0, 2530.0, 2525.0]
    call = OptionContract("ESH9", dt.date(2019, 1, 4), 2500.0, CALL, multiplier=50.0)
    put = OptionContract("ESH9", dt.date(2019, 1, 4), 2540.0, PUT, multiplier=50.0)
    engine, s, fut, _u = _run_future_options(
        closes, [call, put], [[10.0, 15.0, 20.0], [40.0, 35.0, 20.0]],
        {0: [(call.symbol, 2), (put.symbol, -1)]})
    by = {engine.broker.securities[a.security].symbol: a for a in s.actions}
    c, p = by[call.symbol], by[put.symbol]
    # the long calls become 2 long futures, the short put assigned 1 more: 3 long
    assert c.exercised and c.delivered == 2 and c.cash == 0.0
    assert p.exercised and p.delivered == 1 and p.cash == 0.0
    pos = engine.broker.getposition(fut)
    assert pos.size == 3
    # no notional changed hands; the first settlement (01-07, 2 530) pays both intrinsic values
    # and that day's move: 2 x (2530 - 2500) x 50 + 1 x (2530 - 2540) x 50
    premiums = -2 * 15.0 * 50 + 1 * 35.0 * 50
    assert s.cash[3] == pytest.approx(START + premiums + 2 * 30 * 50 - 10 * 50)
    # value conserved through the exercise: options worth 2 x 20 x 50 - 1 x 20 x 50 at 2 520
    assert s.values[2] == pytest.approx(START + premiums + 2 * 20 * 50 - 20 * 50)
    assert s.values[3] == pytest.approx(s.values[2] + 3 * 10 * 50)
    # the delivered position meets the futures rules from then on: settled the next day too
    assert s.cash[4] == pytest.approx(s.cash[3] + 3 * (2525 - 2530) * 50)


def test_option_on_a_future_closing_a_short_future_realises_its_pnl():
    closes = [2500.0, 2490.0, 2520.0, 2530.0]
    call = OptionContract("ESH9", dt.date(2019, 1, 4), 2500.0, CALL, multiplier=50.0)
    engine, s, fut, _u = _run_future_options(
        closes, [call], [[10.0, 8.0, 20.0]], {0: [("ESH9", -1), (call.symbol, 1)]})
    # short 1 future at 2 490 (bar 1 open), the call delivers a long one at 2 500: flat
    assert engine.broker.getposition(fut).size == 0
    assert engine.broker.portfolio.realized_pnl[fut.security.id] == pytest.approx((2490 - 2500) * 50)
    assert fut.security.id not in engine.broker.futures.reference
    # cash: -400 premium; the short settled at 2 520 on 01-04 (-30 x 50), then closed at 2 500 (+20 x 50)
    assert s.cash[-1] == pytest.approx(START - 400 - 1_500 + 1_000)


def test_cash_settled_option_on_a_future_pays_the_intrinsic_value():
    closes = [2500.0, 2510.0, 2520.0, 2530.0]
    call = OptionContract("ESH9", dt.date(2019, 1, 4), 2500.0, CALL, multiplier=50.0, settlement=CASH)
    engine, s, fut, _u = _run_future_options(closes, [call], [[10.0, 15.0, 20.0]], {0: [(call.symbol, 1)]},
                                             settlement=CASH)
    (a,) = [x for x in s.actions if isinstance(x, OptionExpiry)]
    assert a.cash == pytest.approx(20 * 50) and a.delivered == 0
    assert engine.broker.getposition(fut).size == 0


# -- the margin of short options --------------------------------------------------------------------


def test_requirement_formula():
    # put: 20 % of 100 less 5 out of the money = 15, above the floor 10 % of the strike (9.5)
    assert short_option_requirement(PUT, 95.0, 2.0, 100.0) == pytest.approx(2.0 + 15.0)
    # far out of the money: the floor
    assert short_option_requirement(PUT, 70.0, 0.1, 100.0) == pytest.approx(0.1 + 7.0)
    assert short_option_requirement(CALL, 150.0, 0.1, 100.0) == pytest.approx(0.1 + 10.0)
    # in the money call, broad-based index rates
    assert short_option_requirement(CALL, 90.0, 11.0, 100.0, *BROAD_INDEX) == pytest.approx(11.0 + 15.0)
    assert short_option_requirement(CALL, 90.0, 11.0, float("nan")) == 11.0
    with pytest.raises(ValueError):
        OptionMargin(rates=(0.1, 0.2))
    assert EQUITY == (0.20, 0.10)


def test_naked_short_put_needs_margin_and_a_covered_call_does_not():
    und = _underlying([100.0] * 6)
    put = OptionContract("X", dt.date(2019, 1, 31), 95.0, PUT)
    call = OptionContract("X", dt.date(2019, 1, 31), 105.0, CALL)
    prices = [[2.0] * 6, [1.0] * 6]
    # 1 put needs 100 x (2 + 15) = 1 700 against 1 000 of cash + 200 of premium: refused
    _e, s, _u = _run_stock(und, [put, call], prices, {0: [(put.symbol, -1)]}, cash=1_000.0,
                           margin=OptionMargin())
    assert s.statuses == [(put.symbol, "Margin")]
    # with 2 000 it passes, and a second put on the next bar does not (2 x 1 700 > 2 400)
    _e, s, u = _run_stock(und, [put, call], prices, {0: [(put.symbol, -1)], 1: [(put.symbol, -1)]},
                          cash=2_000.0, margin=OptionMargin())
    assert s.statuses == [(put.symbol, "Completed"), (put.symbol, "Margin")]
    feed = u.feeds[put.symbol]
    assert feed.security.models.buying_power.maintenance_margin(feed.security, -1, 2.0) == pytest.approx(1_700)
    # without a margin model the same short sales go through (the account's cash rule)
    _e, s, _u = _run_stock(und, [put, call], prices, {0: [(put.symbol, -1)], 1: [(put.symbol, -1)]},
                           cash=2_000.0)
    assert s.statuses == [(put.symbol, "Completed"), (put.symbol, "Completed")]
    # 100 shares cover one call: no margin for it, the second one is naked
    _e, s, _u = _run_stock(und, [put, call], prices, {0: [("X", 100)], 1: [(call.symbol, -1)],
                                                      2: [(call.symbol, -1)]},
                           cash=10_500.0, margin=OptionMargin())
    assert s.statuses == [("X", "Completed"), (call.symbol, "Completed"), (call.symbol, "Margin")]


def test_buying_options_asks_no_margin():
    und = _underlying([100.0] * 4)
    put = OptionContract("X", dt.date(2019, 1, 31), 95.0, PUT)
    _e, s, _u = _run_stock(und, [put], [[2.0] * 4], {0: [(put.symbol, 4)], 1: [(put.symbol, -4)]},
                           cash=1_000.0, margin=OptionMargin())
    assert s.statuses == [(put.symbol, "Completed"), (put.symbol, "Completed")]


def test_short_option_on_a_future_asks_the_futures_margin():
    closes = [2500.0] * 5
    put = OptionContract("ESH9", dt.date(2019, 1, 31), 2400.0, PUT, multiplier=50.0)
    _e, s, _f, _u = _run_future_options(closes, [put], [[10.0] * 5], {0: [(put.symbol, -1)]}, cash=12_000.0,
                                        margin=OptionMargin())
    # 12 000 of cash + 500 of premium cover exactly 500 of value + 12 000 of futures margin
    assert s.statuses == [(put.symbol, "Completed")]
    _e, s, _f, _u = _run_future_options(closes, [put], [[10.0] * 5], {0: [(put.symbol, -1)]}, cash=11_999.0,
                                        margin=OptionMargin())
    assert s.statuses == [(put.symbol, "Margin")]


# -- the cost of a futures roll, from a cost-parameters table -----------------------------------------


class _Roll(tw.Strategy):
    params = (("chain", None),)

    def __init__(self):
        self.roller = Roller(self, self.p.chain, RollOnDate(3))

    def next(self):
        self.roller.target(2)


def _roll_table():
    idx = pd.bdate_range("2020-01-02", periods=10)
    rows = []
    for sym, ltd, closes in (("CLG0", "2020-01-10", [50.0, 50.0, 51.0, 52.0, 53.0, 54.0, 55.0]),
                             ("CLH0", "2020-02-20", [55.0 + k for k in range(10)])):
        for d, c in zip(idx, closes):
            rows.append((d, sym, "CL", c, c, c, c, 1e6, pd.Timestamp(ltd)))
    return pd.DataFrame(rows, columns=["date", "symbol", "root", "open", "high", "low", "close", "volume",
                                       "last_trade_date"])


#: the layout of the published futures cost table: one row per contract and year
ROLL_COSTS = pd.DataFrame({"symbol": ["CLG0", "CLH0"], "year": [2020, 2020], "spread_bps": [4.0, 10.0],
                           "lambda_bps": [np.nan, np.nan], "roll_bps": [np.nan, 7.0]})


@pytest.mark.parametrize("how", ["profile", "set_models"])
def test_roll_pays_the_spread_of_each_contract_and_year(how):
    costs = CostTable.from_frame(ROLL_COSTS)
    engine = tw.Engine()
    spec = FutureSpec(multiplier=1000.0, tick_size=0.01, initial_margin=6000.0, maintenance_margin=5000.0)
    chain = add_futures(engine, _roll_table(), {"CL": spec})["CL"]
    if how == "profile":
        engine.broker.set_profile("realistic", costs=costs)
    else:
        for feed in chain.feeds.values():
            engine.broker.set_models(feed, fee=SpreadFeeModel(costs))
    engine.addstrategy(_Roll, chain=chain)
    engine.broker.setcash(START)
    s = engine.run()[0]
    # the contracts kept their futures margin under either way of setting the costs
    assert all(type(f.security.models.buying_power).__name__ == "FuturesMargin" for f in chain.feeds.values())
    (roll,) = s.roller.rolls
    sell, buy = roll.orders
    assert sell.status == sell.Completed and buy.status == buy.Completed
    # each leg pays half its own contract's spread on its notional: 2 x 53 x 1000 x 2 bp,
    # 2 x 59 x 1000 x 5 bp -- the roll's cost is what its two fills cost
    assert sell.executed.comm == pytest.approx(2 * 53.0 * 1000 * 2e-4)
    assert buy.executed.comm == pytest.approx(2 * 59.0 * 1000 * 5e-4)
    entry = 2 * 50.0 * 1000 * 2e-4
    pnl = 2 * (53 - 50) * 1000 + 2 * (64 - 59) * 1000
    assert engine.broker.getvalue() == pytest.approx(START + pnl - entry - sell.executed.comm - buy.executed.comm)


# -- spreads, covers and the daily margin call (spec/14 § 2.2-2.3) -------------------------------------


from tradewind.option_margin import (
    OptionMarginCall,
    account_requirement,
    option_spread,
    spread_requirement,
)


def test_spread_requirement_formula():
    assert spread_requirement(PUT, 95.0, 90.0) == 5.0           # bull put (credit): the width
    assert spread_requirement(PUT, 90.0, 95.0) == 0.0           # bear put (debit): nothing
    assert spread_requirement(CALL, 100.0, 105.0) == 5.0        # bear call (credit)
    assert spread_requirement(CALL, 105.0, 100.0) == 0.0        # bull call (debit)


def _held(und, contracts, prices, positions, margin=None):
    """Run a script placing ``positions`` on bar 0 with ample cash; return the engine."""
    engine, s, u = _run_stock(und, contracts, prices, {0: positions}, cash=1_000_000.0,
                              margin=margin or OptionMargin())
    return engine, s, u


def test_account_requirement_pairs_spreads_and_covers():
    und = _underlying([100.0] * 4)
    jan, feb = dt.date(2019, 1, 31), dt.date(2019, 2, 28)
    p95, p90 = OptionContract("X", jan, 95.0, PUT), OptionContract("X", jan, 90.0, PUT)
    p95_feb = OptionContract("X", feb, 95.0, PUT)
    c105, c100_feb = OptionContract("X", jan, 105.0, CALL), OptionContract("X", feb, 100.0, CALL)
    prices = [[2.0] * 4, [1.0] * 4, [3.0] * 4, [1.5] * 4, [4.0] * 4]
    contracts = [p95, p90, p95_feb, c105, c100_feb]
    engine, _s, u = _held(und, contracts, prices, [])
    broker = engine.broker
    sid = {c.symbol: u.feeds[c.symbol].security.id for c in contracts}
    stock = engine.datas[0].security.id
    naked_p95 = 100 * (2.0 + 15.0)
    # a naked put
    total, _ = account_requirement(broker, {sid[p95.symbol]: -1})
    assert total == pytest.approx(naked_p95)
    # bull put spread: the width, 5 x 100
    total, (line,) = account_requirement(broker, {sid[p95.symbol]: -2, sid[p90.symbol]: 2})
    assert total == pytest.approx(2 * 500) and line.paired == 2 and line.naked == 0
    # calendar: the same strike bought for a later month asks nothing
    total, _ = account_requirement(broker, {sid[p95.symbol]: -1, sid[p95_feb.symbol]: 1})
    assert total == 0.0
    # a long expiring before the short does not pair: the February put sold is naked
    total, _ = account_requirement(broker, {sid[p95_feb.symbol]: -1, sid[p95.symbol]: 1})
    assert total == pytest.approx(100 * (3.0 + 15.0))
    # half paired: 3 short against 1 long
    total, (line,) = account_requirement(broker, {sid[p95.symbol]: -3, sid[p90.symbol]: 1})
    assert line.paired == 1 and line.naked == 2 and total == pytest.approx(500 + 2 * naked_p95)
    # diagonal call: short January 105 against a long February 100 (debit): nothing
    total, _ = account_requirement(broker, {sid[c105.symbol]: -1, sid[c100_feb.symbol]: 1})
    assert total == 0.0
    # a short put covered by 100 short shares; a call by 100 long ones
    assert account_requirement(broker, {sid[p95.symbol]: -1, stock: -100})[0] == 0.0
    assert account_requirement(broker, {sid[c105.symbol]: -1, stock: 100})[0] == 0.0
    # a call and a put are not paired with each other
    total, _ = account_requirement(broker, {sid[p95.symbol]: -1, sid[c100_feb.symbol]: 1})
    assert total == pytest.approx(naked_p95)


def test_option_spread_is_all_or_none():
    und = _underlying([100.0] * 5)
    jan = dt.date(2019, 1, 31)
    p95, p90 = OptionContract("X", jan, 95.0, PUT), OptionContract("X", jan, 90.0, PUT)
    prices = [[2.0] * 5, [1.0] * 5]

    class Spread(tw.Strategy):
        params = (("n", 1),)

        def __init__(self):
            self.statuses = []
            self.group = None

        def notify_order(self, order):
            if order.status in (order.Completed, order.Margin):
                self.statuses.append((order.data._name, order.getstatusname()))

        def next(self):
            if len(self) == 1:
                self.group = option_spread(self, [(self.getdatabyname(p90.symbol), self.p.n),
                                                  (self.getdatabyname(p95.symbol), -self.p.n)])

    def run(cash, n):
        engine = tw.Engine()
        stock = engine.adddata(tw.feeds.PandasData(dataname=und), name="X")
        add_options(engine, stock, _table(und.index, [p95, p90], prices), margin=OptionMargin())
        engine.addstrategy(Spread, n=n)
        engine.broker.setcash(cash)
        return engine, engine.run()[0]

    # 2 bull put spreads: -200 + 400 of premiums, 2 x 500 of requirement; 1 000 of cash is
    # short of a naked put (1 700) but covers the spread
    engine, s = run(1_000.0, 2)
    assert sorted(s.statuses) == [(p90.symbol, "Completed"), (p95.symbol, "Completed")]
    assert engine.broker.cash == pytest.approx(1_000 - 200 + 400)
    # 600 + 200 of net credit < 1 000: both legs refused, none fills
    engine, s = run(600.0, 2)
    assert sorted(s.statuses) == [(p90.symbol, "Margin"), (p95.symbol, "Margin")]
    assert not s.group.legged and s.group.accepted is False
    with pytest.raises(ValueError):
        option_spread(s, [(engine.datas[0], 1), (engine.datas[1], -1)])      # shares are not a leg


@pytest.mark.parametrize("policy", ["liquidate", "record"])
def test_daily_margin_call_buys_back_naked_puts(policy):
    # 10 puts sold at 2.00 against 20 000: requirement 10 x 1 700 = 17 000 < 22 000 of cash;
    # the underlying falls to 80 and the put to 15.50: 10 x 100 x (15.50 + 16) = 31 500
    und = _underlying([100.0, 100.0, 80.0, 80.0, 80.0, 80.0])
    put = OptionContract("X", dt.date(2019, 1, 31), 95.0, PUT)
    prices = [[2.0, 2.0, 15.5, 15.5, 15.5, 15.5]]
    engine, _s, u = _run_stock(und, [put], prices, {0: [(put.symbol, -10)]}, cash=20_000.0,
                              margin=OptionMargin(on_margin_call=policy))
    book = engine.broker.option_margin
    feed = u.feeds[put.symbol]
    assert book.on_margin_call == policy
    call = book.margin_calls[0]
    assert isinstance(call, OptionMarginCall)
    assert call.cash == pytest.approx(22_000) and call.requirement == pytest.approx(31_500)
    if policy == "record":
        assert not call.orders and engine.broker.getposition(feed).size == -10
        assert len(book.margin_calls) >= 2           # recorded at every mark under it
        return
    # buying back k puts frees 3 150 of requirement for 1 550 of cash: k = ceil(9 500 / 1 600) = 6
    (order,) = call.orders
    assert order.size == 6 and order.status == order.Completed
    assert engine.broker.getposition(feed).size == -4
    total, _ = account_requirement(engine.broker)
    assert engine.broker.cash >= total
    assert len(book.margin_calls) == 1


def test_no_margin_model_no_book():
    und = _underlying([100.0] * 3)
    put = OptionContract("X", dt.date(2019, 1, 31), 95.0, PUT)
    engine, _s, _u = _run_stock(und, [put], [[2.0] * 3], {0: [(put.symbol, -1)]})
    assert engine.broker._tw_options is None
