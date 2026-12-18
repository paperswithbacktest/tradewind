"""Property tests (hypothesis, skipped when it is not installed) of the pure functions that turn a
generic order into a broker's: quantity and price text, symbol normalisation, ids.

(The package has no order splitter and no quantity/notional conversion: nothing to test there.)
"""

from __future__ import annotations

import math
import re
from decimal import Decimal

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from tradewind.live import alpaca, tradestation
from tradewind.live.messages import OrderRequest
from tradewind.live.rest import client_token

qty_st = st.floats(min_value=1e-9, max_value=1e9, allow_nan=False, allow_infinity=False)
price_st = st.floats(min_value=1e-4, max_value=1e6, allow_nan=False, allow_infinity=False)
NO_EXPONENT = re.compile(r"^\d+(\.\d+)?$")


@given(qty_st)
def test_quantity_text_is_plain_truncated_and_close(q):
    try:
        text = alpaca.quantity_text(q)
    except ValueError:
        assert q < 1.5e-9                              # only what is below the 9 decimals Alpaca keeps
        return
    assert NO_EXPONENT.match(text), text
    assert len(text.partition(".")[2]) <= 9
    got = Decimal(text)
    assert got > 0
    assert got <= Decimal(repr(q)) * Decimal("1.00000000001")      # truncated, never rounded up
    assert Decimal(repr(q)) - got <= Decimal("0.000000001") + Decimal(repr(q)) * Decimal("1e-11")


@given(price_st, st.booleans(), st.sampled_from(["buy", "sell", None]))
def test_price_text_is_on_the_increment_and_prudent(p, crypto, side):
    try:
        text = alpaca.price_text(p, "limit price", crypto, side)
    except ValueError:
        assert not crypto and side == "buy" and p < 0.0001   # a buy that rounds down to nothing
        return
    assert NO_EXPONENT.match(text), text
    got = Decimal(text)
    assert got > 0
    if crypto:
        assert abs(float(got) - p) <= p * 1e-11
        return
    tick = Decimal("0.01") if got >= 1 else Decimal("0.0001")
    assert got % tick == 0, (p, text)                  # no sub-penny price leaves the adapter
    exact = Decimal(repr(p))
    noise = exact * Decimal("1e-12")
    if side == "buy":
        assert got <= exact + noise and exact - got < tick + noise      # never above the buyer's ceiling
    elif side == "sell":
        assert got >= exact - noise and got - exact < tick + noise      # never below the seller's floor
    else:
        assert abs(exact - got) <= tick / 2 + noise


def test_a_limit_never_reaches_past_the_price_given():
    assert alpaca.price_text(150.30015, "x", False, "buy") == "150.3"
    assert alpaca.price_text(150.30015, "x", False, "sell") == "150.31"
    assert alpaca.price_text(150.29999999999998, "x", False, "buy") == "150.3"      # float noise is not a cent
    assert alpaca.price_text(100000.02499983064, "x", False, "buy") == "100000.02"  # the case hypothesis found
    assert alpaca.price_text(100000.02499983064, "x", False, None) == "100000.02"   # one rounding, not two
    assert alpaca.price_text(0.12346, "x", False, "sell") == "0.1235"


@given(price_st)
def test_price_text_is_stable(p):
    for side in ("buy", "sell", None):
        once = alpaca.price_text(p, "x", False, side)
        assert alpaca.price_text(float(once), "x", False, side) == once


@given(st.text(alphabet="abcXYZ0123/-.", min_size=1, max_size=12))
def test_norm_is_idempotent_and_separator_free(s):
    n = alpaca.norm(s)
    assert alpaca.norm(n) == n and "/" not in n and "-" not in n and n == n.upper()


@given(st.sampled_from(["BTC", "ETH", "SOL", "AVAX"]), st.sampled_from(["USD", "USDT", "USDC"]))
def test_crypto_pair_and_bare_symbol_are_one_instrument(base, quote):
    assert alpaca.norm(f"{base}/{quote}") == alpaca.norm(f"{base}{quote}") == alpaca.norm(f"{base}-{quote}")


@given(st.text(min_size=0, max_size=300))
def test_client_token_is_deterministic_and_bounded(s):
    a = alpaca.AlpacaAdapter(None, environ={})
    t = a.token_of(s)
    assert t == a.token_of(s) and len(t) <= alpaca.CLIENT_ID_MAX and t.isascii() and t.isprintable() or t == s
    if t != s:
        assert t == client_token(s)


@settings(max_examples=200)
@given(st.text(min_size=1, max_size=200))
def test_tradestation_confirm_id_fits_22_characters(s):
    a = tradestation.TradeStationAdapter(None, environ={})
    c = a.confirm_id(s)
    assert len(c) <= 22 and c == a.confirm_id(s)


@given(qty_st, st.sampled_from(["MKT", "LMT", "STP", "STP LMT", "MOC"]), st.sampled_from(["DAY", "GTC", "OPG", "IOC", "GTD"]),
       st.booleans(), price_st, price_st, st.booleans())
def test_order_payload_is_valid_or_a_value_error(q, otype, tif, crypto, lim, stp, sell):
    sym = "BTC/USD" if crypto else "AAPL"
    req = OrderRequest("c-1", sym, -q if sell else q, otype, lim, stp, tif)
    try:
        p = alpaca.order_payload(req, "c-1")
    except ValueError:
        return
    assert p["side"] == ("sell" if sell else "buy") and Decimal(p["qty"]) > 0
    assert NO_EXPONENT.match(p["qty"])
    assert p["time_in_force"] in {"day", "gtc", "opg", "cls", "ioc"}
    if crypto:
        assert p["time_in_force"] in ("gtc", "ioc") and p["type"] != "stop"
    elif Decimal(p["qty"]) != Decimal(p["qty"]).to_integral_value():
        assert p["time_in_force"] == "day"
    for k in ("limit_price", "stop_price"):
        if k in p:
            assert NO_EXPONENT.match(p[k]) and Decimal(p[k]) > 0
    assert ("limit_price" in p) == (p["type"] in ("limit", "stop_limit"))
    assert ("stop_price" in p) == (p["type"] in ("stop", "stop_limit"))


@given(st.floats(allow_nan=True, allow_infinity=True), st.floats(allow_nan=True, allow_infinity=True))
def test_tradestation_price_refuses_what_is_not_a_positive_number(a, b):
    for x in (a, b):
        try:
            text = tradestation._price(x, "price")
        except ValueError:
            assert not (math.isfinite(x) and x > 0) or float(f"{x:.10g}") <= 0 or x < 1e-10
        else:
            assert float(text) > 0 and "e" not in text.lower(), text


@given(st.floats(min_value=1e-7, max_value=1e5, allow_nan=False))
def test_tradestation_price_has_no_exponent(x):
    assume(x > 0)
    assert "e" not in tradestation._price(x, "price").lower()
