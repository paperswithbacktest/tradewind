"""The simulated broker: cash, positions, order execution, commissions, notifications.

``BackBroker`` (also ``SimulatedBroker``) implements the ``Broker`` protocol of spec/05 § 6.5
as phases 3 to 8 of a slice -- corporate actions, accruals, acceptance, fills, transfers,
mark -- and delegates every reality decision to the ``ModelSet`` of the security concerned
(spec/05 § 5): the fee model prices, the fill model (with its slippage model) proposes, the
buying-power model accepts and re-checks, the settlement model moves the cash. With
``ModelSet.oracle()``, the default, the behaviour is the compat one of
``spec/02-semantics.md``:

an order accepted during bar *t* executes against bar *t+1* of its feed; a market order at
that bar's open, ``Order.Close`` at its close, limit and stop orders against its range with
the open as the cap when the price gapped through. With ``set_coc(True)`` a market order
fills at the close of the bar it was placed on. An order whose cost the cash cannot cover
is ``Margin`` and never fills.

Notifications are events on the broker's ``EventBus``, delivered at phase 12.
"""

from __future__ import annotations

import collections
import dataclasses
import math
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import numpy as np

from .cashbook import CashBook
from .clock import ALWAYS_OPEN, TimeSlice
from .comminfo import CommInfoBase, CommissionInfo
from .dateutils import num2date
from .events import CorporateActionEvent, EventBus, OrderEvent, TradeEvent
from .margin import (
    CashAccountBuyingPower,
    CashInterest,
    MarginInterest,
    MarginLedger,
    RegTMargin,
    RegTMarginCall,
)
from .market import MarketState, PortfolioState
from .models import (
    BatchState,
    CommInfoFeeModel,
    CompatCashBuyingPower,
    CompatSlippage,
    FillParameters,
    FillProposal,
    ImmediateSettlement,
    ModelSet,
    NextBarFillModel,
    NoInterest,
    confirm_fee,
    order_fee,
    slipped,
)
from .order import BuyOrder, Order, SellOrder
from .params import ParamsBase
from .position import Position
from .securities import ACCOUNT_CURRENCY, Bar, CashAmount, Security, SecurityHolding, Timestamp
from .trade import Trade

_MARKET = Order.Market
_CLOSE = Order.Close
# the buying-power models the array paths of phases 5 and 6 compute (a Reg T or a cash account
# computes the oracle's cash check; what it refuses there goes order by order)
_VECTOR_BUYING_POWER = (CompatCashBuyingPower, RegTMargin, CashAccountBuyingPower)

# what ``_scheme_kind`` answers for each commission class: 0 the per-order path only, 1 the
# base formulas (vectorised), 2 a scheme of its own ``_getcommission`` (called per order)
_SCHEME_KIND: dict = {}


def _scheme_kind(cls) -> int:
    kind = _SCHEME_KIND.get(cls)
    if kind is None:
        base = CommInfoBase
        if (cls.getcommission is not base.getcommission or cls.confirmexec is not base.confirmexec
                or cls.profitandloss is not base.profitandloss or cls.get_leverage is not base.get_leverage
                or cls.stocklike is not base.stocklike):
            kind = 0
        else:
            kind = 1 if cls._getcommission is base._getcommission else 2
        _SCHEME_KIND[cls] = kind
    return kind


def _vector_fees(kind, comm, perc, schemes, sizes, qty, price, plist, pseudoexec=True):
    """The fee of trading ``qty`` (float array; ``sizes`` the same as Python numbers) at
    ``price`` (``plist`` the same as Python floats) for each order: the base formula on the
    whole array (``abs(q) * commission * price``, or ``abs(q) * commission`` per unit), a
    scheme's own ``_getcommission`` called once per order otherwise."""
    a = np.abs(qty) * comm
    fees = np.where(perc, a * price, a)
    if (kind == 2).any():
        for k in np.flatnonzero(kind == 2).tolist():
            fees[k] = schemes[k]._getcommission(sizes[k], plist[k], pseudoexec=pseudoexec)
    return fees


@runtime_checkable
class Broker(Protocol):
    """What the engine needs from a broker, simulated or live (spec/05 § 6.5)."""

    def submit(self, order: Order) -> Order: ...
    def cancel(self, order: Order) -> bool: ...
    def on_slice(self, s: TimeSlice) -> None: ...          # phases 3 to 8
    @property
    def cash(self) -> float: ...                            # the account currency's balance
    def value(self) -> float: ...
    def holding(self, security: int) -> SecurityHolding: ...
    def open_orders(self) -> Sequence[Order]: ...


class BrokerBase(ParamsBase):
    params = (("commission", None),)

    def __init__(self):
        self.comminfo = {None: self.p.commission or CommInfoBase()}
        self._comminfo_version = 0

    def getcommissioninfo(self, data):
        name = getattr(data, "_name", None)
        if name in self.comminfo:
            return self.comminfo[name]
        return self.comminfo[None]

    def setcommission(self, commission=0.0, margin=None, mult=1.0, commtype=None, percabs=True,
                      stocklike=False, interest=0.0, interest_long=False, leverage=1.0,
                      automargin=False, name=None):
        comm = CommissionInfo(commission=commission, margin=margin, mult=mult, commtype=commtype,
                              stocklike=stocklike, percabs=percabs, interest=interest,
                              interest_long=interest_long, leverage=leverage, automargin=automargin)
        self.comminfo[name] = comm
        self._comminfo_version += 1

    def addcommissioninfo(self, comminfo, name=None):
        self.comminfo[name] = comminfo
        self._comminfo_version += 1


class _PositionBook(dict):
    """``broker.positions``: a ``Position`` per feed, created on first access, in the order
    the feeds were first touched -- the order the mark sums them in (the oracle's)."""

    def __init__(self, broker):
        super().__init__()
        self._broker = broker
        self.order: list[int] = []       # security ids, in insertion order

    def __missing__(self, data):
        pos = Position()
        security = self._broker._security(data)
        pos._attach(self._broker.portfolio, security.id)
        self[data] = pos
        self.order.append(security.id)
        return pos


def _special_kind(data) -> bool:
    """A futures contract or a continuous futures series (spec/09), or an option contract
    added with a margin model (spec/14): its own buying power."""
    return (getattr(data, "_tw_future", None) is not None or getattr(data, "_tw_continuous", False)
            or getattr(data, "_tw_option_margin", None) is not None)


def _kind_models(data, models: ModelSet) -> ModelSet:
    """``models`` with the buying power a futures contract (``FuturesMargin``), a continuous
    series (``NotTradable``) or an option with a margin model (its ``OptionMargin``) needs;
    any other feed gets ``models`` itself."""
    if not _special_kind(data):
        return models
    margin = getattr(data, "_tw_option_margin", None)
    if margin is not None:
        return models if models.buying_power is margin else models.replace(buying_power=margin)
    from .futures import FuturesMargin, NotTradable

    cls = FuturesMargin if getattr(data, "_tw_future", None) is not None else NotTradable
    if isinstance(models.buying_power, cls):
        return models
    return models.replace(buying_power=cls())


def _plain_comminfo(ci) -> bool:
    """A stock-like scheme valued by the base formulas: the mark can vectorise it."""
    cls = type(ci)
    return bool(ci.stocklike and cls.getvalue is CommInfoBase.getvalue
                and cls.profitandloss is CommInfoBase.profitandloss)


def _mark_terms(comminfo, pos, price):
    """A position's terms in the portfolio value, added in this order to a running sum
    that starts at zero; the value is ``cash + sum`` (not ``cash + v1 + v2 ...``).

    Observed on the oracle (probes ``value_terms``, 893 of 904 marks bit for bit, against
    164 for the cash-first sequential sum): a long counts its market value ``size *
    close``; a short its entry value then its open P&L; a long under a leveraged
    stock-like scheme its margin ``size * entry / leverage`` then its open P&L (114 of 120).
    Shorts count ``size * close`` too (101 of 106 marks on a corpus long/short book,
    against 89 for entry value then P&L). The positions are taken in the order they were
    first touched (fewer last-bit differences on the corpus than the feeds' order).
    A scheme with its own ``getvalue`` gives one term. At a close of zero or below, the
    leveraged long counts ``size * close`` like any other (probe ``levered_negative_close``;
    corpus ``the_best_defensive_strategies…`` on 2020-04-20, crude oil at -37.63)."""
    if not _plain_comminfo(comminfo):
        return (comminfo.getvalue(pos, price), 0.0)
    size, entry = pos.size, pos.price
    lev = comminfo.get_leverage()
    if size < 0 or lev == 1.0 or not price > 0.0:
        return (size * price, 0.0)
    return (size * entry / lev, comminfo.profitandloss(size, entry, price))


class BackBroker(BrokerBase):
    params = (
        ("cash", 10000.0),
        ("checksubmit", True),
        ("coc", False),
        ("coo", False),
        ("slip_perc", 0.0),
        ("slip_fixed", 0.0),
        ("slip_open", False),
        ("slip_match", True),
        ("slip_limit", True),
        ("slip_out", False),
        ("shortcash", True),
        ("fundstartval", 100.0),
        ("fundmode", False),
    )

    def __init__(self):
        super().__init__()
        p = self.p
        self.cashbook = CashBook(ACCOUNT_CURRENCY, float(p.cash))
        self.startingcash = float(p.cash)
        self.models = ModelSet.oracle(coc=p.coc, checksubmit=p.checksubmit, shortcash=p.shortcash,
                                      slip_perc=p.slip_perc, slip_fixed=p.slip_fixed, slip_open=p.slip_open,
                                      slip_limit=p.slip_limit, slip_match=p.slip_match, slip_out=p.slip_out)
        self.hours = ALWAYS_OPEN
        self.securities: list[Security] = []
        self._model_overrides: dict = {}
        self.portfolio = PortfolioState(0)
        self.market: MarketState | None = None
        self.bus = EventBus()
        self.positions = _PositionBook(self)
        self.orders: list[Order] = []          # every order ever submitted
        self.submitted: collections.deque = collections.deque()  # submitted, accepted on the next bar
        self.pending: collections.deque = collections.deque()  # accepted, not yet executed
        self.trades: dict = {}
        self.margin_call_model = None
        self._cash_addition = []
        self._coo = p.coo
        self._tw_env = None
        self._now: Timestamp = np.int64(0)
        self._dtnum = 0.0
        self._accruals = False
        self._tw_cash_interest = None          # ``set_cash_interest``
        self._tw_carries: dict = {}            # ``set_financing`` / ``set_funding``, by SecurityId
        self._tw_lots: dict = {}               # ``set_leverage(lot=)``, by SecurityId
        self._tw_forex_models: dict = {}
        self._tw_exercises: list = []          # decided at a close, applied at the next slice
        self._tw_assignable: list = []         # option feeds with an ``EarlyAssignment``
        self.exercises: list = []              # the early exercises and assignments applied
        self._prev_accrual = None
        self._mark_cache = None
        self._value = self.cash
        self._tw_receivables: list = []    # (pay time, CashAmount, security): dividends due
        # set by the engine for the length of a run when nobody listens (``Engine.run``):
        # the order / trade events are then not built at all
        self._tw_quiet_orders = False
        self._tw_fill_remaining = None     # the fill pass's queue of orders left open (OCO)
        self._tw_quiet_trades = False
        # multi-currency and delayed settlement (``set_conversion``, ``set_properties``,
        # ``set_profile``): off by default, and then the mark is the oracle's
        self._fx_sources: dict = {}          # currency -> (feed, invert)
        self._foreign = False                # a security is quoted outside the account currency
        self._multi_cash = False             # the mark adds foreign balances and unsettled cash
        # futures (spec/09): the ledger of settlement references, variation margin and margin
        # calls, created with the first ``FutureData``; None keeps every path as before
        self._tw_futures = None
        # short options (spec/14): the daily margin check, created with the first option feed
        # carrying a margin model; None keeps every path as before
        self._tw_options = None

    # -- cash (the account currency's balance of the cash book) -------------------------
    @property
    def cash(self) -> float:
        return self.cashbook.account.amount

    @cash.setter
    def cash(self, value: float) -> None:
        self.cashbook.account.amount = value

    def value(self) -> float:
        return self.get_value()

    def holding(self, security: int) -> SecurityHolding:
        return self.securities[security].holding

    def open_orders(self) -> list[Order]:
        return list(self.submitted) + list(self.pending)

    @property
    def futures(self):
        """The ``FuturesBook`` of the account (spec/09): settlement references, variation
        margin, margin calls, expiries and rolls; created on first use."""
        if self._tw_futures is None:
            from .futures import FuturesBook

            self._tw_futures = FuturesBook()
        return self._tw_futures

    @property
    def option_margin(self):
        """The ``OptionMarginBook`` of the account (spec/14): the daily check of the short
        options' margin and its calls; created on first use."""
        if self._tw_options is None:
            from .option_margin import OptionMarginBook

            self._tw_options = OptionMarginBook()
        return self._tw_options

    # -- securities ---------------------------------------------------------------------
    def register(self, data) -> Security:
        """The security of ``data``, created (next ``SecurityId``) on first sight."""
        security = getattr(data, "security", None)
        if security is not None and security._broker is self:
            return security
        sid = len(self.securities)
        models = self._model_overrides.get(id(data))
        if models is None:
            models = _kind_models(data, self.models)
        if getattr(data, "_tw_future", None) is not None:
            _ = self.futures                          # the ledger exists from now on
        margin = getattr(data, "_tw_option_margin", None)
        if margin is not None and self._tw_options is None:
            self.option_margin.on_margin_call = getattr(margin, "on_margin_call", "liquidate")
        name = getattr(data, "_name", "") or f"data{sid}"
        # a feed may carry its contract terms (an option's multiplier of 100, spec/06 § 5)
        props = getattr(data, "symbol_properties", None)
        security = Security(sid, name, data, models, self.hours, properties=props, broker=self)
        self.securities.append(security)
        self.portfolio.grow(len(self.securities))
        self.portfolio.multiplier[sid] = security.properties.contract_multiplier
        security._portfolio = self.portfolio
        security._market = self.market
        data.security = security
        if getattr(data, "_tw_assignment", None) is not None:
            self._tw_assignable.append(data)
        self._mark_cache = None
        if security.properties.quote_currency != self.cashbook.account_currency:
            self.cashbook.ensure(security.properties.quote_currency)
            self._refresh_cash_flags()
        return security

    _security = register

    def set_models(self, data, models: ModelSet | None = None, **changes) -> ModelSet:
        """Give ``data``'s security its own models: a whole ``ModelSet`` or some models
        swapped in the broker's default set (spec/05 § 5: any single model can be
        overridden per security)."""
        base = models if models is not None else self.models
        chosen = base.replace(**changes) if changes else base
        if models is None and "buying_power" not in changes:
            # a futures contract, a continuous series or an option with a margin model keeps
            # its own buying power when only another model is swapped (spec/14 § 4)
            chosen = _kind_models(data, chosen)
        self._model_overrides[id(data)] = chosen
        security = getattr(data, "security", None)
        if security is not None and security._broker is self:
            security.models = chosen
        self._accruals = self._needs_accruals()
        self._refresh_cash_flags()
        return chosen

    def set_profile(self, profile="realistic", margin_call: bool | None = None, **options) -> ModelSet:
        """Install a model profile as the default of every security without its own models:
        ``"realistic"`` (``ModelSet.realistic(**options)``), ``"oracle"``, or a ``ModelSet``.
        ``margin_call`` (default: when the buying-power model has a maintenance margin, as
        ``MarginAccount`` does) adds the phase 9 liquidation model. Call it before ``run``;
        the compat setters (``set_coc``, ``set_checksubmit``...) still reach the new set."""
        if isinstance(profile, ModelSet):
            models = profile
        elif profile == "realistic":
            models = ModelSet.realistic(**options)
        elif profile == "oracle":
            models = ModelSet.oracle(**options)
        else:
            raise ValueError("profile is 'realistic', 'oracle' or a ModelSet")
        old = self.models
        self.models = models
        for security in self.securities:
            feed = security.feed
            if id(feed) in self._model_overrides:
                continue
            if security.models is old:
                security.models = _kind_models(feed, models)
            elif _special_kind(feed):
                # a futures contract or a continuous series keeps its own buying power
                security.models = _kind_models(feed, models)
        from .realistic import MarginAccount, MarginCallModel

        if margin_call is None:
            margin_call = isinstance(models.buying_power, MarginAccount)
        if margin_call:
            self.margin_call_model = MarginCallModel()
        else:
            self.margin_call_model = None
        self._accruals = self._needs_accruals()
        self._refresh_cash_flags()
        return models

    def set_margin(self, account: str = "reg_t", *, benchmarks=None, schedules=None, initial: float = 0.5,
                   maintenance: float = 0.25, short_initial: float | None = None,
                   short_maintenance: float | None = 0.30, margin_call: bool = True,
                   cash_adjustment=None, benchmark_name: str = "") -> MarginLedger | None:
        """The account of the run: ``"reg_t"`` (a margin account), ``"cash"`` (a broker's cash
        account) or ``"oracle"`` (the default: backtrader's account).

        ``"reg_t"`` swaps the buying power of every security without its own models for
        ``RegTMargin`` (the oracle's cash check, then Reg T: an order the cash refuses is
        financed while ``equity - initial margin`` stays non-negative, refused with the
        cause ``reg_t_limit`` beyond), adds ``RegTMarginCall`` (maintenance 25 % long, 30 %
        short; ``margin_call=False`` leaves it out) and, with ``benchmarks``
        (``{currency: RateSeries | callable | float}``), ``MarginInterest`` on the debit
        balances at ``schedules`` (default ``IBKR_PRO``). Without ``benchmarks`` a debit
        costs nothing (the oracle). Returns the run's ``MarginLedger``, also
        ``margin_report()``. Every other model of the default set is kept, so a run the
        cash never refuses and never leaves in debit is the oracle's run, bit for bit.
        ``"cash"`` swaps it for ``CashAccountBuyingPower``: the oracle's cash check without
        its deficit carry -- an order the cash refuses is refused alone, whole, and the
        orders behind it are checked against the cash really left, the sales of the same
        batch counted first (Interactive Brokers' cash account). A run the oracle never
        refuses is the oracle's run, bit for bit. ``"oracle"`` puts the default back,
        refused-order carry included (backtrader's, which the oracle tests reproduce).
        Call it before ``run``.
        """
        if account in ("cash", "oracle"):
            cls = CashAccountBuyingPower if account == "cash" else CompatCashBuyingPower
            models = self.models.replace(
                buying_power=cls(checksubmit=self.p.checksubmit, shortcash=self.p.shortcash),
                margin_interest=NoInterest())
            self._tw_margin_ledger = None
            self.set_profile(models, margin_call=False)
            return None
        if account != "reg_t":
            raise ValueError("account is 'reg_t', 'cash' or 'oracle'")
        ledger = MarginLedger(currency=self.cashbook.account_currency, benchmark=benchmark_name)
        bp = RegTMargin(initial, maintenance, short_initial, short_maintenance, ledger=ledger,
                        checksubmit=self.models.buying_power.checksubmit,
                        shortcash=getattr(self.models.buying_power, "shortcash", True))
        interest = (MarginInterest(benchmarks, schedules, ledger=ledger, cash_adjustment=cash_adjustment)
                    if benchmarks else NoInterest())
        self.set_profile(self.models.replace(buying_power=bp, margin_interest=interest), margin_call=False)
        self.margin_call_model = RegTMarginCall(ledger) if margin_call else None
        self._tw_margin_ledger = ledger
        return ledger

    def margin_report(self) -> dict | None:
        """The ``MarginLedger`` of ``set_margin("reg_t")`` as a dict (None for a cash account)."""
        ledger = getattr(self, "_tw_margin_ledger", None)
        return None if ledger is None else ledger.report()

    def set_cash_interest(self, rate, *, currency: str | None = None, day_count: int = 365):
        """Credit interest on the idle cash from a rate series: at each new date, the positive
        balance of ``currency`` (the account's by default) earns ``rate`` of the previous
        date, ``balance * rate * days / day_count``. ``rate``: an annual fraction (0.045),
        a ``RateSeries`` (``percent=True`` for a series in percent), a pandas Series indexed
        by date, or ``callable(ns)``; ``None`` removes it. Call once per currency. Returns the
        ``margin.CashInterest``, whose ``earned`` sums what was credited. Composes with
        ``set_margin`` (debits); do not combine with ``FlatMarginInterest(credit_rate=)``.
        """
        interest = self._tw_cash_interest
        if interest is None:
            interest = self._tw_cash_interest = CashInterest(day_count)
        interest.day_count = day_count
        interest.set_rate(rate, currency)
        if currency is not None and currency != self.cashbook.account_currency:
            self.cashbook.ensure(currency)
            self._refresh_cash_flags()
        self._accruals = True
        return interest

    # -- forex and perpetuals (``tradewind.forex``) ----------------------------------------
    def set_leverage(self, data, leverage: float, *, maintenance: float | None = None,
                     lot: float | None = None, margin_call: bool = True):
        """Trade ``data`` (a currency pair, a perpetual) on margin: a position may be worth
        up to ``leverage`` times the equity, and below ``maintenance`` (a fraction of its
        value, half the initial margin by default) a margin call cuts it. ``lot``: every
        order size is rounded toward zero to a multiple of it (1 000 for a micro lot), an
        order smaller than one lot is ``Rejected``. Call it after ``adddata``, before
        ``run``. A position still passes its whole value through the cash, which turns
        negative: a debit costs nothing unless ``set_margin`` or an interest model says so.
        """
        from .forex import ForexMargin

        if not leverage >= 1:
            raise ValueError("leverage is at least 1")
        initial = 1.0 / leverage
        if maintenance is None:
            maintenance = initial / 2
        # one model per pair of rates, so that a batch of orders shares the margin left
        model = self._tw_forex_models.get((initial, maintenance))
        if model is None:
            model = self._tw_forex_models[(initial, maintenance)] = ForexMargin(initial, maintenance)
        security = self._security(data)
        self.set_models(data, buying_power=model)
        if lot is not None:
            if not lot > 0:
                raise ValueError("lot is positive")
            self._tw_lots[security.id] = float(lot)
            self.set_properties(data, dataclasses.replace(security.properties, lot_size=float(lot)))
        if margin_call and self.margin_call_model is None:
            from .realistic import MarginCallModel

            self.margin_call_model = MarginCallModel()
        return model

    def set_financing(self, data, long, short=None, *, day_count: int = 365):
        """Credit (or charge) a position held on ``data`` for the calendar days it is held:
        its notional at the previous close times an annual rate. ``long``: what a long
        earns (negative: pays), such as the pair's interest differential, foreign minus
        domestic; ``short``: what a short earns, ``-long`` by default. Rates as in
        ``set_cash_interest``. Returns the ``forex.Financing`` (``total``: credited so far,
        in the quote currency)."""
        from .forex import Financing

        return self._tw_add_carry(data, Financing(long, short, day_count))

    def set_funding(self, data, rates):
        """The funding payments of a perpetual: ``rates`` is a series ``{timestamp: rate}``;
        at each payment a long pays ``notional x rate``, a short receives it. Returns the
        ``forex.Funding``."""
        from .forex import Funding

        return self._tw_add_carry(data, Funding(rates))

    def _tw_add_carry(self, data, carry):
        security = self._security(data)
        # one of each kind per security: setting it again replaces it
        kept = [c for c in self._tw_carries.get(security.id, ()) if type(c) is not type(carry)]
        self._tw_carries[security.id] = [*kept, carry]
        self._accruals = True
        return carry

    def _tw_accrue_carries(self, s: TimeSlice) -> None:
        """Phase 4: the positions held since the previous slice, before today's fills."""
        prev = self._prev_accrual
        if prev is None:
            return
        prev, now = int(prev), int(s.time)
        for sid, carries in self._tw_carries.items():
            security = self.securities[sid]
            data = security.feed
            quantity = self.getposition(data).size
            if not quantity or not len(data):
                continue
            # the close of the previous slice: this bar's is not known yet
            price = data.close[-1] if len(data) > 1 and s.has_bar[sid] else data.close[0]
            notional = abs(quantity) * price * security.properties.contract_multiplier
            for carry in carries:
                amount = carry.flow(prev, now, quantity, notional)
                if amount:
                    self.cashbook.add(security.properties.quote_currency, amount)

    def _tw_round_to_lot(self, order, lot: float) -> bool:
        """Round the order's size to a multiple of ``lot``, toward zero (away from it for a
        margin call, which must free enough); False when nothing is left."""
        n = abs(order.size) / lot
        n = math.ceil(n - 1e-9) if order.info.get("margin_call") else math.floor(n + 1e-9)
        size = math.copysign(n * lot, order.size)
        if size != order.size:
            order.size = order.created.size = order.created.remsize = order.executed.remsize = size
        return bool(n)

    # -- early exercise and assignment (``tradewind.options``) ------------------------------
    def exercise(self, data, size: float | None = None):
        """Exercise ``size`` contracts (all by default) of a long American option, decided
        at this bar's close: at the next slice the strike is paid and the underlying (or the
        cash) received, before any fill. Returns the ``options.EarlyExercise`` queued."""
        from .options import AMERICAN, EarlyExercise

        contract = getattr(data, "contract", None)
        if contract is None or contract.style != AMERICAN:
            raise ValueError("exercise needs an American option feed (add_options)")
        held = self.getposition(data).size
        queued = sum(e.quantity for e in self._tw_exercises if e.security == data.security.id)
        size = held - queued if size is None else size
        if not 0 < size <= held - queued:
            raise ValueError(f"cannot exercise {size:g} of {held - queued:g} contracts held long")
        under = getattr(data, "_tw_underlying", None)
        if under is None or not len(under):
            raise ValueError("the option has no underlying bar to settle on")
        event = EarlyExercise(data.security.id, self._now, under.security.id, float(size),
                              float(under.close[0]))
        self._tw_exercises.append(event)
        return event

    def _tw_apply_exercises(self) -> None:
        events, self._tw_exercises = self._tw_exercises, []
        for event in events:
            event.apply_to(self)
            if event.quantity:
                self.exercises.append(event)
                self.bus.publish(CorporateActionEvent(self._now, 0, event))
        self._mark_cache = None

    def _tw_check_assignments(self, s: TimeSlice) -> None:
        """Phase 9, at the close: the short American contracts their model assigns."""
        from .options import EarlyExercise

        today = None
        for data in self._tw_assignable:
            security = data.security
            held = self.getposition(data).size
            under = data._tw_underlying
            if held >= 0 or security._delisted or not s.has_bar[security.id] \
                    or not s.has_bar[under.security.id]:
                continue
            today = today or num2date(self._dtnum).date()
            contract = data.contract
            spot = float(under.close[0])
            if contract.expiry > today and data._tw_assignment.assigns(
                    contract, float(data.close[0]), spot, today):
                self._tw_exercises.append(EarlyExercise(security.id, self._now, under.security.id,
                                                        float(held), spot))

    # -- currencies ---------------------------------------------------------------------
    def set_account_currency(self, currency: str) -> None:
        """The currency of the cash, the value and ``getcash()`` (USD by default). Call it
        before ``run``; the starting cash keeps its amount, now in ``currency``."""
        if currency == self.cashbook.account_currency:
            return
        old = self.cashbook
        book = CashBook(currency, old.account.amount)
        for cash in old:
            if cash is not old.account:
                book.ensure(cash.currency, cash.conversion_rate, cash.conversion_source).amount += cash.amount
        self.cashbook = book
        for security in self.securities:
            if security.properties.quote_currency != currency:
                book.ensure(security.properties.quote_currency)
        self._refresh_cash_flags()

    def set_properties(self, data, properties) -> None:
        """Contract terms of ``data``'s security (``SymbolProperties``: quote currency,
        multiplier, lot...). A quote currency other than the account's needs a conversion
        (``set_conversion``) for the value to be marked."""
        data.symbol_properties = properties
        security = getattr(data, "security", None)
        if security is not None and security._broker is self:
            security.properties = properties
            self.portfolio.multiplier[security.id] = properties.contract_multiplier
            if properties.quote_currency != self.cashbook.account_currency:
                self.cashbook.ensure(properties.quote_currency)
        self._mark_cache = None
        self._refresh_cash_flags()

    def set_conversion(self, currency: str, data, invert: bool = False) -> None:
        """Price ``currency`` in the account currency from the closes of the feed ``data``
        (added to the engine like any other): its close is the value of one unit of
        ``currency`` in the account currency (``EURUSD`` for EUR in a USD account), or its
        inverse with ``invert`` (``USDJPY`` for JPY). The rate moves at each slice (phase 2),
        to the feed's last close."""
        cash = self.cashbook.ensure(currency)
        self._fx_sources[currency] = (data, bool(invert))
        security = getattr(data, "security", None)
        cash.conversion_source = security.id if security is not None and security._broker is self else None
        self._refresh_cash_flags()

    def _refresh_cash_flags(self) -> None:
        account = self.cashbook.account_currency
        props = [s.properties for s in self.securities]
        self._foreign = bool(self._fx_sources) or any(p.quote_currency != account for p in props) or \
            len(self.cashbook) > 1
        sets = [s.models for s in self.securities] or [self.models]
        self._multi_cash = self._foreign or any(type(m.settlement) is not ImmediateSettlement for m in sets)

    def _update_rates(self) -> None:
        """Phase 2, broker side: each converted currency at its feed's last close."""
        book = self.cashbook
        for currency, (data, invert) in self._fx_sources.items():
            if len(data):
                rate = data.close[0]
                book[currency].conversion_rate = 1.0 / rate if invert else rate

    def fx_rates(self, ids) -> np.ndarray:
        """The conversion rate of each security's quote currency (1.0 for the account's)."""
        book = self.cashbook
        account = book.account_currency
        out = np.ones(len(ids))
        securities = self.securities
        for k, sid in enumerate(np.asarray(ids).tolist()):
            ccy = securities[sid].properties.quote_currency
            if ccy != account:
                out[k] = book[ccy].conversion_rate
        return out

    def _cash_total(self) -> float:
        """Every balance in the account currency plus the unsettled proceeds."""
        book = self.cashbook
        total = book.total_in_account_currency()
        if book._unsettled:
            total += book.unsettled().amount
        return total

    def start(self, datas, market: MarketState) -> None:
        """Bind the run's feeds (``SecurityId`` = adddata order) and its market state."""
        for data in datas:
            self.register(data)
        self.market = market
        for security in self.securities:
            security._market = market
        self._accruals = self._needs_accruals()
        self._refresh_cash_flags()
        self._mark_cache = None
        if self._multi_cash:
            # the settlement models' unsettled cash counts in the value from the first mark
            seen = set()
            for security in self.securities:
                m = security.models.settlement
                if id(m) not in seen and not isinstance(m, ImmediateSettlement):
                    seen.add(id(m))
                    self.cashbook.register_unsettled(m.unsettled)

    def _tw_feed_added(self) -> None:
        """A feed joined the run (``Engine.adddata`` during it)."""
        self._accruals = self._needs_accruals()
        self._refresh_cash_flags()
        self._mark_cache = None

    def _needs_accruals(self) -> bool:
        if self._tw_cash_interest is not None or self._tw_carries:
            return True
        sets = [s.models for s in self.securities] or [self.models]
        return any(not getattr(m.settlement, "noop_scan", False) or not getattr(m.shortable, "noop_fees", False)
                   or not getattr(m.margin_interest, "noop_accrue", False) for m in sets)

    # -- configuration -----------------------------------------------------------------
    def set_cash(self, cash):
        # Observed on the oracle: the portfolio value follows at once, before the run (an
        # analyzer's ``start`` reads it) and during it -- and it becomes the cash alone, the
        # open positions left out until the next bar's mark (probe ``setcash_held``; corpus
        # ``parameter_uncertainty…`` credits a monthly rate with ``setcash`` and then sizes
        # its book on ``getvalue()``, which reads that cash).
        self.cash = self.startingcash = float(cash)
        self._value = self.cash

    setcash = set_cash

    def get_cash(self):
        return self.cash

    getcash = get_cash

    def add_cash(self, cash):
        # Observed on the oracle (probe ``add_cash_timing``): the addition is not visible to
        # ``getcash``/``getvalue`` in the bar that requests it, the next bar's batch check and
        # fills still run on the old cash, and it lands at the end of that pass (phase 7) --
        # before the notifications of the bar are read. Several requests are summed first.
        self._cash_addition.append(float(cash))

    @property
    def _coc(self):
        return self.models.fill.coc

    def set_coc(self, coc):
        self.models.fill.coc = bool(coc)

    def set_coo(self, coo):
        self._coo = bool(coo)

    # Observed on the oracle (probes ``slippage_*``): the flags passed here replace the
    # broker's, ``slip_open`` included -- called with the amount alone, a market order
    # filled at the open slips (corpus ``the_profitability_of_technical_analysis…``,
    # ``price_overreactions_in_the_cryptocurrency_market``)
    def set_slippage_perc(self, perc, slip_open=True, slip_limit=True, slip_match=True, slip_out=False):
        slip = self._compat_slippage()
        slip.perc, slip.fixed = float(perc), 0.0
        self._compat_slip_flags(slip, slip_open, slip_limit, slip_match, slip_out)

    def set_slippage_fixed(self, fixed, slip_open=True, slip_limit=True, slip_match=True, slip_out=False):
        slip = self._compat_slippage()
        slip.fixed, slip.perc = float(fixed), 0.0
        self._compat_slip_flags(slip, slip_open, slip_limit, slip_match, slip_out)

    @staticmethod
    def _compat_slip_flags(slip, slip_open, slip_limit, slip_match, slip_out):
        slip.slip_open, slip.slip_limit = bool(slip_open), bool(slip_limit)
        slip.slip_match, slip.slip_out = bool(slip_match), bool(slip_out)

    def _compat_slippage(self):
        slip = self.models.slippage
        if not hasattr(slip, "perc"):
            raise TypeError(f"the broker's slippage model is {type(slip).__name__}, not the compatible one: "
                            "replace it with set_models(data, slippage=...) or set_profile(...)")
        return slip

    def set_checksubmit(self, checksubmit):
        self.p.checksubmit = checksubmit
        self.models.buying_power.checksubmit = checksubmit

    def set_shortcash(self, shortcash):
        self.p.shortcash = shortcash
        self.models.buying_power.shortcash = shortcash

    def set_fundmode(self, fundmode, fundstartval=None):
        self.p.fundmode = fundmode

    def get_fundmode(self):
        return self.p.fundmode

    def set_filler(self, filler):
        self._filler = filler

    # -- state ---------------------------------------------------------------------------
    def getposition(self, data):
        return self.positions[data]

    def get_value(self, datas=None, mkt=False, lever=False):
        # Observed on the oracle: with ``datas`` of one feed the result is the value of that
        # position alone, without the cash (two feeds or more: ``_listed_value``; an empty
        # list: the whole book) -- and asking for it applies any pending
        # ``add_cash`` on the spot (``getcash`` reflects it from then on), which is how a
        # same-bar ``order_target_value`` after ``add_cash`` gets its batch checked against
        # the new cash while a plain ``sell`` does not (probe ``add_cash_timing``).
        if datas is None:
            # Observed on the oracle: the plain portfolio value is the one marked once per
            # bar, after that bar's fills and cash additions -- a same-bar ``add_cash`` or a
            # ``get_value(datas=...)`` that applied one does not move it until the next bar.
            return self.cash if self._value is None else self._value
        if not datas:
            # Observed on the oracle (probe ``get_value_feeds``): an empty list asks for the
            # whole book -- the pending additions land, the portfolio is marked again and
            # the plain ``getvalue()`` reads that value for the rest of the bar
            return self._get_value()
        if self._cash_addition:
            self._land_additions()
        value = 0.0
        if len(datas) > 1:
            return self._listed_value(datas)
        if isinstance(datas, (list, tuple)) and len(datas) == 1:
            # the common read (``order_target_value``): one position, no scan of the book
            data = datas[0]
            pos = self.positions.get(data)
            if pos is not None and pos.size and len(data):
                value += self.getcommissioninfo(data).getvalue(pos, data.close[0])
                m = data.security.properties.contract_multiplier
                if m != 1.0:
                    value = value * m
                if self._foreign:
                    value = value * self.fx_rates([data.security.id])[0]
            return value
        wanted = {id(d) for d in datas}    # by identity: a feed compares equal by its close
        for data, pos in self.positions.items():
            if id(data) not in wanted:
                continue
            if not pos.size:
                continue
            if len(data) == 0:
                continue
            comminfo = self.getcommissioninfo(data)
            m = self._security(data).properties.contract_multiplier
            v = comminfo.getvalue(pos, data.close[0])
            v = v if m == 1.0 else v * m
            if self._foreign:
                v = v * self.fx_rates([data.security.id])[0]
            value += v
        return value

    getvalue = get_value

    def _listed_value(self, datas):
        """``get_value(datas)`` with two feeds or more. Observed on the oracle (probe
        ``get_value_feeds``; corpus ``the_risk_and_return_characteristics_of_the_buy_write…``,
        which calls ``get_value(self.datas)`` after ``add_cash`` to settle its option P&L
        inside the bar): the answer is the cash **plus** the listed feeds' positions (each
        listing counted, a flat feed adds nothing, an unlisted position is left out) --
        not the positions alone as with one feed -- and the plain ``getvalue()`` reads that
        same value for the rest of the bar. The pending additions landed in ``get_value``."""
        terms = 0.0
        for data in datas:
            pos = self.positions.get(data)
            if pos is None or not pos.size or len(data) == 0:
                continue
            e, u = _mark_terms(self.getcommissioninfo(data), pos, data.close[0])
            m = self._security(data).properties.contract_multiplier
            if m != 1.0:
                e, u = e * m, u * m
            if self._foreign:
                r = self.fx_rates([data.security.id])[0]
                e, u = e * r, u * r
            terms += e
            terms += u
        self._value = (self._cash_total() if self._multi_cash else self.cash) + terms
        return self._value

    def _get_value(self, datas=None, lever=False):
        """The broker's own revaluation, which four published corpus strategies call right
        after ``add_cash`` to settle it inside the bar. Observed on the oracle (probe
        ``private_get_value``): every queued addition lands at once (``getcash`` shows it
        from then on, so do the next bar's batch check and fills), the portfolio is marked
        again, and that value is both returned and what the plain ``getvalue()`` reads for
        the rest of the bar; with nothing queued the mark is unchanged."""
        if datas is not None:
            return self.get_value(datas=datas, lever=lever)
        if self._cash_addition:
            self._land_additions()
        self.mark(None)
        return self._value

    def _mark_value(self):
        """``cash + t``, ``t`` the terms of every open position (``_mark_terms``) summed left
        to right from zero, in the order the positions were first touched."""
        market = self.market
        if market is None:
            terms = 0.0
            for data, pos in self.positions.items():
                if not pos.size or len(data) == 0:
                    continue
                if getattr(data, "_tw_future", None) is not None:
                    # a futures position adds its unsettled P&L, not its notional
                    e, u = pos.size * (data.close[0] - self._tw_futures.reference.get(
                        data.security.id, data.close[0])), 0.0
                else:
                    e, u = _mark_terms(self.getcommissioninfo(data), pos, data.close[0])
                m = self._security(data).properties.contract_multiplier
                if m != 1.0:
                    e, u = e * m, u * m
                if self._foreign:
                    r = self.fx_rates([data.security.id])[0]
                    e, u = e * r, u * r
                terms += e
                terms += u
            return (self._cash_total() if self._multi_cash else self.cash) + terms
        order = self.positions.order
        cash = self._cash_total() if self._multi_cash else self.cashbook.account.amount
        if not order:
            return cash
        cache = self._mark_cache
        if cache is None or cache[0] != len(order) or cache[1] != self._comminfo_key():
            cache = self._mark_cache = self._build_mark_cache()
        _, _, ids, mult, lev, scalar_idx, cmult, fut = cache
        pf = self.portfolio
        q = pf.quantity[ids]
        live = (q != 0) & (market.length[ids] > 0)
        if not live.any():
            return cash
        price = market.flat["close"][market.offsets[ids] + market.length[ids] - 1]
        avg = pf.average_price[ids]
        # the entry value then the open P&L of each position (``_mark_terms``), the same
        # float operations element by element
        levered = (q > 0) & (lev != 1.0) & (price > 0.0)   # at a close <= 0: size x close
        entry = np.where(levered, q * avg / lev, q * price)
        pnl = np.where(levered, q * (price - avg) * mult, 0.0)
        if scalar_idx:
            securities = self.securities
            for k in scalar_idx:
                if live[k]:
                    data = securities[ids[k]].feed
                    entry[k], pnl[k] = _mark_terms(self.getcommissioninfo(data), self.positions[data],
                                                   data.close[0])
        if fut is not None:
            # futures (spec/09 § 4): the unsettled P&L against the settlement reference, not
            # the notional
            refs = self._tw_futures.reference
            ref = np.array([refs.get(int(i), 0.0) for i in ids[fut]])
            entry[fut] = q[fut] * (price[fut] - ref)
            pnl[fut] = 0.0
        if cmult is not None:
            # contract multipliers (options): value = quantity x price x multiplier
            entry = entry * cmult
            pnl = pnl * cmult
        if self._foreign:
            # securities quoted in another currency, valued in the account currency
            rates = self.fx_rates(ids)
            entry = entry * rates
            pnl = pnl * rates
        terms = np.column_stack((entry[live], pnl[live])).ravel()
        # sequential, not pairwise: ``add.accumulate`` adds left to right like the loop
        return cash + float(np.add.accumulate(np.concatenate(((0.0,), terms)))[-1])

    def _build_mark_cache(self):
        order = self.positions.order
        ids = np.array(order, dtype=np.int64)
        securities = self.securities
        comminfos = [self.getcommissioninfo(securities[i].feed) for i in order]
        plain = np.array([_plain_comminfo(ci) for ci in comminfos], dtype=bool)
        mult = np.array([float(ci.p.mult) for ci in comminfos])
        lev = np.array([float(ci.get_leverage()) for ci in comminfos])
        scalar_idx = np.flatnonzero(~plain).tolist()
        cmult = np.array([securities[i].properties.contract_multiplier for i in order], dtype=np.float64)
        fut = np.array([getattr(securities[i].feed, "_tw_future", None) is not None for i in order], dtype=bool)
        return (len(order), self._comminfo_key(), ids, mult, lev, scalar_idx,
                cmult if (cmult != 1.0).any() else None, fut if fut.any() else None)

    def _comminfo_key(self):
        """Changes whenever a scheme is set, added or replaced (even in the dict directly)."""
        # leverage too: a strategy may set ``comminfo.p.leverage`` on a scheme in place
        return (self._comminfo_version, tuple(map(id, self.comminfo.values())),
                tuple(ci.p.leverage for ci in self.comminfo.values()))

    def get_orders_open(self, safe=False):
        return [o for o in self.pending]

    def get_notification(self):
        """The oldest undelivered notification (an order as it was, or a trade)."""
        event = self.bus.pop()
        if event is None:
            return None
        return event.order if isinstance(event, OrderEvent) else getattr(event, "trade", event)

    def notify(self, order):
        # A notification carries the status at the moment it was raised: the strategy
        # sees Submitted then Accepted, not Accepted twice, even though the live order
        # object has already moved on; ``executed`` is frozen with it.
        if self._tw_quiet_orders:
            if order._tw_oco is not None and not order.alive():
                self._tw_end_oco(order)
            return
        clone = order._snapshot()
        security = getattr(order.data, "security", None)
        ex = order.executed
        self.bus.publish(OrderEvent(self._now, 0, order.ref, security.id if security is not None else None,
                                    order.status, ex.size, ex.price, ex.comm, "", clone))
        if order._tw_oco is not None and not order.alive():
            self._tw_end_oco(order)

    # -- one-cancels-others ------------------------------------------------------------------
    @staticmethod
    def _tw_link_oco(order, oco):
        """``order`` joins the OCO group of ``oco`` (one group however the members name
        each other: ``b`` oco ``a`` then ``c`` oco ``b`` is the group a, b, c)."""
        group = oco._tw_oco
        if group is None:
            group = oco._tw_oco = [oco]
        group.append(order)
        order._tw_oco = group

    def _tw_end_oco(self, order):
        """``order`` of an OCO group ended (filled, cancelled, expired, refused): every other
        member waiting in the book is cancelled now, the latest made first. Observed on the
        oracle (probe ``oco``): the members' own notification comes first, then ``Canceled``
        for the others in reverse creation order; a member still waiting for its batch
        acceptance is left to it (the batch refuses what follows a refusal: ``Margin``)."""
        group = order._tw_oco
        for member in group:
            member._tw_oco = None
        remaining = self._tw_fill_remaining
        for other in reversed(group):
            if other is order or not other.alive() or other in self.submitted:
                continue
            if other in self.pending:
                self.pending.remove(other)
            elif remaining is not None and other in remaining:
                remaining.remove(other)
            other.cancel()
            self.notify(other)

    # -- order entry -------------------------------------------------------------------------
    def buy(self, owner, data, size, price=None, plimit=None, exectype=None, valid=None,
            tradeid=0, oco=None, trailamount=None, trailpercent=None, parent=None, transmit=True,
            histnotify=False, _checksubmit=True, **kwargs):
        order = BuyOrder(owner=owner, data=data, size=abs(size), price=price, plimit=plimit,
                         exectype=exectype, valid=valid, tradeid=tradeid, trailamount=trailamount, trailpercent=trailpercent,
                         **kwargs)
        if oco is not None:
            self._tw_link_oco(order, oco)
        return self.submit(order, check=_checksubmit)

    def sell(self, owner, data, size, price=None, plimit=None, exectype=None, valid=None,
             tradeid=0, oco=None, trailamount=None, trailpercent=None, parent=None, transmit=True,
             histnotify=False, _checksubmit=True, **kwargs):
        order = SellOrder(owner=owner, data=data, size=-abs(size), price=price, plimit=plimit,
                          exectype=exectype, valid=valid, tradeid=tradeid, trailamount=trailamount, trailpercent=trailpercent,
                          **kwargs)
        if oco is not None:
            self._tw_link_oco(order, oco)
        return self.submit(order, check=_checksubmit)

    def submit(self, order, check=True):
        """Submitted now; accepted, as a batch, at phase 5 of the next slice.

        Observed on the oracle: the notifications of a bar arrive as all the Submitted,
        then all the Accepted, then the fills -- acceptance is a broker step at the next
        bar, not part of submission. With ``checksubmit`` the order is pre-checked
        against the cash at the current close and goes straight to ``Margin`` when it
        cannot be afforded, without ever being Accepted.
        """
        security = self._security(order.data)
        order.comminfo = self.getcommissioninfo(order.data)
        order.submit(self)
        self.orders.append(order)
        order._check = check
        if self._tw_lots:
            lot = self._tw_lots.get(security.id)
            if lot is not None and not self._tw_round_to_lot(order, lot):
                order.reject()
                self.notify(order)
                return order
        if not getattr(security.models.buying_power, "checksubmit", True):
            # Observed on the oracle (probe ``checksubmit_off``): without the pre-check an
            # order is accepted at once -- no Submitted notification, an Accepted one
            # delivered with the next bar's -- and so ``cancel()`` in the bar that placed
            # it does cancel it. The cash is only checked at the fill (Margin there).
            order.accept(self)
            self.notify(order)
            self.pending.append(order)
            return order
        self.notify(order)
        # Cheat-on-close changes nothing here: observed on the oracle, the batch is still
        # accepted and notified when the next bar arrives; only the fill price of a market
        # order becomes the close of the bar it was placed on (see the fill model).
        self.submitted.append(order)
        return order

    def cancel(self, order, bracket=False):
        # Observed on the oracle (probe ``cancel_timing``): an order still waiting for its
        # batch acceptance (``checksubmit``, the default) cannot be cancelled -- in the ``next`` that placed it, or inside
        # the ``notify_order`` that placed it -- and goes on to be accepted and filled as if
        # nothing had been asked. Only an accepted order not yet filled is cancelled.
        if order in self.pending:
            self.pending.remove(order)
            order.cancel()
            self.notify(order)
            if order._tw_bracket is not None:
                self._tw_end_bracket(order)
            return True
        return False

    # -- brackets ----------------------------------------------------------------------------
    def _tw_link_bracket(self, legs):
        """Tie the orders of a bracket together, as observed on the oracle (probes
        ``bracket_orders``, ``bracket_batch``): the children name the entry as their
        ``parent``; only the last order carries ``transmit``; a child cannot fill before
        the bar after the entry's fill."""
        for leg in legs:
            leg._tw_bracket = legs
            leg.transmit = False
        legs[-1].transmit = True
        for child in legs[1:]:
            child.parent = legs[0]
            child._tw_waiting = True

    def _tw_end_bracket(self, order, remaining=None):
        """``order`` filled as a child, or ended without filling: every other live order of
        its bracket ends now, in bracket order -- ``Canceled`` once accepted, ``Rejected``
        while still waiting for the batch check (observed on the oracle, probe
        ``bracket_batch``: a refused entry rejects its children; a refused child cancels the
        accepted entry and rejects its sibling)."""
        for other in order._tw_bracket:
            if other is order or not other.alive():
                continue
            if other in self.submitted:
                self.submitted.remove(other)
                other.reject(self)
                self.notify(other)
                continue
            for queue in (self.pending, remaining):
                if queue is not None and other in queue:
                    queue.remove(other)
            other.cancel()
            self.notify(other)

    def _tw_bracket_step(self, order, remaining, activate):
        """After ``order`` of a bracket went through the fill phase."""
        if order.status == Order.Completed:
            if order.parent is None:
                activate.extend(order._tw_bracket[1:])
            else:
                self._tw_end_bracket(order, remaining)
        elif not order.alive():
            self._tw_end_bracket(order, remaining)

    # -- the slice: phases 3 to 8 --------------------------------------------------------------
    def on_slice(self, s: TimeSlice) -> None:
        self.set_time(s)
        self.corporate_actions(s)
        self.accruals(s)
        self.acceptance(s)
        self.fills(s)
        self.transfers(s)
        self.mark(s)

    def set_time(self, s: TimeSlice) -> None:
        """Phase 0, broker side: the time events and fees are stamped with."""
        self._now = s.time
        self._dtnum = s.dtnum

    def next(self, upcoming=None):
        """Compat entry: phases 5 to 8 against the bars the feeds have just moved to."""
        self.acceptance(None)
        self.fills(None)
        self.transfers(None)
        self.mark(None)

    # phase 3
    def corporate_actions(self, s: TimeSlice | None) -> None:
        """Splits, dividends, symbol changes and delistings effective now, applied to
        holdings and open orders before any fill (spec/05 § 10, Q2); none with the
        oracle's data."""
        if s is None:
            return
        if self._tw_receivables:
            self._tw_pay_receivables(s.time)
        if self._tw_exercises:
            self._tw_apply_exercises()
        if not s.actions:
            return
        securities = self.securities
        for action in sorted(s.actions, key=lambda a: (a.security, a.rank)):
            securities[action.security].models.corporate_actions.apply(action, self)
            self.bus.publish(CorporateActionEvent(self._now, 0, action))
        self._mark_cache = None

    def _tw_receive(self, pay_time: int, amount: CashAmount, security) -> None:
        """A dividend entitled on its ex-date and paid on ``pay_time``: carried until then
        (counted in the marked value), credited at phase 3 of the first slice at or after
        it, through the security's settlement model."""
        self._tw_receivables.append((pay_time, amount, security))

    def _tw_pay_receivables(self, now) -> None:
        due = [r for r in self._tw_receivables if r[0] <= now]
        if not due:
            return
        self._tw_receivables = [r for r in self._tw_receivables if r[0] > now]
        for _, amount, security in due:
            security.models.settlement.apply_funds(security, amount, now, self.cashbook)

    def receivables(self) -> float:
        """Dividends entitled and not yet paid, in the account currency."""
        total = 0.0
        for _, amount, _ in self._tw_receivables:
            total += self.cashbook.convert(amount.amount, amount.currency, self.cashbook.account_currency)
        return total

    def _tw_close_trade(self, data, size, price, pnl) -> None:
        """Close ``data``'s open trade outside an order (a delisting liquidated): the trade
        list, ``TradeAnalyzer`` and ``notify_trade`` see it closed at ``price``."""
        trade = self.trades.get(data)
        if trade is None or not trade.isopen:
            return
        trade.update(None, size, price, 0.0, size, pnl, 0.0, self._dtnum, 0)
        if self._tw_quiet_trades:
            return
        owner = None
        for order in reversed(self.orders):
            if order.data is data:
                owner = order.owner
                break
        security = getattr(data, "security", None)
        self.bus.publish(TradeEvent(self._now, 0, security.id if security is not None else None, trade,
                                    owner))

    # phase 4
    def accruals(self, s: TimeSlice | None) -> None:
        """Settlement scan, borrow fees on shorts, margin interest; skipped entirely while
        every security has the no-op oracle models."""
        if self._fx_sources:
            self._update_rates()
        if not self._accruals or s is None:
            return
        now = s.time
        seen = set()
        for security in self.securities:
            m = security.models.settlement
            if id(m) not in seen:
                seen.add(id(m))
                self.cashbook.register_unsettled(m.unsettled)
                m.scan(now, self.cashbook)
        self._borrow_fees(s)
        seen.clear()
        for security in self.securities:
            m = security.models.margin_interest
            if id(m) not in seen:
                seen.add(id(m))
                charged = m.accrue(self.cashbook, self.portfolio, now)
                if charged:
                    self.cashbook.add(self.cashbook.account_currency, -charged)
        if self._tw_cash_interest is not None:
            self._tw_cash_interest.accrue(self.cashbook, now)
        if self._tw_carries:
            self._tw_accrue_carries(s)
        self._prev_accrual = now

    def _borrow_fees(self, s: TimeSlice) -> None:
        prev = self._prev_accrual
        if prev is None or self.market is None:
            return
        years = float(s.time - prev) / (365.0 * 86_400e9)
        pf = self.portfolio
        groups: dict[int, tuple] = {}
        for security in self.securities:
            m = security.models.shortable
            if getattr(m, "noop_fees", False):
                continue
            groups.setdefault(id(m), (m, []))[1].append(security.id)
        for m, sids in groups.values():
            ids = np.array(sids, dtype=np.int64)
            short = pf.quantity[ids] < 0
            if not short.any():
                continue
            ids = ids[short]
            if hasattr(m, "fee_rates"):
                rates = np.asarray(m.fee_rates(ids, s.time), dtype=np.float64)
            else:
                rates = np.array([m.fee_rate(self.securities[i].symbol, s.time) for i in ids])
            price = self.market.gather("close", ids)
            fees = -pf.quantity[ids] * price * pf.multiplier[ids] * rates * years
            for sid, fee in zip(ids.tolist(), fees.tolist()):
                if fee:
                    self.cashbook.add(self.securities[sid].properties.quote_currency, -fee)
                    pf.total_borrow_fees[sid] += fee

    # phase 5
    def acceptance(self, s: TimeSlice | None) -> None:
        """The orders submitted during the previous slice, checked as one batch in
        submission order by each security's buying-power model.

        Observed on the oracle: the submitted orders of a bar are checked as a batch, in
        submission order, against a *running* cash -- a sell earlier in the batch funds a
        buy later in it -- and each is Accepted or Margin before any fill happens. The
        running cash takes the cash flow of **every** order, refused ones included: an
        order is Accepted when the running cash is still non-negative after it, Margin
        otherwise (``a_new_anomaly…``, 2020-05-28: 48 orders, 20 refusals). That carry is
        the oracle's (``CompatCashBuyingPower``); ``set_margin("cash")`` and
        ``set_margin("reg_t")`` consume nothing for a refused order.
        """
        submitted = self.submitted
        if not submitted:
            return
        if len(submitted) >= self._tw_vector_min and self._tw_accept_vector():
            return
        state = BatchState(self.cash, {}, self._now)
        pending = self.pending
        while submitted:
            order = submitted.popleft()
            security = order.data.security
            # The pre-check prices the order at what was known when it was placed: the
            # close of the submission bar for a market order, the limit or stop price
            # otherwise -- not at the fill price of the bar that just arrived.
            check = security.models.buying_power.check_order(security, order, self._check_price(order, order.data),
                                                             state)
            state.running_cash -= check.cash_consumed
            if not check.accepted:
                order.margin()
                self.notify(order)
                if order._tw_bracket is not None:
                    self._tw_end_bracket(order)
                continue
            order.accept(self)
            self.notify(order)
            pending.append(order)

    @staticmethod
    def _check_price(order, data):
        et = order.exectype
        if et in (Order.Limit, Order.StopLimit, Order.StopTrailLimit) and order.pricelimit is not None:
            return order.price if et == Order.Limit else order.pricelimit
        if et in (Order.Stop, Order.StopTrail) and order.price is not None:
            return order.price
        if et == Order.Limit and order.price is not None:
            return order.price
        n = len(data)
        if n >= 2:
            return data.close[-1]
        if n == 1:
            return data.close[0]
        return None

    # -- phases 5 and 6 across the securities of a slice (spec/05 § 7.3) ---------------------
    #
    # A batch of at least ``_tw_vector_min`` orders whose securities all carry the default
    # models (``ModelSet.oracle()`` without slippage at the open, a stock-like scheme
    # without leverage, the account currency) is processed as arrays: the prices gathered
    # from ``MarketState``, the fees and cash flows computed on the whole batch, the running
    # cash summed left to right by ``np.add.accumulate`` -- the same float operations, in
    # the same order, as the per-order path, so the results are identical bit for bit. The
    # order stays the batch's: submission order at acceptance, the queue's at the fills
    # (deterministic; it is the oracle's, which a sort by symbol would break). The order
    # objects, positions and trades are then updated one by one, as before. Any other
    # batch, and any order whose cash check fails at a fill, takes the per-order path.
    _tw_vector_min = 32

    def _tw_accept_vector(self) -> bool:
        """Phase 5 on arrays; False (nothing touched) when the batch does not qualify."""
        market = self.market
        if market is None or self._foreign:
            return False
        orders = list(self.submitted)
        n_sec = len(market.length)
        sids, sizes, schemes, checks = [], [], [], []
        margined = False       # an account of ``set_margin``: its refusals take the per-order path
        for o in orders:
            et = o.exectype
            if o._tw_bracket is not None or o._tw_oco is not None or (et != _MARKET and et != _CLOSE):
                return False
            security = o.data.security
            if security._broker is not self or security.id >= n_sec:
                return False
            models = security.models
            bp = models.buying_power
            if type(bp) not in _VECTOR_BUYING_POWER or type(models.fee) is not CommInfoFeeModel:
                return False
            margined = margined or type(bp) is not CompatCashBuyingPower
            ci = o.comminfo
            if (not _scheme_kind(type(ci)) or not ci._stocklike or ci.p.leverage != 1.0
                    or security.properties.contract_multiplier != 1.0):
                return False
            sids.append(security.id)
            sizes.append(o.size)
            schemes.append(ci)
            checks.append(bool(o._check and bp.checksubmit))
        # the pre-check reads the position of each order's security (registering it, in
        # batch order, as ``check_order`` does)
        positions = self.positions
        for o in orders:
            positions[o.data.security.feed]
        ids = np.array(sids, dtype=np.int64)
        length = market.length[ids]
        priced = length >= 1
        # the submission bar's close: ``close[-1]`` once the feed has two bars, ``close[0]``
        # with one, no price (accepted, no cash) before the first
        row = market.offsets[ids] + np.where(length >= 2, length - 2, length - 1)
        price = np.where(priced, market.flat["close"][np.where(priced, row, 0)], 0.0)
        qty = np.array(sizes, dtype=np.float64)
        kind = np.array([_scheme_kind(type(ci)) for ci in schemes])
        comm = np.array([ci._commission for ci in schemes], dtype=np.float64)
        perc = np.array([ci._commtype == CommInfoBase.COMM_PERC for ci in schemes])
        with np.errstate(all="ignore"):
            # no fee is asked for an order without a price (``np.where(priced, kind, 1)``)
            fees = _vector_fees(np.where(priced, kind, 1), comm, perc, schemes, sizes, qty, price,
                                price.tolist())
            delta = np.where(priced, -qty * price - fees, 0.0)
            # running cash after each order: ``running -= cash_consumed`` (= ``-delta``), left
            # to right; an order is refused when it leaves the running cash below zero
            running = np.add.accumulate(np.concatenate(((self.cash,), delta)))[1:]
            refused = (running < 0) & np.array(checks, dtype=bool) & priced
        if margined and refused.any():
            # what the cash refuses, the margin may finance: order by order (nothing touched)
            return False
        self.submitted.clear()
        pending = self.pending
        notify = None if self._tw_quiet_orders else self.notify
        for o, bad in zip(orders, refused.tolist()):
            if bad:
                o.margin()
            else:
                o.accept(self)
                pending.append(o)
            if notify is not None:
                notify(o)
        return True

    def _tw_fill_vector(self, has_bar) -> bool:
        """Phase 6 on arrays; False (nothing touched) when the pass does not qualify."""
        market = self.market
        if market is None or self._foreign:
            return False
        orders = list(self.pending)
        n_bar = len(has_bar)
        account = self.cashbook.account_currency
        seen = set()
        live = []
        for o in orders:
            if (o._tw_bracket is not None or o._tw_oco is not None or o.exectype != _MARKET
                    or o.valid is not None or not o.size):
                return False
            security = o.data.security
            sid = security.id
            if security._broker is not self or sid in seen or sid >= len(market.length):
                return False       # two orders on one security: the per-order path
            seen.add(sid)
            models = security.models
            fill = models.fill
            slip = models.slippage
            if (type(fill) is not NextBarFillModel or fill.coc or type(slip) is not CompatSlippage
                    or ((slip.perc or slip.fixed) and slip.slip_open)
                    or type(models.settlement) is not ImmediateSettlement
                    or type(models.fee) is not CommInfoFeeModel
                    or type(models.buying_power) not in _VECTOR_BUYING_POWER):
                return False
            props = security.properties
            ci = o.comminfo
            if (props.contract_multiplier != 1.0 or props.quote_currency != account
                    or not _scheme_kind(type(ci)) or not ci._stocklike or ci.p.leverage != 1.0):
                return False
            if sid < n_bar and has_bar[sid]:
                live.append(o)
        if live:
            self._tw_fill_live(live)
        # the orders without a bar now wait, in queue order (a default fill is whole: none
        # of the others stays open)
        live_ids = {id(o) for o in live}
        self.pending = collections.deque(o for o in orders if id(o) not in live_ids or o.alive())
        return True

    def _tw_fill_live(self, live) -> None:
        positions = self.positions
        pos = [positions[o.data] for o in live]
        ids = np.array([o.data.security.id for o in live], dtype=np.int64)
        sizes = [o.size for o in live]
        schemes = [o.comminfo for o in live]
        n = len(live)
        # positions, sizes, entry prices and opens as arrays (one order per security)
        S = np.array(sizes, dtype=np.float64)
        P = np.array([p.size for p in pos], dtype=np.float64)
        PP = np.array([p.price for p in pos], dtype=np.float64)
        market = self.market
        O = market.flat["open"][market.offsets[ids] + market.length[ids] - 1]   # this bar's open
        olist = O.tolist()
        kind = np.array([_scheme_kind(type(ci)) for ci in schemes])
        comm = np.array([ci._commission for ci in schemes], dtype=np.float64)
        perc = np.array([ci._commtype == CommInfoBase.COMM_PERC for ci in schemes])
        mult = np.array([ci.p.mult for ci in schemes], dtype=np.float64)
        opening = (P == 0) | ((P > 0) == (S > 0))
        reversing = ~opening & (np.abs(S) > np.abs(P))
        # the two parts of a reversal: close the old position, open the rest
        closed_r = [-p.size if r else 0 for p, r in zip(pos, reversing.tolist())]
        opened_r = [p.size + s if r else 0 for p, s, r in zip(pos, sizes, reversing.tolist())]
        Cr = np.array(closed_r, dtype=np.float64)
        Or = np.array(opened_r, dtype=np.float64)
        with np.errstate(all="ignore"):
            fee = _vector_fees(kind, comm, perc, schemes, sizes, S, O, olist)
            fee_c = _vector_fees(kind * reversing, comm, perc, schemes, closed_r, Cr, O, olist)
            fee_o = _vector_fees(kind * reversing, comm, perc, schemes, opened_r, Or, O, olist)
            # the closing part (a reduction, or the first part of a reversal): the entry
            # value given back plus the P&L, ``(-closed * entry) + (-closed * (price - entry)
            # * mult)``; ``closed`` is the order's size for a reduction, ``-position`` for a
            # reversal
            closed = np.where(reversing, Cr, S)
            pnl = np.where(opening, 0.0, -closed * (O - PP) * mult)
            back = -closed * PP + pnl
            # the cash steps of each order, in the order ``_execute`` adds them
            step1 = np.where(opening, -(S * O), back)
            step2 = -np.where(reversing, fee_c, fee)
            step3 = -(Or * O)
            step4 = -fee_o
            # the checks of ``check_fill`` (opening: the whole order's cash; reversal: the
            # opening part against the cash left after closing)
            delta_open = -S * O - fee
        nsteps = np.where(reversing, 4, 2)
        start = np.concatenate(((0,), np.cumsum(nsteps)[:-1]))
        flat = np.empty(int(nsteps.sum()))
        flat[start] = step1
        flat[start + 1] = step2
        rev_idx = np.flatnonzero(reversing)
        flat[start[rev_idx] + 2] = step3[rev_idx]
        flat[start[rev_idx] + 3] = step4[rev_idx]
        pnl_l = pnl.tolist()
        fee_l = fee.tolist()
        fee_c_l = fee_c.tolist()
        fee_o_l = fee_o.tolist()
        k0 = 0
        cash = self.cash
        restarts = 0
        while k0 < n:
            if restarts > 16:
                # many refusals in one pass: the rest order by order
                for k in range(k0, n):
                    o = live[k]
                    self._execute(o.data.security, o, FillProposal(o.size, olist[k]), self._dtnum)
                return
            base = int(start[k0])
            with np.errstate(all="ignore"):
                run = np.add.accumulate(np.concatenate(((cash,), flat[base:])))
                before = run[start[k0:] - base]
                ok = np.where(opening[k0:], before + delta_open[k0:] >= 0,
                              ~(np.where(reversing[k0:],
                                         before - Cr[k0:] * O[k0:] - fee_c[k0:] - Or[k0:] * O[k0:] - fee_o[k0:],
                                         0.0) < 0))
            bad = np.flatnonzero(~ok)
            j = k0 + int(bad[0]) if bad.size else n
            for k in range(k0, j):
                self._tw_fill_done(live[k], pos[k], olist[k], pnl_l[k], fee_l[k], fee_c_l[k], fee_o_l[k],
                                   schemes[k], int(kind[k]))
            cash = float(run[int(start[j]) - base]) if j < n else float(run[-1])
            self.cash = cash
            if j < n:
                # a refusal or a partial reversal: the per-order path, from the exact cash
                o = live[j]
                self._execute(o.data.security, o, FillProposal(o.size, olist[j]), self._dtnum)
                cash = self.cash
                restarts += 1
            k0 = j + 1

    def _tw_fill_done(self, order, pos, price, pnl, fee, fee_c, fee_o, ci, kind) -> None:
        """The bookkeeping of ``_execute`` for a whole fill whose cash the batch has moved."""
        size = order.size
        oldprice = pos.price
        newsize, _newprice, opened, closed = pos.update(size, price)
        if not closed:
            pnl = 0.0
        if closed and opened:
            fc, fo = fee_c, fee_o
            if kind == 2:
                fc, fo = ci.confirmexec(closed, price), ci.confirmexec(opened, price)
            closedcomm, openedcomm = fc, fo
            comm_final = closedcomm + openedcomm
            trade_parts = (closedcomm, openedcomm)
        else:
            f = ci.confirmexec(size, price) if kind == 2 else fee
            closedcomm = f if closed else 0.0
            openedcomm = f if opened else 0.0
            comm_final = f
            trade_parts = None
        dt = self._dtnum
        order.execute(dt, size, price, closed, -closed * oldprice, closedcomm, opened, opened * price,
                      openedcomm, 0.0, pnl)
        security = order.data.security
        self._account(security, comm_final, pnl)
        order.completed()
        self.notify(order)
        self._update_trade(order, order.data, size, price, opened, closed, pnl, comm_final, dt, newsize,
                           parts=trade_parts)

    # phase 6
    def fills(self, s: TimeSlice | None) -> None:
        """Each accepted, still-open order whose feed has a bar now: the fill model
        proposes, the buying-power model re-checks at the fill price, the fee model prices,
        the settlement model moves the cash."""
        pending = self.pending
        if not pending:
            return
        has_bar = self.market.has_bar if (s is None and self.market is not None) else (
            s.has_bar if s is not None else None)
        if len(pending) >= self._tw_vector_min and has_bar is not None and self._tw_fill_vector(has_bar):
            return
        remaining = collections.deque()
        self._tw_fill_remaining = remaining
        activate: list = []
        while pending:
            order = pending.popleft()
            if order._tw_bracket is not None:
                if order._tw_waiting:
                    remaining.append(order)
                    continue
                self._tw_fill_one(order, has_bar, remaining)
                self._tw_bracket_step(order, remaining, activate)
                continue
            data = order.data
            security = data.security
            if has_bar is not None and (security.id >= len(has_bar) or not has_bar[security.id]):
                remaining.append(order)
                continue
            models = security.models
            fill_model = models.fill
            if (type(fill_model) is NextBarFillModel and order.exectype == _MARKET and order.valid is None
                    and not fill_model.coc):
                # the oracle default on a plain market order: never expires, fills whole at
                # this bar's open moved by the slippage model -- what ``fill`` computes,
                # without building the bar and the parameters (a slipped open takes the
                # general path, which holds it inside the bar)
                o = data.open[0]
                price = slipped(models.slippage, security, order, o, True)
                if price == o or math.isnan(price):
                    if self._execute(security, order, FillProposal(order.size, price), self._dtnum):
                        remaining.append(order)
                    continue
            bar = Bar(self._dtnum, data.open[0], data.high[0], data.low[0], data.close[0], data.volume[0])
            if fill_model.expired(order, bar):
                order.expire()
                self.notify(order)
                continue
            placed = self._tw_placed_bar(fill_model, order, data)
            proposal = fill_model.fill(FillParameters(security, order, bar, placed, self._now, models.slippage))
            if proposal is None:
                remaining.append(order)
                continue
            if self._execute(security, order, proposal, self._dtnum):
                remaining.append(order)    # a part filled, the rest waits for the next bar
        self.pending = remaining
        self._tw_fill_remaining = None
        for child in activate:
            child._tw_waiting = False

    @staticmethod
    def _tw_placed_bar(fill_model, order, data):
        """The bar the order was placed on, for a fill model that prices on it (``coc``):
        the previous bar, or this one for an order placed in a cheat-on-open hook and
        filled in the same slice (observed on the oracle, probe ``next_open``: with
        ``set_coc`` and ``set_coo`` such an order fills at this bar's close)."""
        if not getattr(fill_model, "needs_placed_bar", True):
            return None
        if getattr(order, "_tw_placed_now", False):
            order._tw_placed_now = False
            ago = 0
        elif len(data) >= 2:
            ago = -1
        else:
            return None
        lines = (data.datetime, data.open, data.high, data.low, data.close, data.volume)
        return Bar(*(line[ago] for line in lines))

    def _tw_fill_one(self, order, has_bar, remaining) -> None:
        """The fill phase of one order, by the general path (a bracket's orders)."""
        data = order.data
        security = data.security
        if has_bar is not None and (security.id >= len(has_bar) or not has_bar[security.id]):
            remaining.append(order)
            return
        fill_model = security.models.fill
        bar = Bar(self._dtnum, data.open[0], data.high[0], data.low[0], data.close[0], data.volume[0])
        if fill_model.expired(order, bar):
            order.expire()
            self.notify(order)
            return
        placed = self._tw_placed_bar(fill_model, order, data)
        proposal = fill_model.fill(FillParameters(security, order, bar, placed, self._now,
                                                  security.models.slippage))
        if proposal is None or self._execute(security, order, proposal, self._dtnum):
            remaining.append(order)

    def _execute(self, security, order, proposal, dt) -> bool:
        """Fill ``proposal``; True when the order stays open (a part filled, the rest
        left for the next bars by a volume-capped fill model)."""
        data = order.data
        comminfo = order.comminfo
        models = security.models
        size, price = proposal.quantity, proposal.price
        future = getattr(data, "_tw_future", None)
        if future is not None and future.tick_size:
            price = future.round_price(price)
        pos = self.positions[data]
        now = self._now
        fee = models.fee
        comm = order_fee(fee, security, order, size, price, now)
        allowed = models.buying_power.check_fill(security, order, proposal, self.cash, now)
        if allowed is None:
            order.margin()
            self.notify(order)
            return False
        settlement = models.settlement
        cashbook = self.cashbook
        # every cash flow of a security is in its quote currency (the account's by default)
        ccy = security.properties.quote_currency
        if type(settlement) is ImmediateSettlement:
            # the oracle default: the funds land at once (``apply_funds`` is this add)
            def settle(security, flow, now, cashbook):
                cashbook.add(ccy, flow)
        else:
            def settle(security, flow, now, cashbook):
                settlement.apply_funds(security, CashAmount(flow, ccy), now, cashbook)
        oldprice, oldsize = pos.price, pos.size
        partial = allowed.quantity != size
        if partial:
            # the closing part of a reversal: filled, then the rest refused (Partial, Margin)
            size = allowed.quantity
            comm = order_fee(fee, security, order, size, price, now)
        newsize, _newprice, opened, closed = pos.update(size, price)
        pnl = comminfo.profitandloss(-closed, oldprice, price) if closed else 0.0
        m = security.properties.contract_multiplier
        if future is not None:
            # a futures contract (spec/09 § 3): no notional changes hands; closing contracts
            # moves their unsettled P&L (against the settlement reference), opening moves
            # nothing; each part pays its own fee
            pnl = pnl * m
            settle(security, self._tw_futures.fill_flow(security.id, oldsize, closed, opened, newsize, price, m),
                   now, cashbook)
            if closed and opened:
                closedcomm = order_fee(fee, security, order, closed, price, now)
                openedcomm = order_fee(fee, security, order, opened, price, now)
                cashbook.add(ccy, -closedcomm)
                cashbook.add(ccy, -openedcomm)
                closedcomm = confirm_fee(fee, security, order, closed, price)
                openedcomm = confirm_fee(fee, security, order, opened, price)
                comm_final = closedcomm + openedcomm
                trade_parts = (closedcomm, openedcomm)
            else:
                cashbook.add(ccy, -comm)
                comm_final = confirm_fee(fee, security, order, size, price)
                closedcomm = comm_final if closed else 0.0
                openedcomm = comm_final if opened else 0.0
                trade_parts = None
        elif comminfo.stocklike:
            if m != 1.0:
                pnl = pnl * m
            # Observed on the oracle (probes ``reversal_fees``, ``close_cash``): a fill is
            # one execution per part -- the closing part, then the opening part --, each
            # settled then charged its own fee. Closing gives back the position's entry
            # value plus the P&L, ``(entry value + P&L)``, not the traded value: the two
            # differ in the last bits. A leveraged long's entry value is its margin,
            # ``size * entry / leverage``; opening a long pays ``size * price /
            # leverage``. Shorts are never leveraged.
            lev = comminfo.get_leverage()
            parts = []
            if closed:
                entry = -closed * oldprice / lev if oldsize > 0 else -closed * oldprice
                if m != 1.0:
                    entry = entry * m
                parts.append((closed, entry + pnl))
            if opened:
                flow = -(opened * price) / lev if opened > 0 else -(opened * price)
                parts.append((opened, flow if m == 1.0 else flow * m))
            fees = []
            for part, flow in parts:
                part_fee = comm if len(parts) == 1 else order_fee(fee, security, order, part, price, now)
                settle(security, flow, now, cashbook)
                cashbook.add(ccy, -part_fee)
                fees.append(confirm_fee(fee, security, order, part, price))
            closedcomm = fees[0] if closed else 0.0
            openedcomm = fees[-1] if opened else 0.0
            comm_final = closedcomm + openedcomm if closed and opened else fees[0]
            trade_parts = (closedcomm, openedcomm) if closed and opened else None
        else:
            # futures-like: only the P&L moves the cash
            settle(security, pnl, now, cashbook)
            cashbook.add(ccy, -comm)
            comm_final = confirm_fee(fee, security, order, size, price)
            closedcomm = comm_final if closed else 0.0
            openedcomm = comm_final if not closed else 0.0
            trade_parts = None
        # observed on the oracle (probe ``executed_values``): the closed part is valued at
        # the position's entry price, the opened part at the fill price
        closed_value, opened_value = -closed * oldprice, opened * price
        if m != 1.0 and (comminfo.stocklike or future is not None):
            closed_value, opened_value = closed_value * m, opened_value * m
        order.execute(dt, size, price, closed, closed_value, closedcomm, opened, opened_value,
                      openedcomm, 0.0, pnl)
        self._account(security, comm_final, pnl)
        alive = False
        if partial:
            order.partial()
            self.notify(order)
            order.margin()
        elif order.executed.remsize:
            order.partial()                # volume-capped: the rest stays open
            alive = True
        else:
            order.completed()
        self.notify(order)
        self._update_trade(order, data, size, price, opened, closed, pnl, comm_final, dt, newsize,
                           parts=trade_parts)
        return alive

    @staticmethod
    def _confirm_fee(fee_model, security, order, size, price):
        return confirm_fee(fee_model, security, order, size, price)

    def _account(self, security, fee, pnl):
        pf = self.portfolio
        sid = security.id
        pf.total_fees[sid] += fee
        if pnl:
            pf.realized_pnl[sid] += pnl

    # phase 7
    def _land_additions(self) -> None:
        """Queued ``add_cash`` requests land one after the other, in request order --
        observed on the oracle: summing them first rounds differently (corpus
        ``profitable_mean_reversion…`` 2010-03-12, nine additions of the toolbox's
        membership marks)."""
        cash = self.cash
        for amount in self._cash_addition:
            cash += amount
        self.cash = cash
        self._cash_addition = []

    def transfers(self, s: TimeSlice | None) -> None:
        """Queued ``add_cash`` requests land, one after the other."""
        if self._cash_addition:
            self._land_additions()

    # phase 8
    def mark(self, s: TimeSlice | None) -> None:
        if self._tw_futures is not None and s is not None:
            # the daily settlement of futures positions (spec/09 § 4): their unsettled P&L
            # moves to the cash before the mark, which it leaves unchanged
            self._tw_futures.settle(self, s)
        self._value = self._mark_value()
        if self._tw_receivables:
            # dividends entitled and not yet paid (``dividends="pay_date"``)
            self._value += self.receivables()

    # phase 9
    def margin_call(self, s: TimeSlice | None) -> None:
        """The margin-call model may place liquidation orders, handled from phase 5 of the
        next slice; there is none by default (the oracle never calls)."""
        model = self.margin_call_model
        if model is not None:
            model.check(self, s)
        if self._tw_futures is not None:
            self._tw_futures.check(self, s)
        if self._tw_options is not None:
            self._tw_options.check(self, s)
        if self._tw_assignable and s is not None:
            self._tw_check_assignments(s)

    def _update_trade(self, order, data, size, price, opened, closed, pnl, comm, dt, newsize, parts=None):
        if opened and closed:
            # Observed on the oracle (probe ``analyzers``): a reversing fill closes the
            # trade with its closing part and opens a new one with the rest, each part
            # carrying its own fee (probe ``reversal_fees``) -- a share of the whole fee
            # for a scheme that does not price the parts.
            if parts is None:
                share = abs(closed) / (abs(closed) + abs(opened))
                parts = (comm * share, comm - comm * share)
            self._update_trade(order, data, closed, price, 0.0, closed, pnl, parts[0], dt, 0.0)
            self._update_trade(order, data, opened, price, opened, 0.0, 0.0, parts[1], dt, newsize)
            return
        trade = self.trades.get(data)
        if trade is None or trade.isclosed:
            trade = Trade(data=data, tradeid=order.tradeid)
            self.trades[data] = trade
        trade.update(order, size, price, opened, closed, pnl, comm, dt, newsize)
        if not (trade.justopened or trade.isclosed):
            # observed on the oracle (probe ``executed_values``): ``notify_trade`` hears of a
            # trade when it opens and when it closes, not when a fill only resizes it
            return
        if self._tw_quiet_trades:
            return
        security = getattr(data, "security", None)
        self.bus.publish(TradeEvent(self._now, 0, security.id if security is not None else None, trade,
                                    order.owner))


SimulatedBroker = BackBroker
