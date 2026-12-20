"""A Reg T margin account with a broker's margin-loan interest (``broker.set_margin``).

The oracle's buying power (``CompatCashBuyingPower``) refuses any purchase the running cash
does not cover. A rebalance that buys before the sale that funds it, at the same open, is
refused there although a margin account would have funded it with a loan for the time
between the two fills, and a book above 100 % long is refused although Reg T lends up to
half of it. This module models the account a broker such as Interactive Brokers gives a
retail client, on top of the oracle:

* ``RegTMargin`` -- the oracle's checks first; an order they refuse is financed by margin
  when the account stays within Reg T: ``equity - initial margin >= 0`` after it, with
  equity = cash + long value - short value and initial margin = 50 % of the long value +
  50 % of the short value (so a short needs 150 % of its value in the account, the "short
  rule"). Only such an order is refused, with the cause ``reg_t_limit``. An order the oracle
  accepts is accepted as before: a run without a refusal is the same run, fill for fill.
* ``RegTMarginCall`` -- maintenance: when equity falls below 25 % of the long value plus
  30 % of the short value (at the close), every position is cut pro rata to bring the
  requirement back to the equity (orders flagged ``info["margin_call"]``).
* ``MarginInterest`` -- interest on every negative cash balance, each day, at a reference
  rate of the day (a series) plus the spread of a tiered schedule, blended over the tiers,
  on an ACT/360 count, floored; charged in the account currency.
* ``MarginLedger`` -- what the run borrowed: the largest debit, the interest paid, the days
  in debit, the Reg T refusals and the margin calls (``broker.margin_report()``).

The published schedules (``IBKR_PRO``) are the IBKR Pro margin-loan tiers read on IB's public
page on 2026-12-10 (https://www.interactivebrokers.com/en/trading/margin-rates.php). The
benchmark rate is not built in: it is a daily series the caller passes (USD: the effective
federal funds rate; EUR: the euro short-term rate, EUR STR), see ``MarginInterest``.
"""

from __future__ import annotations

import bisect
import datetime as _dt
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import numpy as np

from .models import BuyingPowerCheck, CompatCashBuyingPower, FillProposal
from .order import Order

_MARKET = Order.Market


class _Probe:
    """A market order's stand-in for ``broker._check_price`` (the close it is sized on)."""

    exectype = _MARKET
    pricelimit = None
    price = None


_PROBE = _Probe()

_NS_PER_DAY = 86_400_000_000_000
_EPOCH = _dt.date(1970, 1, 1)

REG_T_LIMIT = "reg_t_limit"


def _day(ns) -> _dt.date:
    return _EPOCH + _dt.timedelta(days=int(ns) // _NS_PER_DAY)


# -- the ledger --------------------------------------------------------------------------------


@dataclass
class MarginLedger:
    """What a run borrowed and what the margin model refused or liquidated."""

    max_debit: float = 0.0             # the largest negative cash balance, as a positive amount
    max_debit_date: str | None = None
    interest: float = 0.0              # interest charged, in the account currency
    days_in_margin: int = 0            # calendar days charged (a weekend in debit counts 3)
    bars_in_margin: int = 0            # slices that started with a debit
    first_debit: str | None = None
    last_debit: str | None = None
    refusals: int = 0                  # orders refused beyond Reg T (cause ``reg_t_limit``)
    refusals_at_check: int = 0
    refusals_at_fill: int = 0
    first_refusal: str | None = None
    last_refusal: str | None = None
    financed: int = 0                  # orders the cash check refused and the margin financed
    margin_calls: int = 0
    first_margin_call: str | None = None
    currency: str = "USD"
    benchmark: str = ""
    by_symbol: dict = field(default_factory=dict)  # symbol -> Reg T refusals

    def refused(self, symbol: str, when, at_fill: bool) -> None:
        self.refusals += 1
        if at_fill:
            self.refusals_at_fill += 1
        else:
            self.refusals_at_check += 1
        day = str(_day(when)) if when else None
        if self.first_refusal is None:
            self.first_refusal = day
        self.last_refusal = day
        self.by_symbol[symbol] = self.by_symbol.get(symbol, 0) + 1

    # the report's keys, in order: (key, attribute); the refusals and the symbols are added
    _REPORT = (("currency", "currency"), ("benchmark", "benchmark"), ("max_debit", "max_debit"),
               ("max_debit_date", "max_debit_date"), ("interest", "interest"),
               ("days_in_margin", "days_in_margin"), ("bars_in_margin", "bars_in_margin"),
               ("first_debit", "first_debit"), ("last_debit", "last_debit"),
               ("financed_orders", "financed"), ("refusals_at_check", "refusals_at_check"),
               ("refusals_at_fill", "refusals_at_fill"), ("first_refusal", "first_refusal"),
               ("last_refusal", "last_refusal"), ("margin_calls", "margin_calls"),
               ("first_margin_call", "first_margin_call"))

    def report(self) -> dict:
        """A plain dict (JSON-ready): the ``margin`` block of a run report."""
        out: dict = {"account": "reg_t"}
        out.update((key, getattr(self, attr)) for key, attr in self._REPORT)
        out["refusals"] = {REG_T_LIMIT: self.refusals}
        ranked = sorted(self.by_symbol.items(), key=lambda kv: (-kv[1], kv[0]))
        out["refused_symbols"] = dict(ranked[:10])
        return out


# -- buying power ------------------------------------------------------------------------------


def _check_closes(market, ids: np.ndarray) -> np.ndarray:
    """The close each security's order is priced at by the batch check: the bar before the
    current one (``close[-1]``) once the feed has two bars, the only bar with one."""
    length = market.length[ids]
    row = market.offsets[ids] + np.where(length >= 2, length - 2, length - 1)
    priced = length >= 1
    return np.where(priced, market.flat["close"][np.where(priced, row, 0)], np.nan)


class RegTMargin(CompatCashBuyingPower):
    """The oracle's cash check, then Reg T for what it refuses (see the module).

    ``initial`` / ``short_initial``: the initial margin of a long / short position, as a share
    of its value (Reg T: 50 % each); ``maintenance`` / ``short_maintenance``: the maintenance
    margin read by ``RegTMarginCall`` (Reg T and FINRA 4210: 25 % long, 30 % short).
    Positions are valued at the close the order is sized on at the batch check and at the
    fill price (the open) at the fill, in the account currency.
    """

    __slots__ = ("_tw_financed", "initial", "ledger", "maintenance", "short_initial", "short_maintenance")

    def __init__(self, initial: float = 0.5, maintenance: float = 0.25, short_initial: float | None = None,
                 short_maintenance: float | None = 0.30, ledger: MarginLedger | None = None,
                 checksubmit: bool = True, shortcash: bool = True):
        super().__init__(checksubmit=checksubmit, shortcash=shortcash)
        if not 0 < initial <= 1 or not 0 <= maintenance <= 1:
            raise ValueError("margins are fractions of the position's value: 0 < initial <= 1, 0 <= maintenance <= 1")
        self.initial = float(initial)
        self.maintenance = float(maintenance)
        self.short_initial = float(initial if short_initial is None else short_initial)
        self.short_maintenance = float(maintenance if short_maintenance is None else short_maintenance)
        self.ledger = ledger if ledger is not None else MarginLedger()
        self._tw_financed: set = set()     # refs of the orders financed at the batch check

    # -- arithmetic -------------------------------------------------------------------------
    def _im(self, quantity: float, unit: float) -> float:
        rate = self.initial if quantity > 0 else self.short_initial
        return rate * abs(quantity) * unit

    def _slack(self, cash: float, values: np.ndarray) -> float:
        """``equity - initial margin`` of a book: ``cash + sum(values) - IM``."""
        if not values.size:
            return cash
        long = float(values[values > 0].sum())
        short = float(-values[values < 0].sum())
        return cash + long - short - self.initial * long - self.short_initial * short

    @staticmethod
    def _unit(security, price: float) -> float:
        unit = price * security.properties.contract_multiplier
        broker = security._broker
        ccy = security.properties.quote_currency
        book = broker.cashbook
        if ccy != book.account_currency:
            unit *= book[ccy].conversion_rate
        return unit

    def _batch_values(self, broker, pseudo: dict) -> tuple[np.ndarray, np.ndarray]:
        """The signed value of every position of the batch's book (real positions moved by
        the orders checked so far), at the close each order is sized on."""
        pf = broker.portfolio
        q = pf.quantity[:pf.n].astype(np.float64, copy=True)
        for sid, size in pseudo.items():
            if sid < len(q):
                q[sid] = size
        ids = np.flatnonzero(q)
        if not ids.size:
            return ids, np.zeros(0)
        market = broker.market
        if market is not None:
            price = _check_closes(market, ids)
        else:
            price = np.array([broker.securities[i].feed.close[-1] if len(broker.securities[i].feed) >= 2
                              else broker.securities[i].feed.close[0] for i in ids.tolist()])
        values = q[ids] * price * pf.multiplier[ids]
        if broker._foreign:
            values = values * broker.fx_rates(ids)
        return ids, np.nan_to_num(values, nan=0.0)

    # -- protocol ---------------------------------------------------------------------------
    def _relief(self, broker, queue, exclude, positions, price_of) -> float:
        """What the orders still in ``queue`` that reduce a position give back to the slack
        once filled: ``initial`` x the value they close (a sale of a long frees its margin;
        buying back a short frees 150 % of it for 100 % of cash). The orders of one batch
        fill at the same open, so Reg T is read on the book after them, not between them."""
        relief = 0.0
        for o in queue:
            if o is exclude or not o.alive() or o.exectype != _MARKET:
                continue
            security = getattr(o.data, "security", None)
            if security is None or security._broker is not broker:
                continue
            sid = security.id
            pos = positions(sid, security)
            size = o.size
            if not pos or (pos > 0) == (size > 0):
                continue
            price = price_of(sid, security)
            if price is None or not math.isfinite(price):
                continue
            reduced = min(abs(size), abs(pos))
            rate = self.initial if pos > 0 else self.short_initial
            relief += rate * reduced * self._unit(security, price)
        return relief

    def check_order(self, security, order, check_price, state):
        sid = security.id
        before = state.pseudo_positions.get(sid)
        check = super().check_order(security, order, check_price, state)
        if check.accepted:
            return check
        # refused for cash: financed by margin if the account stays within Reg T once the
        # batch's sales behind it are in
        broker = security._broker
        cash_after = state.running_cash - check.cash_consumed
        _ids, values = self._batch_values(broker, state.pseudo_positions)
        pseudo = state.pseudo_positions

        def position(sid_, sec):
            size = pseudo.get(sid_)
            return broker.getposition(sec.feed).size if size is None else size

        relief = self._relief(broker, broker.submitted, order, position,
                              lambda sid_, sec: broker._check_price(_PROBE, sec.feed))
        if self._slack(cash_after, values) + relief >= 0:
            self.ledger.financed += 1
            self._tw_financed.add(order.ref)
            return check._replace(accepted=True, reason="")
        # refused: nothing carried, the position as it was
        if before is None:
            before = broker.getposition(security.feed).size
        pseudo[sid] = before
        self.ledger.refused(str(security.symbol), state.time, False)
        return BuyingPowerCheck(False, 0.0, REG_T_LIMIT)

    def check_fill(self, security, order, fill: FillProposal, cash: float, time=0):
        allowed = super().check_fill(security, order, fill, cash, time)
        if allowed is not None and allowed.quantity == fill.quantity:
            return allowed
        broker = security._broker
        size, price = fill.quantity, fill.price
        pos = broker.getposition(security.feed).size
        unit = self._unit(security, price)
        fee = self._fee_at(security, order, size, price, time)
        from .realistic import _book

        book_cash, unsettled, _ids, values = _book(broker)
        slack = self._slack(book_cash + unsettled, values)
        need = self._im(pos + size, unit) - self._im(pos, unit) + fee
        market = broker.market

        def open_now(sid_, sec):
            if market is None or sid_ >= len(market.has_bar) or not market.has_bar[sid_]:
                return None
            return float(market.gather("open", np.array([sid_]))[0])

        relief = self._relief(broker, broker.pending, order,
                              lambda sid_, sec: broker.getposition(sec.feed).size, open_now)
        financed_at_check = order.ref in self._tw_financed
        self._tw_financed.discard(order.ref)
        if slack + relief - need >= 0:
            if not financed_at_check:
                self.ledger.financed += 1
            return fill
        self.ledger.refused(str(security.symbol), time or broker._now, True)
        return allowed

    @staticmethod
    def _fee_at(security, order, size, price, time) -> float:
        from .models import order_fee

        fee = order_fee(security.models.fee, security, order, size, price, time)
        ccy = security.properties.quote_currency
        book = security._broker.cashbook
        if ccy != book.account_currency:
            fee *= book[ccy].conversion_rate
        return fee

    def leverage(self, security) -> float:
        return float(security.comminfo.get_leverage())

    def maintenance_margin(self, security, quantity, price) -> float:
        rate = self.maintenance if quantity > 0 else self.short_maintenance
        return rate * abs(quantity) * price * security.properties.contract_multiplier


# -- the cash account --------------------------------------------------------------------------


class CashAccountBuyingPower(CompatCashBuyingPower):
    """A broker's cash account (``set_margin("cash")``): the oracle's cash check without its
    deficit carry, the batch's sales counted first.

    The oracle (backtrader) subtracts the cash of **every** order of a batch from the running
    cash, refused ones included: one purchase the cash cannot cover leaves the running cash
    negative and every purchase behind it in the batch is refused too, however small. At
    Interactive Brokers only the order beyond the available funds is refused, whole (IB does
    not shrink an order to the cash); each order after it is checked against the cash really
    left. So here:

    * an order the oracle accepts is accepted as before, with the same arithmetic (a run the
      oracle never refuses is the oracle's run, bit for bit);
    * an order it refuses is accepted when the cash of the sales still queued in the batch
      covers it (they fill at the same open: a trader's sales fund his purchases);
    * otherwise it is refused (``Margin``) and consumes **nothing**: the running cash and the
      position stay as they were for the orders behind it;
    * at the fill, a purchase the cash left cannot cover still fills when the sales still
      pending at this open cover it; otherwise it is refused, whole, as by the oracle.
    """

    __slots__ = ()

    def _queued_sales(self, broker, queue, exclude, price_of) -> float:
        """The cash the sales still in ``queue`` (market orders, other than ``exclude``)
        bring once filled at ``price_of``, fees deducted."""
        cash = 0.0
        for o in queue:
            if o is exclude or o.size >= 0 or not o.alive() or o.exectype != _MARKET:
                continue
            security = getattr(o.data, "security", None)
            if security is None or security._broker is not broker:
                continue
            price = price_of(security)
            if price is None or not math.isfinite(price):
                continue
            position = broker.getposition(security.feed)
            fee = _fee_of(security, o, o.size, price, broker._now)
            flow = self.cash_delta(o, price, position.size, fee, position.price)
            if flow > 0:
                cash += flow
        return cash

    def check_order(self, security, order, check_price, state):
        sid = security.id
        before = state.pseudo_positions.get(sid)
        check = super().check_order(security, order, check_price, state)
        if check.accepted:
            return check
        broker = security._broker
        sales = self._queued_sales(broker, broker.submitted, order,
                                   lambda sec: broker._check_price(_PROBE, sec.feed))
        if state.running_cash - check.cash_consumed + sales >= 0:
            return check._replace(accepted=True, reason="")
        # refused: nothing carried, the position as it was
        if before is None:
            before = broker.getposition(security.feed).size
        state.pseudo_positions[sid] = before
        return BuyingPowerCheck(False, 0.0, check.reason)

    def check_fill(self, security, order, fill: FillProposal, cash: float, time=0):
        allowed = super().check_fill(security, order, fill, cash, time)
        if allowed is not None and allowed.quantity == fill.quantity:
            return allowed
        broker = security._broker
        market = broker.market

        def open_now(sec):
            sid_ = sec.id
            if market is None or sid_ >= len(market.has_bar) or not market.has_bar[sid_]:
                return None
            return float(market.gather("open", np.array([sid_]))[0])

        sales = self._queued_sales(broker, broker.pending, order, open_now)
        if not sales:
            return allowed
        position = broker.getposition(security.feed)
        fee = _fee_of(security, order, fill.quantity, fill.price, time)
        if cash + self.cash_delta(order, fill.price, position.size, fee, position.price) + sales >= 0:
            return fill
        return allowed


def _fee_of(security, order, size, price, time) -> float:
    from .models import order_fee

    return order_fee(security.models.fee, security, order, size, price, time)


# -- maintenance -------------------------------------------------------------------------------


class RegTMarginCall:
    """Phase 9: equity below the maintenance margin of the book (each position's
    ``maintenance_margin``, at the close, in the account currency) -> every position cut
    pro rata so the requirement falls back to the equity, by market orders flagged
    ``info["margin_call"]`` filled at the next open. No new call while one is open. A long
    book with a non-negative cash never calls (its equity is at least its long value)."""

    def __init__(self, ledger: MarginLedger | None = None):
        self.ledger = ledger if ledger is not None else MarginLedger()
        self._tw_open: list = []

    def check(self, broker, s) -> None:
        if any(o.alive() for o in self._tw_open):
            return
        self._tw_open = []
        pf = broker.portfolio
        q = pf.quantity[:pf.n]
        if broker.market is None or not q.any():
            return
        if broker.cash >= 0 and not (q < 0).any() and not broker._foreign:
            return
        ids = np.flatnonzero(q)
        price = broker.market.gather("close", ids)
        rates = broker.fx_rates(ids) if broker._foreign else np.ones(len(ids))
        required = 0.0
        securities = broker.securities
        for k, sid in enumerate(ids.tolist()):
            security = securities[sid]
            p = float(price[k])
            if not math.isfinite(p):
                continue
            required += security.models.buying_power.maintenance_margin(security, float(q[sid]), p) * float(rates[k])
        equity = broker._value
        if required <= 0 or equity >= required:
            return
        keep = max(0.0, equity / required)
        led = self.ledger
        led.margin_calls += 1
        if led.first_margin_call is None:
            led.first_margin_call = str(_day(s.time)) if s is not None else None
        for sid in ids.tolist():
            security = securities[sid]
            qty = float(q[sid])
            cut = math.ceil(abs(qty) * (1.0 - keep)) if qty.is_integer() else abs(qty) * (1.0 - keep)
            cut = min(cut, abs(qty))
            if not cut:
                continue
            side = broker.sell if qty > 0 else broker.buy
            self._tw_open.append(side(None, security.feed, cut, margin_call=True))


# -- interest ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MarginSchedule:
    """A broker's margin-loan schedule in one currency: ``tiers`` = ``((upper bound, spread),
    ...)`` in that currency, the last bound ``inf``; the rate of a tier is ``max(benchmark, 0)
    + spread``; a loan is charged tier by tier (blended); ``floor``: the lowest rate charged;
    ``day_count``: 360 (USD, EUR) or 365 (GBP...)."""

    currency: str
    tiers: tuple
    floor: float = 0.0075
    day_count: int = 360
    source: str = ""

    def annual_rate(self, loan: float, benchmark: float) -> float:
        """The blended annual rate on a loan of ``loan`` (a positive amount)."""
        if loan <= 0:
            return 0.0
        base = max(float(benchmark), 0.0)
        lower = 0.0
        charged = 0.0
        for upper, spread in self.tiers:
            part = min(loan, upper) - lower
            if part <= 0:
                break
            charged += part * (base + spread)
            lower = upper
        return max(charged / loan, self.floor)


_IB_PAGE = "https://www.interactivebrokers.com/en/trading/margin-rates.php (read 2026-12-10)"

#: IBKR Pro margin-loan schedules (benchmark + spread by tier), read on IB's public page on
#: 2026-12-10. The benchmark is IB's reference rate: USD the effective federal funds rate,
#: EUR the euro short-term rate (EUR STR).
IBKR_PRO: dict[str, MarginSchedule] = {
    "USD": MarginSchedule("USD", ((100_000.0, 0.015), (1_000_000.0, 0.01), (50_000_000.0, 0.0075),
                                  (math.inf, 0.005)), source=_IB_PAGE),
    "EUR": MarginSchedule("EUR", ((90_000.0, 0.015), (900_000.0, 0.01), (44_000_000.0, 0.0075),
                                  (math.inf, 0.005)), source=_IB_PAGE),
}


class RateSeries:
    """A daily reference rate, as an annual fraction (0.0433 for 4.33 %): the value of the
    last date on or before the day asked for; the first value before the series starts.
    ``points``: a pandas Series indexed by date, a mapping ``{date: rate}``, or pairs."""

    def __init__(self, points, percent: bool = False, name: str = ""):
        if hasattr(points, "items"):
            pairs = list(points.items())
        else:
            pairs = list(points)
        rows = []
        for when, value in pairs:
            value = float(value)
            if not math.isfinite(value):
                continue
            day = when.date() if hasattr(when, "date") and callable(when.date) else when
            if isinstance(day, str):
                day = _dt.date.fromisoformat(day[:10])
            rows.append(((day - _EPOCH).days, value / 100.0 if percent else value))
        if not rows:
            raise ValueError("a rate series needs at least one finite value")
        rows.sort()
        self._days = [d for d, _ in rows]
        self._rates = [r for _, r in rows]
        self.name = name

    def __call__(self, ns) -> float:
        day = int(ns) // _NS_PER_DAY
        k = bisect.bisect_right(self._days, day) - 1
        return self._rates[max(k, 0)]

    @property
    def first(self) -> _dt.date:
        return _EPOCH + _dt.timedelta(days=self._days[0])

    @property
    def last(self) -> _dt.date:
        return _EPOCH + _dt.timedelta(days=self._days[-1])


def _as_rate(benchmark) -> Callable[[int], float]:
    if benchmark is None:
        raise ValueError("a margin schedule needs its benchmark rate: a RateSeries, a callable or a number")
    if callable(benchmark):
        return benchmark
    value = float(benchmark)
    return lambda ns: value


class MarginInterest:
    """Interest on the negative cash balances, charged at each slice for the calendar days
    since the previous one (a weekend in debit pays three days), at ``schedule.annual_rate``
    of the debit on the reference rate of the previous slice's day, ACT/``day_count``.

    ``schedules``: ``{currency: MarginSchedule}`` (default ``IBKR_PRO``); ``benchmarks``:
    ``{currency: RateSeries | callable(ns) -> rate | float}``. A balance in a currency
    without a schedule is charged on the account currency's, converted. ``cash_adjustment``:
    a callable giving an amount to add to the account currency's balance before reading the
    debit (a harness that books non-cash marks through the cash). Credit balances earn
    nothing (as the oracle).
    """

    def __init__(self, benchmarks: Mapping, schedules: Mapping[str, MarginSchedule] | None = None,
                 ledger: MarginLedger | None = None, cash_adjustment: Callable[[], float] | None = None):
        self.schedules = dict(IBKR_PRO if schedules is None else schedules)
        self.benchmarks = {ccy: _as_rate(b) for ccy, b in benchmarks.items()}
        self.ledger = ledger if ledger is not None else MarginLedger()
        self.cash_adjustment = cash_adjustment
        self._tw_prev = None

    def _rate(self, currency: str, loan: float, time) -> float:
        schedule = self.schedules.get(currency)
        bench = self.benchmarks.get(currency)
        if schedule is None or bench is None:
            raise KeyError(currency)
        return schedule.annual_rate(loan, bench(time)) / schedule.day_count

    def accrue(self, cashbook, portfolio, time) -> float:
        prev, self._tw_prev = self._tw_prev, int(time)
        if prev is None or time <= prev:
            return 0.0
        days = (int(time) - prev) // _NS_PER_DAY
        if days <= 0:
            return 0.0
        account = cashbook.account_currency
        led = self.ledger
        charged = 0.0
        debit = 0.0
        for cash in cashbook:
            amount = cash.amount
            if cash is cashbook.account and self.cash_adjustment is not None:
                amount += float(self.cash_adjustment() or 0.0)
            if not amount < 0:
                continue
            loan = -amount
            ccy = cash.currency if cash is not cashbook.account else account
            rate_to_account = 1.0 if cash is cashbook.account else cash.conversion_rate
            try:
                daily = self._rate(ccy, loan, prev)
                charged += loan * daily * days * rate_to_account
            except KeyError:
                loan_acc = loan * rate_to_account
                charged += loan_acc * self._rate(account, loan_acc, prev) * days
            debit += loan * rate_to_account
        if debit > 0:
            day = str(_day(prev))
            led.days_in_margin += days
            led.bars_in_margin += 1
            if led.first_debit is None:
                led.first_debit = day
            led.last_debit = day
            if debit > led.max_debit:
                led.max_debit = debit
                led.max_debit_date = day
        led.interest += charged
        return charged


class CashInterest:
    """Interest earned on positive cash balances, at a rate that may change over time.

    At each slice, for every balance with a rate: ``balance * rate * days / day_count``, the
    rate being the one of the previous slice's day and ``days`` the calendar days between the
    two dates. A negative balance earns and pays nothing here (``set_margin`` and
    ``FlatMarginInterest`` charge debits). ``rates``: ``{currency or None: rate}``, ``None``
    standing for the account currency; a rate is a number, a callable of the time in ns (a
    ``RateSeries``), or anything ``RateSeries`` reads (a pandas Series indexed by date).
    ``earned``: the interest credited so far, by currency.
    """

    def __init__(self, day_count: int = 365):
        self.day_count = day_count
        self.rates: dict = {}
        self.earned: dict[str, float] = {}
        self._tw_prev = None

    def set_rate(self, rate, currency: str | None = None) -> None:
        if rate is None:
            self.rates.pop(currency, None)
            return
        self.rates[currency] = as_rate_input(rate)

    def accrue(self, cashbook, time) -> None:
        prev, self._tw_prev = self._tw_prev, int(time)
        if prev is None:
            return
        days = int(time) // _NS_PER_DAY - prev // _NS_PER_DAY
        if days <= 0:
            return
        for currency, rate in self.rates.items():
            currency = currency or cashbook.account_currency
            if currency not in [c.currency for c in cashbook]:
                continue
            balance = cashbook[currency].amount
            if not balance > 0:
                continue
            interest = balance * rate(prev) * days / self.day_count
            cashbook.add(currency, interest)
            self.earned[currency] = self.earned.get(currency, 0.0) + interest


def as_rate_input(rate) -> Callable[[int], float]:
    """A number, a ``callable(ns)``, or the points of a ``RateSeries``, as a callable."""
    if callable(rate):
        return rate
    if isinstance(rate, (int, float)):
        value = float(rate)
        return lambda ns: value
    return RateSeries(rate)


__all__ = [
    "IBKR_PRO", "REG_T_LIMIT", "CashAccountBuyingPower", "CashInterest", "MarginInterest", "MarginLedger", "MarginSchedule",
    "RateSeries", "RegTMargin", "RegTMarginCall",
]
