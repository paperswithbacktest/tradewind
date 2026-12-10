"""The Reg T margin account (``broker.set_margin``, ``tradewind.margin``).

What it promises: an order the cash check refuses is financed by margin within Reg T and
refused beyond it (cause ``reg_t_limit``); a debit pays interest at the reference rate plus
the schedule's spread, ACT/360; a book under its maintenance margin is cut; and a run the
cash never refuses nor leaves in debit is the oracle's run, bit for bit.
"""

from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

import tradewind as tw
from tradewind.margin import (
    IBKR_PRO,
    CashAccountBuyingPower,
    MarginInterest,
    MarginSchedule,
    RateSeries,
    RegTMargin,
)
from tradewind.models import CompatCashBuyingPower

NS_PER_DAY = 86_400_000_000_000


def bars(close, open_=None, start="2022-01-03"):
    close = np.asarray(close, dtype=float)
    open_ = close if open_ is None else np.asarray(open_, dtype=float)
    index = pd.bdate_range(start, periods=len(close))
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.01,
                         "low": np.minimum(open_, close) * 0.99, "close": close, "volume": 1e6}, index=index)


class Script(tw.Strategy):
    """``orders`` = {bar: [(data index, size), ...]} in that order; ``targets`` = {bar: [(data
    index, percent), ...]}; records the value, the cash and every order status."""

    params = (("orders", None), ("targets", None))

    def __init__(self):
        self.values, self.cash, self.events, self.dates = [], [], [], []

    def next(self):
        self.values.append(self.broker.getvalue())
        self.cash.append(self.broker.getcash())
        self.dates.append(self.datas[0].datetime.date(0))
        for i, size in (self.p.orders or {}).get(len(self), ()):
            (self.buy if size > 0 else self.sell)(data=self.datas[i], size=abs(size))
        for i, pct in (self.p.targets or {}).get(len(self), ()):
            self.order_target_percent(self.datas[i], target=pct)

    def notify_order(self, order):
        if order.status in (order.Completed, order.Margin, order.Rejected, order.Partial):
            self.events.append((len(self), order.data._name, order.getstatusname(),
                                bool(order.info.get("margin_call", False))))


def run(frames, margin=None, cash=100_000.0, account="reg_t", **params):
    engine = tw.Engine(stdstats=False)
    for name, f in frames.items():
        engine.adddata(tw.feeds.PandasData(dataname=f), name=name)
    engine.addstrategy(Script, **params)
    engine.broker.setcash(cash)
    ledger = None
    if margin is not None:
        ledger = engine.broker.set_margin(account, **margin)
    strategy = engine.run()[0]
    return strategy, ledger, engine.broker


def statuses(strategy, status):
    return [e for e in strategy.events if e[2] == status]


# -- the schedule ---------------------------------------------------------------------------------


def test_ibkr_pro_schedule_blends_the_tiers():
    usd = IBKR_PRO["USD"]
    # 2026-12-10, IB's page: benchmark 3.89 % -> 5.39 % / 4.89 % / 4.64 % / 4.39 %
    assert usd.annual_rate(50_000, 0.0389) == pytest.approx(0.0539)
    loan = 1_500_000.0
    blended = (100_000 * 0.0539 + 900_000 * 0.0489 + 500_000 * 0.0464) / loan
    assert usd.annual_rate(loan, 0.0389) == pytest.approx(blended)
    assert usd.annual_rate(400_000_000, 0.0389) < 0.0464
    eur = IBKR_PRO["EUR"]
    assert eur.annual_rate(50_000, 0.02622) == pytest.approx(0.04122)
    # a negative benchmark counts as 0; the floor is 0.75 %
    assert eur.annual_rate(50_000, -0.005) == pytest.approx(0.015)
    flat = MarginSchedule("CHF", ((math.inf, 0.005),))
    assert flat.annual_rate(1e9, -0.0075) == pytest.approx(0.0075)
    assert usd.annual_rate(0.0, 0.05) == 0.0 and usd.day_count == 360


def test_rate_series_reads_the_last_known_day():
    series = RateSeries(pd.Series([5.0, 4.0], index=pd.to_datetime(["2022-01-03", "2022-01-10"])), percent=True)
    at = lambda d: (dt.date.fromisoformat(d) - dt.date(1970, 1, 1)).days * NS_PER_DAY
    assert series(at("2021-06-01")) == 0.05          # before the series: its first value
    assert series(at("2022-01-07")) == 0.05
    assert series(at("2022-01-10")) == 0.04
    assert series(at("2030-01-01")) == 0.04
    with pytest.raises(ValueError):
        RateSeries({})


# -- financing a rebalance --------------------------------------------------------------------------


def test_buy_before_sale_at_the_same_open_is_financed_and_pays_interest():
    n = 20
    a = bars(np.full(n, 100.0))
    b = bars(np.full(n, 50.0))
    # rebalance on bar 5 (filled at bar 6's open): B opens 1 % above the close it was sized on,
    # A 2 % below -- the buy, queued ahead of the sale, needs the cash the sale brings
    b.loc[b.index[5]:, ["open", "close"]] = [50.5, 50.5]
    a.loc[a.index[5]:, ["open", "close"]] = [98.0, 98.0]
    plan = {1: [(0, 990)], 5: [(1, 1980), (0, -990)], 12: [(1, -80)]}
    cash, _, _ = run({"A": a, "B": b}, orders=plan)
    assert statuses(cash, "Margin"), "the oracle refuses the buy queued ahead of its sale"
    rate = 0.04
    margin, ledger, broker = run({"A": a, "B": b}, orders=plan, margin={"benchmarks": {"USD": rate}})
    assert not statuses(margin, "Margin")
    assert ledger.refusals == 0 and ledger.financed >= 1
    # the debit after the rebalance is carried until bar 12's sale lands (bar 13's open)
    debits = [-c for c in margin.cash if c < 0]
    assert debits and 0 < ledger.days_in_margin <= 14
    expected = 0.0
    for k in range(1, len(margin.cash)):
        if margin.cash[k - 1] < 0:
            days = (margin.dates[k] - margin.dates[k - 1]).days
            expected += -margin.cash[k - 1] * (rate + 0.015) * days / 360
    assert ledger.interest == pytest.approx(expected, rel=1e-12)
    assert ledger.max_debit == pytest.approx(max(debits))
    report = broker.margin_report()
    assert report["refusals"] == {"reg_t_limit": 0} and report["interest"] == ledger.interest
    assert report["days_in_margin"] == ledger.days_in_margin


def test_debit_without_benchmark_costs_nothing():
    a = bars(np.full(10, 100.0))
    margin, ledger, _ = run({"A": a}, orders={1: [(0, 1500)]}, margin={})
    assert not statuses(margin, "Margin") and margin.cash[-1] == pytest.approx(-50_000.0)
    assert ledger.interest == 0.0 and margin.values[-1] == pytest.approx(100_000.0)


# -- the Reg T limit --------------------------------------------------------------------------------


@pytest.mark.parametrize("leverage, refused", [(1.8, False), (2.5, True)])
def test_leverage_passes_within_reg_t_and_is_refused_beyond(leverage, refused):
    a = bars(np.full(10, 100.0))
    size = int(100_000 * leverage / 100)
    strategy, ledger, broker = run({"A": a}, orders={1: [(0, size)]}, margin={"benchmarks": {"USD": 0.03}})
    if refused:
        assert statuses(strategy, "Margin") and ledger.refusals == 1 and ledger.refusals_at_check == 1
        assert broker.getposition(broker.securities[0].feed).size == 0
        assert broker.margin_report()["refusals"] == {"reg_t_limit": 1}
    else:
        assert not statuses(strategy, "Margin") and ledger.refusals == 0
        assert broker.getposition(broker.securities[0].feed).size == size
        assert ledger.interest > 0
        assert strategy.cash[-1] == pytest.approx(100_000 - size * 100.0 - ledger.interest, abs=1e-6)


def test_the_limit_is_the_book_not_the_order():
    a, b = bars(np.full(10, 100.0)), bars(np.full(10, 100.0))
    # 1.5x in A is financed (equity 1, initial margin 0.75); 1.0x more in B would make it 1.25
    strategy, ledger, _ = run({"A": a, "B": b}, orders={1: [(0, 1500), (1, 1000)]}, margin={})
    assert [e[1] for e in statuses(strategy, "Margin")] == ["B"]
    assert ledger.refusals == 1 and ledger.financed == 1 and ledger.by_symbol == {"B": 1}


def test_short_rule_counts_in_the_limit():
    a, b = bars(np.full(10, 100.0)), bars(np.full(10, 100.0))
    # short 1.0x of A: cash 2, equity 1, initial margin 0.5; a long of 1.2x in B (cash 0.8) is
    # paid from the short's proceeds (no financing); 0.4x more would take the margin to 1.3 > 1
    strategy, ledger, _ = run({"A": a, "B": b}, orders={1: [(0, -1000), (1, 1200)], 3: [(1, 400)]}, margin={})
    margins = statuses(strategy, "Margin")
    assert ledger.refusals == 0 and not margins          # within the cash: the oracle's call
    strategy, ledger, _ = run({"A": a, "B": b}, orders={1: [(0, -1000), (1, 2000)], 3: [(1, 400)]}, margin={})
    # 2.0x long + 1.0x short: cash 0 -> fine; then 0.4x more is cash-refused and beyond Reg T
    assert [e[1] for e in statuses(strategy, "Margin")] == ["B"] and ledger.refusals == 1


# -- maintenance ------------------------------------------------------------------------------------


def test_margin_call_cuts_a_short_under_maintenance():
    close = np.concatenate([np.full(4, 100.0), np.full(8, 180.0)])
    a = bars(close)
    strategy, ledger, broker = run({"A": a}, orders={1: [(0, -1000)]}, margin={})
    # short 1 000 at 100 with 100 000: at 180, equity 20 000 < 30 % x 180 000
    assert ledger.margin_calls == 1
    calls = [e for e in strategy.events if e[3]]
    assert calls and calls[0][2] == "Completed"
    pos = broker.getposition(broker.securities[0].feed).size
    assert -1000 < pos < 0


def test_long_book_in_cash_never_calls():
    close = np.concatenate([np.full(4, 100.0), np.full(8, 10.0)])
    strategy, ledger, _ = run({"A": bars(close)}, orders={1: [(0, 990)]}, margin={})
    assert ledger.margin_calls == 0 and not [e for e in strategy.events if e[3]]


# -- parity -----------------------------------------------------------------------------------------


def _random_panel(n_assets, n_bars, seed):
    rng = np.random.default_rng(seed)
    frames = {}
    for k in range(n_assets):
        close = 50 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n_bars)))
        open_ = close * np.exp(rng.normal(0, 0.004, n_bars))
        frames[f"S{k:02d}"] = bars(close, open_)
    return frames


class Book(tw.Strategy):
    """Rebalance every ``every`` bars to random weights (long or long-short), at ``gross``,
    the reductions sent first (as a trader places them: the oracle refuses nothing)."""

    params = (("every", 5), ("gross", 0.9), ("short", False), ("seed", 1))

    def __init__(self):
        self.values, self.rng, self.refused = [], np.random.default_rng(self.p.seed), 0

    def notify_order(self, order):
        self.refused += order.status == order.Margin

    def next(self):
        self.values.append(self.broker.getvalue())
        if len(self) % self.p.every:
            return
        w = self.rng.random(len(self.datas))
        if self.p.short:
            w = w - w.mean()
        w = w / np.abs(w).sum() * self.p.gross
        value = self.broker.getvalue()
        now = [self.getposition(d).size * d.close[0] / value for d in self.datas]
        for k in sorted(range(len(w)), key=lambda k: w[k] - now[k]):
            self.order_target_percent(self.datas[k], target=float(w[k]))


def _run_book(frames, account, short, gross):
    engine = tw.Engine(stdstats=False)
    for name, f in frames.items():
        engine.adddata(tw.feeds.PandasData(dataname=f), name=name)
    engine.addstrategy(Book, short=short, gross=gross)
    engine.broker.setcash(1_000_000.0)
    if account == "reg_t":
        engine.broker.set_margin("reg_t", benchmarks={"USD": 0.05})
    elif account is not None:
        engine.broker.set_margin(account)
    return engine.run()[0], engine.broker


@pytest.mark.parametrize("short, gross, n_assets", [(False, 0.9, 40), (False, 0.97, 6), (True, 1.6, 40)])
def test_no_refusal_run_is_the_oracle_run_bit_for_bit(short, gross, n_assets):
    frames = _random_panel(n_assets, 160, seed=11)
    oracle, _ = _run_book(frames, None, short, gross)
    assert oracle.refused == 0
    margin, broker = _run_book(frames, "reg_t", short, gross)
    report = broker.margin_report()
    assert report["refusals"] == {"reg_t_limit": 0} and report["financed_orders"] == 0
    assert report["interest"] == 0.0
    assert np.array_equal(np.array(oracle.values), np.array(margin.values))
    for account in ("cash", "oracle"):
        other, _ = _run_book(frames, account, short, gross)
        assert other.refused == 0
        assert np.array_equal(np.array(oracle.values), np.array(other.values))


def test_oracle_account_restores_the_default():
    a = bars(np.full(10, 100.0))
    engine = tw.Engine(stdstats=False)
    engine.adddata(tw.feeds.PandasData(dataname=a), name="A")
    engine.addstrategy(Script, orders={1: [(0, 1500)]})
    engine.broker.setcash(100_000.0)
    engine.broker.set_margin("reg_t")
    assert engine.broker.set_margin("oracle") is None
    assert type(engine.broker.models.buying_power) is CompatCashBuyingPower
    strategy = engine.run()[0]
    assert statuses(strategy, "Margin") and engine.broker.margin_report() is None


# -- the cash account ---------------------------------------------------------------------------------


def _five():
    return {name: bars(np.full(10, 100.0)) for name in "ABCDE"}


# 10 000 each, but B asks for 100 000 of the 100 000 the account holds once A is paid
FIVE = {1: [(0, 100), (1, 1000), (2, 100), (3, 100), (4, 100)]}


def test_oracle_carries_a_refused_order_into_the_rest_of_the_batch():
    # backtrader's behaviour, which the oracle reproduces: B's cash stays in the running cash
    for account in (None, "oracle"):
        strategy, _, _ = run(_five(), margin={} if account else None, account=account or "reg_t",
                                  orders=FIVE)
        assert [e[1] for e in statuses(strategy, "Margin")] == ["B", "C", "D", "E"]


def test_cash_account_refuses_only_the_order_beyond_the_cash():
    strategy, ledger, broker = run(_five(), margin={}, account="cash", orders=FIVE)
    assert ledger is None and broker.margin_report() is None
    assert [e[1] for e in statuses(strategy, "Margin")] == ["B"]
    assert [e[1] for e in statuses(strategy, "Completed")] == ["A", "C", "D", "E"]
    sizes = [broker.getposition(sec.feed).size for sec in broker.securities]
    assert sizes == [100, 0, 100, 100, 100]          # B refused whole, not cut to the cash
    assert strategy.cash[-1] == pytest.approx(60_000.0)
    assert isinstance(broker.models.buying_power, CashAccountBuyingPower)


def test_cash_account_counts_the_batch_sales_first():
    a, b = bars(np.full(10, 100.0)), bars(np.full(10, 50.0))
    # bar 5: the buy of B (95 000) is sent ahead of the sale of A (99 000) that funds it
    plan = {1: [(0, 990)], 5: [(1, 1900), (0, -990)]}
    oracle, _, _ = run({"A": a, "B": b}, orders=plan)
    assert [e[1] for e in statuses(oracle, "Margin")] == ["B"]
    strategy, _, broker = run({"A": a, "B": b}, margin={}, account="cash", orders=plan)
    assert not statuses(strategy, "Margin")
    assert [broker.getposition(sec.feed).size for sec in broker.securities] == [0, 1900]
    assert strategy.cash[-1] == pytest.approx(5_000.0)
    # beyond what the sales bring, the purchase is refused whole
    plan = {1: [(0, 990)], 5: [(1, 2100), (0, -990)]}
    strategy, _, broker = run({"A": a, "B": b}, margin={}, account="cash", orders=plan)
    assert [e[1] for e in statuses(strategy, "Margin")] == ["B"]
    assert [broker.getposition(sec.feed).size for sec in broker.securities] == [0, 0]


def test_cash_account_on_the_array_paths():
    # 40 orders (the array path of phase 5), the 2nd beyond the cash: only it is refused
    frames = {f"S{k:02d}": bars(np.full(10, 100.0)) for k in range(40)}
    orders = {1: [(0, 10), (1, 5000)] + [(k, 10) for k in range(2, 40)]}
    oracle, _, _ = run(frames, orders=orders)
    assert len(statuses(oracle, "Margin")) == 39
    strategy, _, _ = run(frames, margin={}, account="cash", orders=orders)
    assert [e[1] for e in statuses(strategy, "Margin")] == ["S01"]
    assert len(statuses(strategy, "Completed")) == 39


def test_regt_model_is_a_compat_model():
    # the harness checks a batch with the oracle's arithmetic and reads the same attributes
    bp = RegTMargin()
    assert bp.checksubmit and bp.shortcash and bp.initial == 0.5 and bp.short_maintenance == 0.30
    assert isinstance(MarginInterest({"USD": 0.01}).schedules["USD"], MarginSchedule)
