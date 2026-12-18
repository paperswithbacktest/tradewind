"""Property tests (hypothesis, skipped when it is not installed) of Kraken's pure functions: the volume cut to the
lot, the price on the tick in the prudent direction, the order fields, the client order id, the fractional sizing."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given
from hypothesis import strategies as st

from tradewind.comminfo import CommInfoBase  # noqa: F401
from tradewind.live.kraken import FractionalCommInfo, PairInfo, cl_ord_id, order_fields
from tradewind.live.messages import OrderRequest

NO_EXPONENT = re.compile(r"^\d+(\.\d+)?$")
pairs = st.builds(PairInfo, st.just("XXBTZUSD"), st.just("XBTUSD"), st.just("XBT/USD"), st.just("XXBT"), st.just("ZUSD"),
                  st.integers(0, 8), st.integers(0, 6), st.just(5), st.sampled_from([0.0001, 0.002, 1.0]),
                  st.sampled_from([0.0, 0.5, 5.0]), st.sampled_from([0.0, 0.1, 0.01, 0.5, 1.0, 0.00001]))
qty = st.floats(min_value=1e-9, max_value=1e7, allow_nan=False, allow_infinity=False)
price = st.floats(min_value=1e-5, max_value=1e7, allow_nan=False, allow_infinity=False)


@given(qty, st.booleans(), pairs)
def test_volume_is_cut_toward_zero_to_the_lot_and_never_up(q, sell, pair):
    signed = -q if sell else q
    v = pair.round_volume(signed)
    exact = Decimal(repr(q))
    noise = exact * Decimal("1e-11")
    assert (v < 0) == (sell and v != 0)
    assert Decimal(repr(abs(v))) <= exact + noise
    assert exact - Decimal(repr(abs(v))) < Decimal(1).scaleb(-pair.lot_decimals) + noise
    text = pair.fmt_volume(v)
    assert NO_EXPONENT.match(text) and len(text.partition(".")[2]) == pair.lot_decimals
    assert abs(Decimal(text) - Decimal(repr(abs(v)))) <= Decimal(1).scaleb(-pair.lot_decimals) / 2


@given(st.integers(1, 10**7), pairs)
def test_a_whole_quantity_with_float_noise_is_kept(n, pair):
    assert pair.round_volume(float(n)) == n
    assert pair.round_volume(n * (1 - 1e-15)) in (n, n - Decimal(1).scaleb(-pair.lot_decimals)) or n > 2**40


@given(price, st.sampled_from(["buy", "sell", None]), pairs)
def test_price_is_on_the_tick_and_prudent(p, side, pair):
    try:
        text = pair.fmt_price(p, side)
    except ValueError:
        step = max(Decimal(repr(pair.tick_size)) if pair.tick_size else Decimal(0), Decimal(1).scaleb(-pair.pair_decimals))
        assert side == "buy" and Decimal(repr(p)) < step or Decimal(repr(p)) < step     # rounded to nothing
        return
    assert NO_EXPONENT.match(text), text
    got = Decimal(text)
    step = max(Decimal(repr(pair.tick_size)) if pair.tick_size else Decimal(0), Decimal(1).scaleb(-pair.pair_decimals))
    assert got > 0 and got % step == 0, (p, text, step)
    assert len(text.partition(".")[2]) <= pair.pair_decimals or got == got.quantize(Decimal(1).scaleb(-pair.pair_decimals))
    exact = Decimal(repr(p))
    noise = exact * Decimal("1e-11")
    if side == "buy":
        assert got <= exact + noise and exact - got < step + noise
    elif side == "sell":
        assert got >= exact - noise and got - exact < step + noise
    else:
        assert abs(exact - got) <= step / 2 + noise


@given(st.floats(allow_nan=True, allow_infinity=True))
def test_a_price_that_is_not_positive_and_finite_is_refused(x):
    pair = PairInfo("XXBTZUSD", "XBTUSD", "XBT/USD", "XXBT", "ZUSD", 8, 1, 5, 0.0001, 0.5, 0.1)
    try:
        text = pair.fmt_price(x, "buy")
    except ValueError:
        return
    assert Decimal(text) > 0


@given(qty, st.sampled_from(["MKT", "LMT", "STP", "STP LMT", "MOC"]), st.sampled_from(["DAY", "GTC", "GTD"]), price, price,
       st.booleans(), pairs)
def test_order_fields_are_valid_or_a_value_error(q, otype, tif, lim, stp, sell, pair):
    req = OrderRequest("c-1", "BTC", -q if sell else q, otype, lim, stp, tif, 1_900_000_000 * 10**9)
    try:
        f = order_fields(req, pair, cl_ord="twabc", validate=False, now_ns=1_800_000_000 * 10**9)
    except ValueError:
        return
    assert f["type"] == ("sell" if sell else "buy") and NO_EXPONENT.match(f["volume"]) and Decimal(f["volume"]) >= 0
    assert f["cl_ord_id"] == "twabc" and "userref" not in f and "validate" not in f
    for k in ("price", "price2"):
        if k in f:
            assert NO_EXPONENT.match(f[k]) and Decimal(f[k]) > 0
    assert ("price" in f) == (otype != "MKT") and ("price2" in f) == (otype == "STP LMT")
    assert (f["ordertype"] == "market") == (otype == "MKT")
    assert (f["timeinforce"] == "GTC") if otype != "MKT" and tif == "GTC" else True


@given(st.text(min_size=0, max_size=300))
def test_client_order_id_is_deterministic_ascii_and_at_most_18(s):
    cl = cl_ord_id(s)
    assert cl == cl_ord_id(s) and len(cl) <= 18 and cl.isascii() and cl.isprintable()


@given(st.floats(min_value=1e-3, max_value=1e9, allow_nan=False), st.floats(min_value=1e-3, max_value=1e6, allow_nan=False),
       st.integers(0, 8))
def test_fractional_sizing_never_spends_more_than_the_cash(cash, px, decimals):
    scheme = FractionalCommInfo(decimals=decimals)
    size = scheme.getsize(px, cash)
    assert size >= 0 and size * px <= cash * (1 + 1e-12)
    assert abs(size * 10**decimals - round(size * 10**decimals)) < 1e-6 * max(1.0, size * 10**decimals) or size * 10**decimals > 2**50


def test_a_limit_or_stop_order_without_its_price_is_a_value_error_not_a_type_error():
    pair = PairInfo("XXBTZUSD", "XBTUSD", "XBT/USD", "XXBT", "ZUSD", 8, 1, 5, 0.0001, 0.5, 0.1)
    for otype, kw in (("LMT", {}), ("STP", {}), ("STP LMT", {"stop_price": 1.0}), ("STP LMT", {"limit_price": 1.0})):
        with pytest.raises(ValueError):
            order_fields(OrderRequest("c", "BTC", 1.0, otype, **kw), pair, cl_ord="twabc", validate=False, now_ns=0)


def test_an_int_past_a_float_is_refused_not_an_overflow():
    pair = PairInfo("XXBTZUSD", "XBTUSD", "XBT/USD", "XXBT", "ZUSD", 8, 1, 5, 0.0001, 0.5, 0.1)
    assert pair.round_volume(10**400) == 0.0
    with pytest.raises(ValueError):
        pair.fmt_volume(10**400)
    with pytest.raises(ValueError):
        pair.fmt_price(10**400, "buy")
