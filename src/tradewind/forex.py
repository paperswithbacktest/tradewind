"""Forex and crypto perpetuals: margin on the notional, financing and funding.

A currency pair or a perpetual is traded like any security (the notional passes through the
cash, so the portfolio value is unchanged by a fill); what makes it forex is added by the
broker's opt-in setters:

* ``set_forex`` -- ``ForexMargin`` (buy on margin, up to ``leverage`` times the equity),
  lot sizes, the maintenance margin call, and the carry;
* ``set_financing`` -- an annual rate earned or paid on a position's notional for the
  calendar days it is held (the carry, a rollover markup, a lending fee);
* ``set_funding`` -- the funding payments of a perpetual, at their own timestamps.
"""

from __future__ import annotations

import bisect

import numpy as np
import pandas as pd

from .margin import as_rate_input
from .realistic import MarginAccount, _book

_NS_PER_DAY = 86_400_000_000_000


class ForexMargin(MarginAccount):
    """``MarginAccount`` for an account that also holds cash-paid positions: each position
    uses the initial margin of its own security's model, a security without a margin model
    its full value. Buying power is read again at each fill."""

    __slots__ = ()

    def _remaining(self, broker) -> float:
        cash, unsettled, ids, values = _book(broker)
        used = 0.0
        for sid, value in zip(ids.tolist(), values.tolist()):
            model = broker.securities[sid].models.buying_power
            rate = 1.0
            if isinstance(model, MarginAccount):
                rate = model.initial if value > 0 else model.short_initial
            used += rate * abs(value)
        left = cash + unsettled + float(values.sum()) - used
        return left - unsettled if self.settled_cash_only else left

    def _left_at_fill(self, broker) -> float:
        return self._remaining(broker)

    def _spend(self, broker, amount) -> None:
        pass


class Financing:
    """``quantity x price x multiplier x rate x days / day_count`` at each new date, on the
    position held since the previous one, at its last close and the previous date's rate.
    ``long`` is what a long position earns (negative: pays), ``short`` what a short one
    earns. ``total``: the amount credited so far, in the quote currency."""

    def __init__(self, long, short=None, day_count: int = 365):
        self.long = as_rate_input(long)
        if short is None:
            rate = self.long
            self.short = lambda ns: -rate(ns)
        else:
            self.short = as_rate_input(short)
        self.day_count = day_count
        self.total = 0.0

    def flow(self, prev: int, now: int, quantity: float, notional: float) -> float:
        days = now // _NS_PER_DAY - prev // _NS_PER_DAY
        if days <= 0:
            return 0.0
        rate = self.long(prev) if quantity > 0 else self.short(prev)
        amount = notional * rate * days / self.day_count
        self.total += amount
        return amount


class Funding:
    """Perpetual funding payments: at each payment time ``t`` with ``previous bar < t <=
    this bar``, a long pays ``quantity x price x multiplier x rate(t)`` (a negative rate pays
    the long) and a short receives it. ``rates``: a pandas Series or mapping
    ``{timestamp: rate of that payment}``. The price is the close of the previous bar.
    ``total``: the amount credited so far, in the quote currency."""

    def __init__(self, rates):
        pairs = sorted((_ns(t), float(r)) for t, r in rates.items() if np.isfinite(float(r)))
        self.times = [t for t, _ in pairs]
        self.rates = [r for _, r in pairs]
        self.total = 0.0

    def flow(self, prev: int, now: int, quantity: float, notional: float) -> float:
        lo, hi = bisect.bisect_right(self.times, prev), bisect.bisect_right(self.times, now)
        if lo == hi:
            return 0.0
        amount = -notional * sum(self.rates[lo:hi]) * (1.0 if quantity > 0 else -1.0)
        self.total += amount
        return amount


def _ns(when) -> int:
    stamp = pd.Timestamp(when)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("UTC").tz_localize(None)
    return int(stamp.as_unit("ns").value)


__all__ = ["Financing", "ForexMargin", "Funding"]
