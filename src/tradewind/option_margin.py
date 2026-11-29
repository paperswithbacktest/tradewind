"""Margin of short option positions (spec/14).

Read as a specification from the public strategy-based margin rules of the US options
exchanges (the Cboe margin manual: an uncovered short equity option needs 100 % of its
market value plus 20 % of the underlying's value less the amount it is out of the money,
never less than its value plus 10 % of the underlying -- of the strike for a put; 15 % and
10 % for a broad-based index) and from QuantConnect Lean's public documentation of option
buying power. The code and the names are Tradewind's own.

``OptionMargin`` is an opt-in buying-power model, installed on every contract of
``add_options(..., margin=OptionMargin())``. It keeps the cash rules of the default model
(premiums are paid and received in cash) and adds one condition: an order that opens or
adds to a short option position must leave the cash at least equal to the requirement of
every uncovered short option of the account, this one included. Buying, reducing and
closing never ask for margin. The requirement is posted from **cash only**, as the futures
margin (spec/09 § 10.4): long stock is collateral only as the cover of a short call.
"""

from __future__ import annotations

import math

from .models import BatchState, BuyingPowerCheck, CompatCashBuyingPower, FillProposal, order_fee
from .securities import Timestamp

#: (rate, floor) of the uncovered short option rule: equity and narrow-based index options
EQUITY = (0.20, 0.10)
#: broad-based index options (SPX, RUT, NDX, ...)
BROAD_INDEX = (0.15, 0.10)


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


def _last(feed, line: str = "close") -> float:
    if feed is None or not len(feed):
        return float("nan")
    return float(getattr(feed, line)[0])


class OptionMargin(CompatCashBuyingPower):
    """Buying power of an option contract with the margin of its short positions (spec/14).

    ``rates``: ``(rate, floor)`` of the rule, ``EQUITY`` (20 %, 10 %, default) or
    ``BROAD_INDEX`` (15 %, 10 %). A short call is **covered** by long shares of its
    underlying held in the account (``multiplier`` shares a contract) and needs no margin;
    the shares cover the calls in the order of the securities. An option whose underlying is
    a futures contract (spec/14 § 3) asks, per uncovered short contract, its market value
    plus the initial margin of the futures contracts it would deliver (a conservative
    bound: an exchange's portfolio margin of a far out-of-the-money option is lower).

    The check runs at the batch (phase 5, at the submission bar's close) and again at the
    fill (phase 6, at the fill price), after the default cash rule. There is no margin call
    on short options between orders: a requirement that grows with the market is not
    enforced until the next order on an option.
    """

    __slots__ = ("rate", "floor")

    def __init__(self, rates: tuple[float, float] = EQUITY, checksubmit: bool = True):
        super().__init__(checksubmit=checksubmit, shortcash=True)
        rate, floor = rates
        if not (0.0 <= floor <= rate <= 1.0):
            raise ValueError("rates are (rate, floor) with 0 <= floor <= rate <= 1")
        self.rate = float(rate)
        self.floor = float(floor)

    def __repr__(self):
        return f"OptionMargin(rates=({self.rate:g}, {self.floor:g}))"

    # -- the requirement ----------------------------------------------------------------------
    def per_contract(self, security, option_price: float | None = None) -> float:
        """Requirement of one uncovered short contract of ``security``, in money."""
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
        """Requirement of every uncovered short option of the account, with the positions of
        ``changes`` (``{security id: size}``) in place of the book's and an option priced at
        ``prices[security id]`` instead of its last close."""
        changes = changes or {}
        prices = prices or {}
        cover: dict[int, float] = {}
        total = 0.0
        pf = broker.portfolio
        for security in broker.securities:
            feed = security.feed
            if getattr(feed, "contract", None) is None or getattr(feed, "_tw_option_margin", None) is None:
                continue
            sid = security.id
            q = changes.get(sid)
            if q is None:
                q = float(pf.quantity[sid])
            if q >= 0 or security.is_delisted:
                continue
            short = -q
            under = getattr(feed, "_tw_underlying", None)
            if feed.contract.is_call and under is not None and getattr(under, "_tw_future", None) is None:
                uid = under.security.id
                if uid not in cover:
                    held = changes.get(uid)
                    cover[uid] = max(float(pf.quantity[uid]) if held is None else held, 0.0)
                m = security.properties.contract_multiplier
                covered = min(short, math.floor(cover[uid] / m + 1e-9))
                cover[uid] -= covered * m
                short -= covered
            if short > 0:
                total += short * self.per_contract(security, prices.get(sid))
        return total

    # -- the buying-power protocol --------------------------------------------------------------
    def check_order(self, security, order, check_price, state: BatchState) -> BuyingPowerCheck:
        pseudo = state.pseudo_positions
        before = dict(pseudo)
        result = super().check_order(security, order, check_price, state)
        if not result.accepted or check_price is None or not order._check:
            return result
        sid = security.id
        pos_size = before.get(sid)
        if pos_size is None:
            pos_size = security._broker.getposition(security.feed).size
        new_size = pos_size + order.size
        if new_size >= 0 or abs(new_size) <= abs(pos_size) and pos_size < 0:
            return result                   # nothing short is opened or added
        broker = security._broker
        need = self.requirement(broker, dict(pseudo), {sid: check_price})
        if state.running_cash - result.cash_consumed < need:
            # refused: the order consumes nothing and its position is not moved
            pseudo[sid] = pos_size
            return BuyingPowerCheck(False, 0.0, "short option margin not covered")
        return result

    def check_fill(self, security, order, fill: FillProposal, cash: float,
                   time: Timestamp = 0) -> FillProposal | None:
        allowed = super().check_fill(security, order, fill, cash, time)
        if allowed is None:
            return None
        broker = security._broker
        position = broker.getposition(security.feed)
        pos_size = position.size
        size, price = allowed.quantity, allowed.price
        new_size = pos_size + size
        if new_size >= 0 or abs(new_size) <= abs(pos_size) and pos_size < 0:
            return allowed
        fee = order_fee(security.models.fee, security, order, size, price, time)
        after = cash + self.cash_delta(order, price, pos_size, fee, position.price)
        if after >= self.requirement(broker, {security.id: new_size}, {security.id: price}):
            return allowed
        if pos_size > 0:                    # a reversal: its closing part only
            return FillProposal(-pos_size, price)
        return None

    def maintenance_margin(self, security, quantity, price) -> float:
        return abs(quantity) * self.per_contract(security, price) if quantity < 0 else 0.0

    def initial_margin(self, security, quantity, price) -> float:
        if quantity < 0:
            return abs(quantity) * self.per_contract(security, price)
        return super().initial_margin(security, quantity, price)


__all__ = ["BROAD_INDEX", "EQUITY", "OptionMargin", "short_option_requirement"]
