"""Orders: a plain record of what was asked and what was executed."""

from __future__ import annotations

import datetime as _dt
import itertools
from typing import ClassVar

_refs = itertools.count(1)


class OrderExecutionBit:
    __slots__ = ("closed", "comm", "dt", "opened", "pnl", "price", "size", "value")

    def __init__(self, dt=None, size=0, price=0.0, closed=0, opened=0, value=0.0, comm=0.0, pnl=0.0):
        self.dt, self.size, self.price = dt, size, price
        self.closed, self.opened, self.value, self.comm, self.pnl = closed, opened, value, comm, pnl


class OrderData:
    """``order.created`` / ``order.executed``: size, price, value, commission, datetime."""

    __slots__ = ("comm", "dt", "exbits", "margin", "pnl", "price", "pricelimit", "remsize", "size", "value")

    def __init__(self, dt=None, size=0, price=0.0, pricelimit=0.0, remsize=0):
        self.dt, self.size, self.price, self.pricelimit = dt, size, price, pricelimit
        self.value, self.comm, self.pnl, self.margin = 0.0, 0.0, 0.0, 0.0
        self.remsize = remsize
        self.exbits = []

    def _copy(self):
        """A shallow copy (what ``copy.copy`` gives, without its generic machinery)."""
        new = OrderData.__new__(OrderData)
        new.comm, new.dt, new.exbits, new.margin, new.pnl = self.comm, self.dt, self.exbits, self.margin, self.pnl
        new.price, new.pricelimit, new.remsize, new.size, new.value = (self.price, self.pricelimit, self.remsize,
                                                                      self.size, self.value)
        return new

    def add(self, dt, size, price, closed=0, opened=0, value=0.0, comm=0.0, pnl=0.0):
        self.exbits.append(OrderExecutionBit(dt, size, price, closed, opened, value, comm, pnl))
        oldsize = self.size
        self.size = oldsize + size
        if self.size:
            self.price = (oldsize * self.price + size * price) / self.size
        self.value += value
        self.comm += comm
        self.pnl += pnl
        self.remsize -= size
        self.dt = dt


def _valid_num(valid, data):
    """``valid`` as the engine's float date. Observed on the oracle (probe ``oco``, case 6):
    a ``date`` or ``datetime`` is that instant (a date is its midnight), a ``timedelta``
    counts from the bar the order is made on; the order expires on the first bar after it.
    A number is already one; ``None`` never expires."""
    if valid is None or isinstance(valid, (int, float)):
        return valid
    from .dateutils import date2num

    if isinstance(valid, (_dt.date, _dt.datetime)):
        return date2num(valid)
    if isinstance(valid, _dt.timedelta):
        try:
            now = float(data.datetime[0]) if len(data) else 0.0
        except (AttributeError, IndexError, TypeError):
            now = 0.0
        return now + valid.total_seconds() / 86400.0
    return valid


def _close_now(data) -> float:
    """The close a feed shows now, 0.0 before its first bar (or for a non-feed)."""
    try:
        return float(data.close[0]) if len(data) else 0.0
    except (AttributeError, IndexError, TypeError):
        return 0.0


class Order:
    # execution types
    Market, Close, Limit, Stop, StopLimit, StopTrail, StopTrailLimit, Historical = range(8)
    ExecTypes: ClassVar[list] = ["Market", "Close", "Limit", "Stop", "StopLimit", "StopTrail", "StopTrailLimit", "Historical"]

    # statuses
    Created, Submitted, Accepted, Partial, Completed, Canceled, Expired, Margin, Rejected = range(9)
    Cancelled = Canceled
    Status: ClassVar[list] = ["Created", "Submitted", "Accepted", "Partial", "Completed", "Canceled", "Expired", "Margin", "Rejected"]

    Buy, Sell = 0, 1

    # the orders of a ``buy_bracket`` / ``sell_bracket`` share one list (entry, stop,
    # limit); a child waits until the bar after its entry fills (spec/02, "Bracket orders")
    _tw_bracket: list | None = None
    _tw_waiting = False
    # the members of a one-cancels-others group share one list (``oco=``)
    _tw_oco: list | None = None
    _tw_spread = None                   # a futures all-or-none group (spec/09 § 11.3)
    trailamount = trailpercent = None   # ``StopTrail`` / ``StopTrailLimit``
    _tw_limit_offset = 0.0              # stop minus limit, kept while the stop trails

    def __init__(self, owner, data, size, price=None, plimit=None, exectype=None, valid=None,
                 ordtype=None, tradeid=0, info=None, trailamount=None, trailpercent=None, **kwargs):
        self.ref = next(_refs)
        self.owner = owner
        self.data = data
        self.size = size  # positive for a buy, negative for a sell
        self.price = price
        self.pricelimit = plimit
        self.plimit = plimit
        self.exectype = Order.Market if exectype is None else exectype
        self.valid = _valid_num(valid, data)
        self.ordtype = ordtype if ordtype is not None else (Order.Buy if size > 0 else Order.Sell)
        self.tradeid = tradeid
        self.status = Order.Created
        # Observed on the oracle (probe ``created_price``): ``created.price`` is the order's
        # price, else the close of its feed when the order is made; ``created.pricelimit`` is
        # ``plimit``, else that same price. pwb-toolbox sizes its fill-gap audit on it.
        cprice = price if price is not None else _close_now(data)
        self.created = OrderData(size=size, price=cprice, pricelimit=plimit if plimit is not None else cprice,
                                 remsize=size)
        if self.exectype in (Order.StopTrail, Order.StopTrailLimit):
            self._tw_start_trail(data, price, plimit, trailamount, trailpercent)
        self.executed = OrderData(remsize=size)
        self.info = dict(info or {})
        self.info.update(kwargs)
        self.comminfo = None
        self.broker = None
        self.parent = None
        self.transmit = True
        self.triggered = False
        self._check = True
        self._status_log = [Order.Created]

    # -- trailing stops ---------------------------------------------------------
    # Observed on the oracle as a black box (order prices, statuses and fills printed by
    # scratch probes; spec/02 "Trailing stops"): the stop starts a trail away from ``price``
    # (else ``plimit``, else the close), ``trailamount`` taking precedence over
    # ``trailpercent``; after a bar that does not touch it, it moves to a trail away from the
    # close when that is closer to the market, never back.
    def _tw_start_trail(self, data, price, plimit, trailamount, trailpercent):
        self.trailamount, self.trailpercent = trailamount, trailpercent
        ref = price if price is not None else plimit if plimit is not None else _close_now(data)
        self.price = self.created.price = self._tw_trail_from(ref)
        if self.exectype == Order.StopTrailLimit:
            self._tw_limit_offset = ref - (plimit if plimit is not None else ref)
            self.pricelimit = self.plimit = self.price - self._tw_limit_offset
            self.created.pricelimit = self.pricelimit
        else:
            self.created.pricelimit = plimit if plimit is not None else ref

    def _tw_trail_from(self, ref):
        if self.trailamount:
            trail = self.trailamount
        else:
            trail = ref * self.trailpercent if self.trailpercent else 0.0
        return ref + trail if self.isbuy() else ref - trail

    def _tw_trail(self, close):
        stop = self._tw_trail_from(close)
        if (stop < self.price) if self.isbuy() else (stop > self.price):
            self.price = self.created.price = stop
            if self.exectype == Order.StopTrailLimit:
                self.pricelimit = self.plimit = self.created.pricelimit = stop - self._tw_limit_offset

    # -- queries ----------------------------------------------------------------
    def isbuy(self) -> bool:
        return self.ordtype == Order.Buy

    def issell(self) -> bool:
        return self.ordtype == Order.Sell

    def alive(self) -> bool:
        return self.status in (Order.Created, Order.Submitted, Order.Accepted, Order.Partial)

    def getstatusname(self, status=None) -> str:
        return Order.Status[self.status if status is None else status]

    def getordername(self, exectype=None) -> str:
        return Order.ExecTypes[self.exectype if exectype is None else exectype]

    def addinfo(self, **kwargs):
        self.info.update(kwargs)

    def __repr__(self):
        side = "Buy" if self.isbuy() else "Sell"
        name = getattr(self.data, "_name", "?")
        return f"Order(ref={self.ref}, {side}, {name}, size={self.size}, {self.getordername()}, {self.getstatusname()})"

    # Observed on the oracle (probe ``order_identity``): the order a notification carries
    # is not the object ``buy``/``sell`` returned, yet the two compare equal -- orders are
    # equal when their references are, so ``order in self.pending`` and
    # ``self.pending.remove(order)`` inside ``notify_order`` find the placed order (corpus
    # ``option_implied_currency_risk_premia``). The oracle raises ``AttributeError`` when
    # the other side is not an order and refuses to hash one; here a non-order is simply
    # unequal and the hash follows the reference.
    def __eq__(self, other):
        if not isinstance(other, Order):
            return NotImplemented
        return self.ref == other.ref

    def __ne__(self, other):
        if not isinstance(other, Order):
            return NotImplemented
        return self.ref != other.ref

    def __hash__(self):
        return hash(self.ref)

    def _snapshot(self):
        """The order as it is now, for a notification: a shallow copy whose ``executed`` is
        frozen too, so a later fill does not show through (the clone semantics)."""
        clone = object.__new__(type(self))
        clone.__dict__ = self.__dict__.copy()
        clone.executed = self.executed._copy()
        return clone

    # -- transitions (broker only) ------------------------------------------------
    def _set(self, status):
        self.status = status
        self._status_log.append(status)

    def submit(self, broker=None):
        self.broker = broker
        self._set(Order.Submitted)

    def accept(self, broker=None):
        self._set(Order.Accepted)

    def cancel(self):
        self._set(Order.Canceled)

    def expire(self):
        self._set(Order.Expired)

    def margin(self):
        self._set(Order.Margin)

    def reject(self, broker=None):
        self._set(Order.Rejected)

    def completed(self):
        self._set(Order.Completed)

    def partial(self):
        self._set(Order.Partial)

    def execute(self, dt, size, price, closed, closedvalue, closedcomm, opened, openedvalue, openedcomm, margin, pnl):
        self.executed.add(dt, size, price, closed, opened, openedvalue + closedvalue, openedcomm + closedcomm, pnl)
        self.executed.margin = margin


class BuyOrder(Order):
    def __init__(self, *args, **kwargs):
        kwargs["ordtype"] = Order.Buy
        super().__init__(*args, **kwargs)


class SellOrder(Order):
    def __init__(self, *args, **kwargs):
        kwargs["ordtype"] = Order.Sell
        super().__init__(*args, **kwargs)
