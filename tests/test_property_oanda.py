"""Property tests (hypothesis, skipped when it is not installed) of OANDA's pure functions: units text and
price text (precision, direction, no exponent, sign), the shape of every order body, symbol normalisation,
client ids."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings
from hypothesis import strategies as st

from tradewind.live import oanda
from tradewind.live.messages import OrderRequest
from tradewind.live.rest import client_token

NO_EXPONENT = re.compile(r"^-?\d+(\.\d+)?$")
infos = st.builds(
    oanda.InstrumentInfo, st.just("EUR_USD"), st.integers(-4, -1), st.integers(0, 6), st.integers(0, 4),
    st.sampled_from([Decimal(1), Decimal("0.1"), Decimal("0.0001")]),
    st.sampled_from([None, Decimal(1000000), Decimal(100000000)]))
qty_st = st.floats(min_value=1e-6, max_value=1e9, allow_nan=False, allow_infinity=False)
price_st = st.floats(min_value=1e-6, max_value=1e6, allow_nan=False, allow_infinity=False)


@given(qty_st, st.booleans(), infos)
def test_units_text_is_signed_plain_cut_toward_zero_and_within_limits(q, sell, info):
    signed = -q if sell else q
    try:
        text = oanda.units_text(signed, info)
    except ValueError:
        return                                            # under the minimum or over the maximum: refused
    assert NO_EXPONENT.match(text), text
    assert text.startswith("-") == sell
    got = Decimal(text)
    assert len(text.partition(".")[2]) <= info.units_precision
    assert abs(got) >= info.minimum_units > 0
    if info.maximum_units is not None:
        assert abs(got) <= info.maximum_units
    exact = Decimal(repr(q))
    noise = exact * Decimal("1e-11")
    assert abs(got) <= exact + noise                      # cut toward zero, never up
    assert exact - abs(got) < Decimal(1).scaleb(-info.units_precision) + noise
    assert (got < 0) == sell


@given(st.integers(1, 10**8), infos)
def test_whole_units_are_kept_exactly_at_any_float_noise(n, info):
    assume = hypothesis.assume
    assume(info.minimum_units <= n and (info.maximum_units is None or n <= info.maximum_units))
    assert oanda.units_text(float(n), info) == str(n)
    assert oanda.units_text(-float(n), info) == "-" + str(n)
    assert oanda.units_text(n * (1 - 1e-15), info) in (str(n), str(n - 1)) or n > 2**40


@given(price_st, st.sampled_from(["buy", "sell", None]), infos)
def test_price_text_is_on_the_display_precision_and_prudent(p, side, info):
    try:
        text = oanda.price_text(p, info, "limit price", side)
    except ValueError:
        tick = Decimal(1).scaleb(-info.display_precision)
        assert side == "buy" and Decimal(repr(p)) < tick or p < float(tick)   # rounded down (or off) to nothing
        return
    assert NO_EXPONENT.match(text) and not text.startswith("-"), text
    got = Decimal(text)
    assert got > 0
    assert len(text.partition(".")[2]) <= info.display_precision, (p, text)      # never more than OANDA accepts
    tick = Decimal(1).scaleb(-info.display_precision)
    exact = Decimal(repr(p))
    noise = exact * Decimal("1e-11")
    if side == "buy":
        assert got <= exact + noise and exact - got < tick + noise      # never above the buyer's ceiling
    elif side == "sell":
        assert got >= exact - noise and got - exact < tick + noise      # never below the seller's floor
    else:
        assert abs(exact - got) <= tick / 2 + noise


@given(price_st, st.sampled_from(["buy", "sell", None]), infos)
def test_price_text_is_stable(p, side, info):
    try:
        once = oanda.price_text(p, info, "x", side)
    except ValueError:
        return
    assert oanda.price_text(float(once), info, "x", side) == once


def test_the_prudent_directions_on_known_prices():
    eur = oanda.InstrumentInfo("EUR_USD", display_precision=5)
    assert oanda.price_text(1.123456, eur, "x", "buy") == "1.12345"
    assert oanda.price_text(1.123456, eur, "x", "sell") == "1.12346"
    assert oanda.price_text(1.12345999999999, eur, "x", "buy") == "1.12346"          # 12 digits: float noise, not a missing pip
    assert oanda.price_text(1.100000000000001, eur, "x", "sell") == "1.1"


@given(st.floats(allow_nan=True, allow_infinity=True))
def test_a_price_that_is_not_a_positive_finite_number_is_refused(x):
    eur = oanda.InstrumentInfo("EUR_USD", display_precision=5)
    try:
        text = oanda.price_text(x, eur, "p", "buy")
    except ValueError:
        return
    assert Decimal(text) > 0


@given(st.floats(allow_nan=True, allow_infinity=True))
def test_units_that_are_not_a_finite_number_are_refused_not_crashed(x):
    eur = oanda.InstrumentInfo("EUR_USD")
    try:
        text = oanda.units_text(x, eur)
    except ValueError:
        return
    assert NO_EXPONENT.match(text)


@settings(max_examples=300)
@given(qty_st, st.sampled_from(["MKT", "LMT", "STP", "STP LMT", "MOC"]),
       st.sampled_from(["DAY", "GTC", "IOC", "FOK", "GTD", "OPG"]), price_st, price_st, st.booleans())
def test_order_body_is_valid_or_a_value_error(q, otype, tif, lim, stp, sell):
    info = oanda.InstrumentInfo("EUR_USD", display_precision=5)
    req = OrderRequest("tw-1", "EURUSD", -q if sell else q, otype, lim, stp, tif, 1_900_000_000 * 10**9)
    try:
        body = oanda.order_body(req, info, "tw-1")
    except ValueError:
        return
    o = body["order"]
    assert o["type"] in ("MARKET", "LIMIT", "STOP") and o["instrument"] == "EUR_USD"
    assert o["units"].startswith("-") == sell and NO_EXPONENT.match(o["units"]) and o["units"].lstrip("-") != "0"
    assert o["timeInForce"] in ("FOK", "IOC", "GTC", "GFD", "GTD")
    if o["type"] == "MARKET":
        assert o["timeInForce"] in ("FOK", "IOC") and "price" not in o
    else:
        assert NO_EXPONENT.match(o["price"]) and Decimal(o["price"]) > 0
    assert ("priceBound" in o) == (otype == "STP LMT" and o["type"] == "STOP")
    assert ("gtdTime" in o) == (o["timeInForce"] == "GTD")
    assert o["clientExtensions"] == {"id": "tw-1"}


@given(st.text(alphabet="abcXYZ0123/_-", min_size=1, max_size=12))
def test_norm_is_idempotent_and_separator_free(s):
    n = oanda.norm(s)
    assert oanda.norm(n) == n and not set("/_-") & set(n) and n == n.upper()


@given(st.sampled_from(["EUR", "USD", "GBP", "JPY", "XAU"]), st.sampled_from(["USD", "CHF", "CAD", "JPY"]))
def test_the_pair_in_any_spelling_is_one_instrument(a, b):
    assert oanda.norm(f"{a}_{b}") == oanda.norm(f"{a}/{b}") == oanda.norm(f"{a}{b}")


@given(st.text(min_size=0, max_size=300))
def test_the_client_id_is_deterministic_safe_in_a_path_and_bounded(s):
    a = oanda.OandaAdapter(None, environ={})
    t = a.token_of(s)
    assert t == a.token_of(s) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", t)
    if t != s:
        assert t == client_token(s)


def test_alpaca_refuses_a_quantity_or_a_price_too_large_for_a_decimal_instead_of_crashing():
    """Found by the OANDA property tests on the same pattern: ``1e22`` quantized to 9 decimals raised
    ``decimal.InvalidOperation`` (not a ``ValueError``) out of ``place``."""
    from tradewind.live import alpaca

    with pytest.raises(ValueError):
        alpaca.quantity_text(1e22)
    with pytest.raises(ValueError):
        alpaca.price_text(1e30, "limit price", False, "buy")


def test_an_int_past_a_float_is_refused_not_an_overflow():
    from tradewind.live import alpaca

    eur = oanda.InstrumentInfo("EUR_USD", display_precision=5)
    with pytest.raises(ValueError):
        oanda.units_text(10**400, eur)
    with pytest.raises(ValueError):
        oanda.price_text(10**400, eur, "p", "buy")
    with pytest.raises(ValueError):
        alpaca.quantity_text(10**400)
