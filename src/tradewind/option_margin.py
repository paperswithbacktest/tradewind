"""Margin of short options: the requirement, spreads and covers, the daily margin call
(spec/14).

Read as a specification from the public strategy-based margin rules of the US options
exchanges (the Cboe margin manual): an uncovered short equity option needs 100 % of its
market value plus 20 % of the underlying's value less the amount it is out of the money,
never less than its value plus 10 % of the underlying -- of the strike for a put; 15 % and
10 % for a broad-based index. A short option paired with a long option of the same
underlying, type and multiplier expiring no earlier (a vertical, calendar or diagonal
spread) needs its maximum loss only, the strike difference when it runs against the
holder, nothing otherwise; the long option is paid in full. A short call covered by long
shares, a short put covered by short shares, need nothing. Also read: QuantConnect Lean's
public documentation of option buying power. The code and the names are Tradewind's own.

``OptionMargin`` is an opt-in buying-power model, installed on every contract of
``add_options(..., margin=OptionMargin())``. It keeps the cash rules of the default model
(premiums are paid and received in cash) and adds one condition: an order that opens or
adds to a short option position must leave the cash at least equal to the requirement of
the account's short options. After every mark, ``OptionMarginBook`` (``broker.option_margin``)
checks that requirement again and, by default, buys back the uncovered short options pro
rata when the cash falls under it. The requirement is posted from **cash only**, as the
futures margin (spec/09 § 10.4).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import BatchState, BuyingPowerCheck, CompatCashBuyingPower, FillProposal, order_fee
from .securities import Timestamp

#: (rate, floor) of the uncovered short option rule: equity and narrow-based index options
EQUITY = (0.20, 0.10)
#: broad-based index options (SPX, RUT, NDX, ...)
BROAD_INDEX = (0.15, 0.10)

LIQUIDATE, RECORD = "liquidate", "record"


def short_option_requirement(right: str, strike: float, option_price: float, spot: float,
                             rate: float = EQUITY[0], floor: float = EQUITY[1]) -> float:
    """Requirement per share of one uncovered short option: its market value plus
    ``max(rate x spot - out-of-the-money amount, floor x base)``, base being the spot for a
    call and the strike for a put. A spot that is not known (no bar yet) leaves the
    market value alone."""
    value = abs(option_price) if not math.isnan(option_price) else 0.0
    if math.isnan(spot):
        return value
    if right == "call":
        otm = max(strike - spot, 0.0)
        base = spot
    else:
        otm = max(spot - strike, 0.0)
        base = strike
    return value + max(rate * spot - otm, floor * base)


def spread_requirement(right: str, short_strike: float, long_strike: float) -> float:
    """Requirement per share of a short option paired with a long one of the same type
    expiring no earlier: the strike difference when it is a loss for the holder (a call
    bought at a higher strike, a put bought at a lower one), nothing otherwise."""
    if right == "call":
        return max(long_strike - short_strike, 0.0)
    return max(short_strike - long_strike, 0.0)


def _last(feed, line: str = "close") -> float:
    if feed is None or not len(feed):
        return float("nan")
    return float(getattr(feed, line)[0])


def _is_margined(feed) -> bool:
    return getattr(feed, "contract", None) is not None and getattr(feed, "_tw_option_margin", None) is not None


@dataclass(slots=True)
class ShortLine:
    """What one option security adds to the requirement: ``naked`` contracts (neither
    covered nor paired) and their ``amount``, the ``paired`` contracts and their
    ``spread`` amount, the ``covered`` contracts."""

    security: object
    quantity: float
    naked: float = 0.0
    amount: float = 0.0
    paired: float = 0.0
    spread: float = 0.0
    covered: float = 0.0


def account_requirement(broker, changes: dict | None = None,
                        prices: dict | None = None) -> tuple[float, list[ShortLine]]:
    """Requirement of every short option of the account carrying a margin model, with the
    positions of ``changes`` (``{security id: size}``) in place of the book's and an option
    priced at ``prices[security id]`` instead of its last close. Returns the total and one
    ``ShortLine`` per short position.

    Order of the offsets: covers by the underlying first (long shares for calls, short
    shares for puts, ``multiplier`` shares a contract, in the order of the securities), then
    spreads: each remaining short, the dearest per contract first, is paired with the long
    of its underlying, type and multiplier expiring no earlier whose pair costs least,
    as long as a pair costs less than the naked contract."""
    changes = changes or {}
    prices = prices or {}
    pf = broker.portfolio

    def qty(sid):
        q = changes.get(sid)
        return float(pf.quantity[sid]) if q is None else float(q)

    shorts: list[ShortLine] = []
    longs: dict[tuple, list] = {}
    for security in broker.securities:
        feed = security.feed
        if not _is_margined(feed) or security.is_delisted:
            continue
        q = qty(security.id)
        if not q:
            continue
        under = getattr(feed, "_tw_underlying", None)
        key = (id(under), feed.contract.right, security.properties.contract_multiplier)
        if q > 0:
            longs.setdefault(key, []).append([security, q])
        else:
            shorts.append(ShortLine(security, q, naked=-q))
    if not shorts:
        return 0.0, []
    # covers by the underlying (shares, not futures)
    cover: dict[int, float] = {}
    for line in shorts:
        feed = line.security.feed
        under = getattr(feed, "_tw_underlying", None)
        if under is None or getattr(under, "_tw_future", None) is not None:
            continue
        uid = under.security.id
        if uid not in cover:
            cover[uid] = qty(uid)
        m = line.security.properties.contract_multiplier
        held = cover[uid]
        avail = held if feed.contract.is_call else -held
        n = min(line.naked, math.floor(max(avail, 0.0) / m + 1e-9))
        if n > 0:
            line.covered = n
            line.naked -= n
            cover[uid] = held - n * m if feed.contract.is_call else held + n * m
    # naked requirement per contract, then spreads, dearest first
    per = {id(line): line.security.feed._tw_option_margin.per_contract(
        line.security, prices.get(line.security.id)) for line in shorts}
    for line in sorted(shorts, key=lambda x: -per[id(x)]):
        feed = line.security.feed
        c = feed.contract
        m = line.security.properties.contract_multiplier
        pool = longs.get((id(getattr(feed, "_tw_underlying", None)), c.right, m), ())
        while line.naked > 0:
            best = None
            for entry in pool:
                lc = entry[0].feed.contract
                if entry[1] <= 0 or lc.expiry < c.expiry:
                    continue
                cost = spread_requirement(c.right, c.strike, lc.strike) * m
                if best is None or cost < best[0]:
                    best = (cost, entry)
            if best is None or best[0] >= per[id(line)]:
                break
            cost, entry = best
            n = min(line.naked, entry[1])
            entry[1] -= n
            line.naked -= n
            line.paired += n
            line.spread += n * cost
    total = 0.0
    for line in shorts:
        line.amount = line.naked * per[id(line)]
        total += line.amount + line.spread
    return total, shorts


class OptionMargin(CompatCashBuyingPower):
    """Buying power of an option contract with the margin of its short positions (spec/14).

    ``rates``: ``(rate, floor)`` of the rule, ``EQUITY`` (20 %, 10 %, default) or
    ``BROAD_INDEX`` (15 %, 10 %). Offsets (``account_requirement``): covers by the
    underlying's shares, then spreads with long options of the same underlying expiring no
    earlier. An option whose underlying is a futures contract (spec/14 § 3) asks, per naked
    short contract, its market value plus the initial margin of the futures contracts it
    would deliver (a conservative bound).

    The check runs at the batch (phase 5, at the submission bar's close) and again at the
    fill (phase 6, at the fill price), after the default cash rule; the orders of an
    ``option_spread`` are checked together, all or none. ``on_margin_call``: what the
    daily check does when the cash falls under the requirement (``"liquidate"``, default:
    buy back the naked short options pro rata; ``"record"``: record the call only).
    """

    __slots__ = ("floor", "on_margin_call", "rate")

    def __init__(self, rates: tuple[float, float] = EQUITY, checksubmit: bool = True,
                 on_margin_call: str = LIQUIDATE):
        super().__init__(checksubmit=checksubmit, shortcash=True)
        rate, floor = rates
        if not (0.0 <= floor <= rate <= 1.0):
            raise ValueError("rates are (rate, floor) with 0 <= floor <= rate <= 1")
        if on_margin_call not in (LIQUIDATE, RECORD):
            raise ValueError("on_margin_call is 'liquidate' or 'record'")
        self.rate = float(rate)
        self.floor = float(floor)
        self.on_margin_call = on_margin_call

    def __repr__(self):
        return f"OptionMargin(rates=({self.rate:g}, {self.floor:g}), on_margin_call={self.on_margin_call!r})"

    # -- the requirement ----------------------------------------------------------------------
    def per_contract(self, security, option_price: float | None = None) -> float:
        """Requirement of one naked short contract of ``security``, in money."""
        feed = security.feed
        contract = feed.contract
        m = security.properties.contract_multiplier
        price = _last(feed) if option_price is None else float(option_price)
        under = getattr(feed, "_tw_underlying", None)
        future = getattr(under, "_tw_future", None) if under is not None else None
        if future is not None:
            value = 0.0 if math.isnan(price) else abs(price) * m
            return value + future.margin("initial") * m / future.multiplier
        return m * short_option_requirement(contract.right, contract.strike, price, _last(under),
                                            self.rate, self.floor)

    def requirement(self, broker, changes: dict | None = None, prices: dict | None = None) -> float:
        """The account's requirement (``account_requirement``), total only."""
        return account_requirement(broker, changes, prices)[0]

    # -- the buying-power protocol --------------------------------------------------------------
    @staticmethod
    def _opens_short(pos_size: float, size: float) -> bool:
        new = pos_size + size
        return new < 0 and not (pos_size < 0 and abs(new) <= abs(pos_size))

    def check_order(self, security, order, check_price, state: BatchState) -> BuyingPowerCheck:
        group = getattr(order, "_tw_spread", None)
        if isinstance(group, OptionSpread):
            return self._check_group(security, order, group, check_price, state)
        pseudo = state.pseudo_positions
        before = dict(pseudo)
        result = super().check_order(security, order, check_price, state)
        if not result.accepted or check_price is None or not order._check:
            return result
        sid = security.id
        pos_size = before.get(sid)
        if pos_size is None:
            pos_size = security._broker.getposition(security.feed).size
        if not self._opens_short(pos_size, order.size):
            return result
        need = self.requirement(security._broker, dict(pseudo), {sid: check_price})
        if state.running_cash - result.cash_consumed < need:
            # refused: the order consumes nothing and its position is not moved
            pseudo[sid] = pos_size
            return BuyingPowerCheck(False, 0.0, "short option margin not covered")
        return result

    def _check_group(self, security, order, group, check_price, state) -> BuyingPowerCheck:
        """Phase 5 for a leg of an ``option_spread``: the first leg checked decides for
        every leg, on their premiums, fees and the requirement after all of them; a refused
        group consumes nothing."""
        broker = security._broker
        pseudo = state.pseudo_positions

        def pos(o):
            sid = o.data.security.id
            p = pseudo.get(sid)
            return p if p is not None else broker.getposition(o.data).size

        if group.accepted is None:
            flow = 0.0
            changes = dict(pseudo)
            prices = {}
            opens = False
            for o in group.orders:
                sec = o.data.security
                price = check_price if o is order else broker._check_price(o, o.data)
                if price is None:
                    continue
                p = changes.get(sec.id)
                if p is None:
                    p = broker.getposition(o.data).size
                fee = order_fee(sec.models.fee, sec, o, o.size, price, state.time)
                flow += self.cash_delta(o, price, p, fee, broker.getposition(o.data).price)
                opens = opens or self._opens_short(p, o.size)
                changes[sec.id] = p + o.size
                prices[sec.id] = price
            ok = state.running_cash + flow >= 0
            if ok and opens and order._check:
                ok = state.running_cash + flow >= self.requirement(broker, changes, prices)
            group.accepted = ok
        if not group.accepted:
            return BuyingPowerCheck(False, 0.0, "option spread: cash or margin of the legs not covered")
        if check_price is None:
            return BuyingPowerCheck(True, 0.0)
        p = pos(order)
        fee = order_fee(security.models.fee, security, order, order.size, check_price, state.time)
        delta = self.cash_delta(order, check_price, p, fee, broker.getposition(security.feed).price)
        pseudo[security.id] = p + order.size
        return BuyingPowerCheck(True, -delta)

    def check_fill(self, security, order, fill: FillProposal, cash: float,
                   time: Timestamp = 0) -> FillProposal | None:
        group = getattr(order, "_tw_spread", None)
        if isinstance(group, OptionSpread):
            return self._fill_group(security, order, group, fill, cash, time)
        allowed = super().check_fill(security, order, fill, cash, time)
        if allowed is None:
            return None
        broker = security._broker
        position = broker.getposition(security.feed)
        pos_size = position.size
        size, price = allowed.quantity, allowed.price
        if not self._opens_short(pos_size, size):
            return allowed
        fee = order_fee(security.models.fee, security, order, size, price, time)
        after = cash + self.cash_delta(order, price, pos_size, fee, position.price)
        if after >= self.requirement(broker, {security.id: pos_size + size}, {security.id: price}):
            return allowed
        if pos_size > 0:                    # a reversal: its closing part only
            return FillProposal(-pos_size, price)
        return None

    def _fill_group(self, security, order, group, fill, cash, time) -> FillProposal | None:
        """Phase 6 for a leg of an ``option_spread``: the first leg to fill checks every leg
        still to fill, at this bar's open, against the cash; the others follow."""
        if group.filled is None:
            broker = security._broker
            flow = 0.0
            changes, prices = {}, {}
            opens = False
            for o in group.orders:
                if not o.alive():
                    continue
                sec = o.data.security
                price = fill.price if o is order else _last(o.data, "open")
                if math.isnan(price):
                    continue
                position = broker.getposition(o.data)
                fee = order_fee(sec.models.fee, sec, o, o.size, price, time)
                flow += self.cash_delta(o, price, position.size, fee, position.price)
                opens = opens or self._opens_short(position.size, o.size)
                changes[sec.id] = position.size + o.size
                prices[sec.id] = price
            ok = cash + flow >= 0
            if ok and opens:
                ok = cash + flow >= self.requirement(broker, changes, prices)
            group.filled = ok
        return fill if group.filled else None

    def maintenance_margin(self, security, quantity, price) -> float:
        return abs(quantity) * self.per_contract(security, price) if quantity < 0 else 0.0

    def initial_margin(self, security, quantity, price) -> float:
        if quantity < 0:
            return abs(quantity) * self.per_contract(security, price)
        return super().initial_margin(security, quantity, price)


# -- spreads placed as one group -----------------------------------------------------------------


@dataclass(eq=False)
class OptionSpread:
    """Orders on several option contracts placed as one all-or-none group (spec/14 § 2.2):
    a vertical, calendar or diagonal spread, a straddle, an iron condor. ``legs`` are
    ``(feed, signed size)`` in placement order. At acceptance (phase 5) the first leg
    checked asks the premiums, fees and the requirement after **every** leg, the spread
    offsets included; when they are not covered every leg is refused (Margin). At the fill
    (phase 6) the first leg to fill checks the group again at the fill prices; refused, no
    leg fills."""

    legs: tuple
    orders: tuple = ()
    accepted: bool | None = None
    filled: bool | None = None

    @property
    def legged(self) -> bool:
        done = [o.status == o.Completed for o in self.orders]
        return any(done) and not all(done)


def option_spread(strategy, legs) -> OptionSpread:
    """Place ``legs`` -- ``[(option feed, signed contracts), ...]`` -- as one all-or-none
    group of market orders filled at the next open. Every leg must be an option added with
    ``margin=`` (an ``OptionMargin``): a buy-write's shares are bought on their own."""
    legs = tuple((feed, float(size)) for feed, size in legs)
    if len(legs) < 2:
        raise ValueError("a spread has two legs or more")
    if len({id(f) for f, _ in legs}) != len(legs):
        raise ValueError("a spread names each contract once")
    for feed, size in legs:
        if not _is_margined(feed):
            raise ValueError(f"{getattr(feed, '_name', feed)!r}: not an option added with margin=")
        if not size:
            raise ValueError("a leg of 0 contracts")
    group = OptionSpread(legs)
    placed = []
    for feed, size in legs:
        order = strategy.buy(data=feed, size=size) if size > 0 else strategy.sell(data=feed, size=-size)
        if order is not None:
            order._tw_spread = group
            placed.append(order)
    group.orders = tuple(placed)
    return group


# -- the daily check ------------------------------------------------------------------------------


@dataclass(slots=True)
class OptionMarginCall:
    """Cash under the requirement of the account's short options after a mark.
    ``deficit`` = requirement - cash; ``orders`` the buy-backs placed (``"liquidate"``)."""

    time: Timestamp
    cash: float
    requirement: float
    deficit: float
    orders: list = field(default_factory=list)


class OptionMarginBook:
    """The broker's daily check of the short options' margin (``broker.option_margin``,
    created with the first option feed carrying a margin model). At phase 9 of every slice,
    after the mark, the requirement is computed again (``account_requirement``, at the last
    closes). When the cash is below it, an ``OptionMarginCall`` is recorded and, with the
    policy ``"liquidate"`` (the ``on_margin_call`` of the first margin model seen), every
    naked short option is bought back pro rata, by market orders flagged ``margin_call``
    filled at the next open, so that the requirement of what remains fits in the cash; no
    new call while they are open. Paired and covered contracts are not cut. When a
    profile's own margin-call model is set, the call is recorded only."""

    def __init__(self, on_margin_call: str = LIQUIDATE):
        if on_margin_call not in (LIQUIDATE, RECORD):
            raise ValueError("on_margin_call is 'liquidate' or 'record'")
        self.on_margin_call = on_margin_call
        self.margin_calls: list[OptionMarginCall] = []
        self._open_call: list = []

    def check(self, broker, s) -> None:
        if any(o.alive() for o in self._open_call):
            return
        self._open_call = []
        total, lines = account_requirement(broker)
        cash = broker.cash
        if total <= 0 or cash >= total:
            return
        call = OptionMarginCall(s.time if s is not None else broker._now, cash, total, total - cash)
        self.margin_calls.append(call)
        if self.on_margin_call != LIQUIDATE or broker.margin_call_model is not None:
            return
        naked = [line for line in lines if line.naked > 0]
        value = 0.0
        for line in naked:
            sec = line.security
            price = _last(sec.feed)
            if not math.isnan(price):
                value += line.naked * abs(price) * sec.properties.contract_multiplier
        freed = sum(line.amount for line in naked) - value
        f = 1.0 if freed <= 0 else min(1.0, (total - cash) / freed)
        for line in naked:
            cut = min(line.naked, math.ceil(line.naked * f - 1e-9))
            if cut <= 0:
                continue
            order = broker.buy(None, line.security.feed, cut, margin_call=True, _checksubmit=False)
            call.orders.append(order)
            self._open_call.append(order)


__all__ = [
    "BROAD_INDEX", "EQUITY", "LIQUIDATE", "RECORD", "OptionMargin", "OptionMarginBook", "OptionMarginCall",
    "OptionSpread", "ShortLine", "account_requirement", "option_spread", "short_option_requirement",
    "spread_requirement",
]
