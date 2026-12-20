"""The strategy contract: what a corpus ``strategy.py`` inherits.

Parameters are consumed before ``__init__`` (``params.MetaParams``); the engine binds the
feeds, the broker and the environment before ``__init__`` too, so an ``__init__`` that
builds indicators from ``self.data`` works. Order helpers delegate to the broker.
"""

from __future__ import annotations

import datetime as _dt

import numpy as np

from .lines import DatetimeLine
from .order import Order
from .params import ParamsBase
from .timer import Timer


class _ClockLine(DatetimeLine):
    """``self.datetime`` of a strategy: the clock's slices run so far, not a feed's line.

    Observed on the oracle (probe ``strategy_clock``): it holds the time of every slice of
    the run's clock (the union of the feeds' dates), so it moves while ``data0`` has not
    listed yet; it is not preloaded -- ``date(1)`` raises ``IndexError`` -- and an ``ago``
    reaching before its first slice wraps like a Python list over the slices seen
    (``date(-1)`` on the first slice is that slice). ``len(self.datetime)`` and
    ``len(strategy)`` both count the slices.
    """

    __slots__ = ()

    def __getitem__(self, ago: int) -> float:
        idx = self._c.i
        n = idx + 1
        i = idx + ago
        if i >= n or i < -n:
            raise IndexError("array index out of range")
        i = i if i >= 0 else n + i
        try:
            return self._mv[i]
        except TypeError:        # an ``ago`` that is not a plain integer: numpy's rules
            return float(self._array[i])

    def buflen(self) -> int:
        return self._c.i + 1

    def get(self, ago: int = 0, size: int = 1) -> list:
        idx = self._c.i
        end = idx + ago + 1
        start = end - size
        if start < 0 or end > idx + 1:
            return []
        return self._array[start:end].tolist()


class _DNames(dict):
    """``self.dnames.SPY`` and ``self.dnames['SPY']`` both resolve a feed by name."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _Positions(dict):
    """``self.positions[data]``: a Position for every feed, empty when flat."""

    def __init__(self, broker, datas):
        super().__init__()
        self._broker = broker
        self._datas = datas

    def __getitem__(self, data):
        return self._broker.getposition(data)

    def items(self):
        return [(d, self._broker.getposition(d)) for d in self._datas]

    def values(self):
        return [self._broker.getposition(d) for d in self._datas]

    def keys(self):
        return list(self._datas)


class Strategy(ParamsBase):
    def _tw_before_init(self):
        # Filled by the engine right before this is called; defaults keep a bare
        # ``Strategy()`` constructible in tests.
        if not hasattr(self, "datas"):
            self._tw_bind(env=None, datas=[], broker=None)
        self._tw_orders = []
        self._tw_timers = []
        self._tw_minperiod = 1
        self._tw_indicators = []
        self._tw_nextstarted = False
        self._tw_last_step = -1           # -1 none yet, 0 prenext, 1 nextstart, 2 next
        self._tw_listed = False
        self._tw_warm = False
        self.analyzers = _Analyzers()
        self.stats = []

    def _tw_bind(self, env, datas, broker):
        self.engine = self.env = self.cerebro = env
        self.datas = list(datas)
        self.data = self.datas[0] if self.datas else None
        for i, d in enumerate(self.datas):
            setattr(self, f"data{i}", d)
            setattr(self, f"data_{i}", d)
        self.dnames = _DNames((d._name, d) for d in self.datas if d._name)
        self.broker = broker
        self.positions = _Positions(broker, self.datas) if broker is not None else {}
        self.datetime = _ClockLine(np.empty(0), "datetime", owner=self)

    def _tw_add_data(self, data):
        """A feed added during the run."""
        i = len(self.datas)
        self.datas.append(data)
        setattr(self, f"data{i}", data)
        setattr(self, f"data_{i}", data)
        if data._name:
            self.dnames[data._name] = data

    def _tw_start_clock(self, times):
        """The run's slice times, before the first slice (``Engine.run``)."""
        self.datetime = _ClockLine(np.asarray(times, dtype=np.float64), "datetime", owner=self)

    def _tw_tick(self, position: int):
        """Slice ``position`` of the clock has started (phase 2, with the feeds)."""
        self.datetime._c.i = position

    # -- introspection -------------------------------------------------------------------
    def __len__(self):
        # observed on the oracle: the slices of the clock run so far, whatever data0 holds
        return self.datetime._c.i + 1

    def getdatanames(self):
        return [d._name for d in self.datas]

    def getdatabyname(self, name):
        return self.dnames[name]

    @property
    def position(self):
        return self.getposition()

    @property
    def positionsbyname(self):
        """Every feed's position by the feed's name (observed on the oracle, probe
        ``position_by_name``: the live ``Position`` objects)."""
        return _DNames((d._name, self.getposition(d)) for d in self.datas)

    @property
    def positionbyname(self):
        """Observed on the oracle (probe ``position_by_name``): an attribute, not a method --
        the very ``Position`` object ``self.position`` returns (the first feed's), so
        calling it with a name, as corpus ``feasible_momentum_strategies…`` does, raises
        ``TypeError``. ``getpositionbyname(name)`` is the lookup by name."""
        return self.position

    def getposition(self, data=None, broker=None):
        data = self.data if data is None else data
        broker = self.broker if broker is None else broker
        return broker.getposition(data)

    def getpositionbyname(self, name=None, broker=None):
        data = self.data if name is None else self.dnames[name]
        return self.getposition(data, broker)

    def getpositions(self, broker=None):
        return (self.broker if broker is None else broker).positions

    def addminperiod(self, minperiod):
        """Accepted and ignored on a strategy. Observed on the oracle (probe
        ``strategy_minperiod``): ``addminperiod(n)`` / ``updateminperiod(n)`` called on a
        strategy, before or after its indicators are built, with ``n`` up to past the end
        of the data, leave the first ``next`` where the feeds and the indicators put it."""

    def updateminperiod(self, minperiod):
        """Accepted and ignored on a strategy (see ``addminperiod``)."""

    def getsizing(self, data=None, isbuy=True):
        return 1

    def getsizer(self):
        return None

    def setsizer(self, sizer):
        self._tw_sizer = sizer

    # -- lifecycle hooks -------------------------------------------------------------------
    def start(self):
        pass

    def prenext(self):
        pass

    def nextstart(self):
        self.next()

    def next(self):
        pass

    # cheat on open (``cheat_on_open=True``): called before the broker fills the bar
    def prenext_open(self):
        pass

    def nextstart_open(self):
        self.next_open()

    def next_open(self):
        pass

    def stop(self):
        pass

    def notify_order(self, order):
        pass

    def notify_trade(self, trade):
        pass

    def notify_cashvalue(self, cash, value):
        pass

    def notify_fund(self, cash, value, fundvalue, shares):
        pass

    def notify_timer(self, timer, when, *args, **kwargs):
        pass

    def notify_data(self, data, status, *args, **kwargs):
        pass

    def notify_store(self, msg, *args, **kwargs):
        pass

    # -- orders -------------------------------------------------------------------------------
    def buy(self, data=None, size=None, price=None, plimit=None, exectype=None, valid=None,
            tradeid=0, oco=None, trailamount=None, trailpercent=None, parent=None, transmit=True,
            **kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        size = self.getsizing(data, isbuy=True) if size is None else size
        if not size:
            return None
        order = self.broker.buy(self, data, size=abs(size), price=price, plimit=plimit, exectype=exectype,
                                valid=valid, tradeid=tradeid, oco=oco, trailamount=trailamount,
                                trailpercent=trailpercent, **kwargs)
        self._tw_orders.append(order)
        return order

    def sell(self, data=None, size=None, price=None, plimit=None, exectype=None, valid=None,
             tradeid=0, oco=None, trailamount=None, trailpercent=None, parent=None, transmit=True,
             **kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        size = self.getsizing(data, isbuy=False) if size is None else size
        if not size:
            return None
        order = self.broker.sell(self, data, size=abs(size), price=price, plimit=plimit, exectype=exectype,
                                 valid=valid, tradeid=tradeid, oco=oco, trailamount=trailamount,
                                 trailpercent=trailpercent, **kwargs)
        self._tw_orders.append(order)
        return order

    def exercise(self, data=None, size=None):
        """Exercise a long American option at this bar's close (``broker.exercise``)."""
        return self.broker.exercise(self.data if data is None else self._tw_resolve(data), size)

    def buy_bracket(self, data=None, size=None, price=None, plimit=None, exectype=Order.Limit, valid=None,
                    tradeid=0, trailamount=None, trailpercent=None, oargs=None, stopprice=None,
                    stopexec=Order.Stop, stopargs=None, limitprice=None, limitexec=Order.Limit,
                    limitargs=None, **kwargs):
        """An entry with a protective stop and a take-profit limit on the other side: the
        list ``[entry, stop, limit]`` (spec/02, "Bracket orders")."""
        return self._tw_bracket(True, data, size, price, plimit, exectype, valid, tradeid, oargs, stopprice,
                                stopexec, stopargs, limitprice, limitexec, limitargs, kwargs)

    def sell_bracket(self, data=None, size=None, price=None, plimit=None, exectype=Order.Limit, valid=None,
                     tradeid=0, trailamount=None, trailpercent=None, oargs=None, stopprice=None,
                     stopexec=Order.Stop, stopargs=None, limitprice=None, limitexec=Order.Limit,
                     limitargs=None, **kwargs):
        """The short counterpart of ``buy_bracket``: a sell entry, a buy stop above, a buy
        limit below."""
        return self._tw_bracket(False, data, size, price, plimit, exectype, valid, tradeid, oargs, stopprice,
                                stopexec, stopargs, limitprice, limitexec, limitargs, kwargs)

    def _tw_bracket(self, long, data, size, price, plimit, exectype, valid, tradeid, oargs, stopprice,
                    stopexec, stopargs, limitprice, limitexec, limitargs, kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        size = self.getsizing(data, isbuy=long) if size is None else size
        if not size:
            return []
        enter, leave = (self.broker.buy, self.broker.sell) if long else (self.broker.sell, self.broker.buy)
        legs = [enter(self, data, size=abs(size), price=price, plimit=plimit, exectype=exectype, valid=valid,
                      tradeid=tradeid, **{**kwargs, **(oargs or {})})]
        if stopexec is not None:
            legs.append(leave(self, data, size=abs(size), price=stopprice, exectype=stopexec, tradeid=tradeid,
                              **{**kwargs, **(stopargs or {})}))
        if limitexec is not None:
            legs.append(leave(self, data, size=abs(size), price=limitprice, exectype=limitexec,
                              tradeid=tradeid, **{**kwargs, **(limitargs or {})}))
        self.broker._tw_link_bracket(legs)
        self._tw_orders.extend(legs)
        return legs

    def close(self, data=None, size=None, **kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        possize = self.getposition(data).size
        size = abs(size if size is not None else possize)
        if not possize or not size:
            return None
        size = min(size, abs(possize))
        if possize > 0:
            return self.sell(data=data, size=size, **kwargs)
        return self.buy(data=data, size=size, **kwargs)

    def cancel(self, order):
        return self.broker.cancel(order)

    def order_target_size(self, data=None, target=0, **kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        possize = self.getposition(data).size
        if target > possize:
            return self.buy(data=data, size=target - possize, **kwargs)
        if target < possize:
            return self.sell(data=data, size=possize - target, **kwargs)
        return None

    def order_target_value(self, data=None, target=0.0, price=None, **kwargs):
        """Size the *difference* between the target value and the position's value.

        Observed on the oracle: the integer truncation applies to the value gap, not to
        the target size -- truncating the target and subtracting the position overshoots
        by one share whenever the fractional parts straddle an integer.
        """
        data = self.data if data is None else self._tw_resolve(data)
        if price is not None:
            # observed on the oracle (probe ``orders``): a price given here sizes the order
            # and is the order's price too (the limit of ``exectype=Order.Limit``)
            kwargs["price"] = price
        price = data.close[0] if price is None else price
        possize = self.getposition(data).size
        if not target and possize:
            return self.close(data=data, size=possize, **kwargs)
        # the position's value through the broker, as the oracle does, **flat or not**:
        # that read lands any pending ``add_cash`` on the spot (``BackBroker.get_value``),
        # so a buy placed after a same-bar withdrawal is checked at its fill against the
        # reduced cash (probe ``add_cash_flat``; corpus ``investing_in_the_s_p_index…``,
        # 2023-02-02: a monthly fee withdrawn before a re-entry turns it into Margin)
        value = self.broker.get_value(datas=[data])
        # the security's buying-power model turns the value gap into a size (the oracle's:
        # the scheme's ``getsize`` on the gap, toward zero)
        security = self.broker.register(data)
        size = security.models.buying_power.quantity_for_target_value(security, target, value, price)
        # the side is the gap's: a negative price (crude oil, April 2020) gives a negative
        # size whose magnitude is still the order's, as in the oracle
        if target > value:
            return self.buy(data=data, size=abs(size), **kwargs) if size else None
        if target < value:
            return self.sell(data=data, size=abs(size), **kwargs) if size else None
        return None

    def order_target_percent(self, data=None, target=0.0, **kwargs):
        data = self.data if data is None else self._tw_resolve(data)
        possize = self.getposition(data).size
        target *= self.broker.getvalue()
        if not target and possize:
            return self.close(data=data, size=possize, **kwargs)
        return self.order_target_value(data=data, target=target, **kwargs)

    def _tw_resolve(self, data):
        if isinstance(data, str):
            return self.dnames[data]
        return data

    # -- timers ---------------------------------------------------------------------------------
    def add_timer(self, when=Timer.SESSION_START, offset=None, repeat=None, weekdays=(), weekcarry=False,
                  monthdays=(), monthcarry=True, allow=None, tzdata=None, cheat=False, *args, **kwargs):
        import datetime as _dt

        timer = Timer(len(self._tw_timers), self, False, when, offset or _dt.timedelta(),
                      repeat or _dt.timedelta(), weekdays, weekcarry, monthdays, monthcarry,
                      allow, tzdata, cheat, *args, **kwargs)
        self._tw_timers.append(timer)
        return timer

    # -- engine-side stepping ---------------------------------------------------------------------
    def _tw_check_timers(self, date, when):
        for timer in self._tw_timers:
            if timer.when == when and timer.check(date):
                # observed on the oracle (probe ``timer_corpus``): ``when`` is a datetime
                # (midnight of the bar's date on daily bars), not a date
                self.notify_timer(timer, _dt.datetime.combine(date, _dt.time()), *timer.args, **timer.kwargs)

    def _tw_check_timers_at(self, clock, s, end: bool):
        """Timers in the place's time under an ``ExchangeClock`` (phase 11, or 15 with
        ``end``); ``when`` handed to ``notify_timer`` is the slice's wall-clock time."""
        local = None
        for timer in self._tw_timers:
            if timer.fires_end() == end and timer.check_at(clock, s.position, int(s.time)):
                if local is None:
                    local = clock.local_time(s.position)
                self.notify_timer(timer, local, *timer.args, **timer.kwargs)

    def _tw_ready(self) -> bool:
        """``next`` runs once **every feed has delivered a bar** and **every indicator has
        reached its own min period on its own input**. Observed on the oracle (probes
        ``line_edges``, ``strategy_clock``): a feed listing 30 bars after the others holds
        the strategy in ``prenext`` for those 30 bars, and an SMA(5) on that late feed for
        4 more, while an SMA(5) on a feed that listed early adds nothing -- the warm-up is
        counted on each indicator's clock, not on ``data0``'s nor on the strategy's."""
        if self._tw_warm:
            return True
        # a feed's length never shrinks during a run: once all have listed, they stay so
        if not self._tw_listed:
            # a feed flagged ``_tw_gate = False`` (an option contract, which lists when it
            # first trades) does not hold the strategy back
            self._tw_listed = all(len(d) > 0 for d in self.datas if getattr(d, "_tw_gate", True))
            if not self._tw_listed:
                return False
        for ind in self._tw_indicators:
            clock = ind._tw_clock
            if clock is not None and len(clock) < ind._tw_minperiod:
                return False
        self._tw_warm = True
        return True

    def _tw_step(self):
        """prenext / nextstart / next by the clock feed's length against the min period."""
        if not self._tw_ready():
            self._tw_last_step = 0
            self.prenext()
        elif not self._tw_nextstarted:
            self._tw_nextstarted = True
            self._tw_last_step = 1
            self.nextstart()
        else:
            self._tw_last_step = 2
            self.next()

    def _tw_step_open(self):
        """The cheat-on-open hook of a slice: the one matching the previous step (observed
        on the oracle, probe ``next_open2``: ``prenext_open`` on the first slice and while
        the previous step was ``prenext``, ``nextstart_open`` once after ``nextstart``,
        ``next_open`` after)."""
        last = self._tw_last_step
        if last == 2:
            self.next_open()
        elif last == 1:
            self.nextstart_open()
        else:
            self.prenext_open()

    def _tw_notify(self, order_or_trade):
        if isinstance(order_or_trade, Order):
            self.notify_order(order_or_trade)
            for analyzer in self.analyzers:
                analyzer.notify_order(order_or_trade)
        else:
            self.notify_trade(order_or_trade)
            for analyzer in self.analyzers:
                analyzer.notify_trade(order_or_trade)


class _Analyzers(list):
    """``self.analyzers.<name>`` and iteration over the list."""

    def __getattr__(self, name):
        for item in self:
            if getattr(item, "_name", None) == name:
                return item
        raise AttributeError(name)

    def getbyname(self, name):
        return getattr(self, name)
