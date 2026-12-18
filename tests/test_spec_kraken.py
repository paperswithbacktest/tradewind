"""Kraken's adapter against the OpenAPI file Kraken publishes (docs.kraken.com/openapi/spot-rest.yaml, the file its
REST introduction page links to; ``tools/fetch_broker_specs.py`` fetches it and prints its SHA-256).

Questions, answered without a key and without the network:

* is every request the adapter builds valid by the specification (method, path, parameters, headers, body)? The
  adapter sends form-encoded bodies, which Kraken documents next to JSON ("Request payloads supports Json encoding
  as well as form-encoded"); the file declares JSON only, so each form body is read back as the JSON object it stands
  for, typed by the request schema, and that object is validated (``FormSpecChecker``).
* is every answer the tests' fixtures and in-memory venue give valid by the specification?
* does the adapter read the fields the specification names, and keep within its limits (a ``cl_ord_id`` of 18
  characters, ``userref`` never sent with it)?
"""

from __future__ import annotations

import glob
import json
import os

import pytest
import test_live_kraken as tlk
from spec_contract import FormSpecChecker, RecordingTransport, load_spec
from test_live_kraken import (  # noqa: F401  (collected here, run on the validating transport)
    test_guards_refuse_before_any_call,
    test_kraken_refusal_is_a_rejection_and_orders_are_never_retried,
    test_live_engine_session,
    test_polls_turn_into_executions_and_statuses,
    test_snapshot_reads_the_wallet,
    test_two_keys_arm_the_adapter,
    test_validation_mode_is_the_default,
)

from tradewind.live.kraken import cl_ord_id, order_fields
from tradewind.live.messages import OrderRequest

SPEC = load_spec("kraken-spot-rest.yaml")
S = SPEC["components"]["schemas"]
BASE = "https://api.kraken.com"
FORM = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "API-Key": "k", "API-Sign": "s",
        "User-Agent": "tradewind"}


def checker() -> FormSpecChecker:
    return FormSpecChecker(SPEC)


# --------------------------------------------------------------------------------------------- #
# the fixtures                                                                                  #
# --------------------------------------------------------------------------------------------- #
FIXTURES = [  # (file, method, path, body of the request it answers)
    ("asset_pairs.json", "GET", "/0/public/AssetPairs?pair=XBTUSD", None),
    ("ticker.json", "GET", "/0/public/Ticker?pair=XBTUSD", None),
    ("ohlc.json", "GET", "/0/public/OHLC?pair=XBTUSD&interval=1440", None),
    ("balance_ex.json", "POST", "/0/private/BalanceEx", b"nonce=1"),
    ("add_order.json", "POST", "/0/private/AddOrder", b"nonce=1&pair=XBTUSD&type=buy&ordertype=limit&volume=1&price=1"),
    ("trades_history.json", "POST", "/0/private/TradesHistory", b"nonce=1"),
]


@pytest.mark.parametrize("name,method,path,body", FIXTURES)
def test_every_fixture_file_is_a_valid_answer(name, method, path, body):
    with open(os.path.join(tlk.FIX, name), encoding="utf-8") as fh:
        data = json.load(fh)
    data.pop("_source", None)
    checker().response(method, BASE + path, FORM, body, 200, json.dumps(data), {"Content-Type": "application/json"})


def test_every_fixture_file_is_covered():
    assert {os.path.basename(p) for p in glob.glob(os.path.join(tlk.FIX, "*.json"))} <= {f[0] for f in FIXTURES}


# --------------------------------------------------------------------------------------------- #
# the traffic of the existing suite, validated                                                  #
# --------------------------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def validating_transport(monkeypatch):
    """Every adapter ``test_live_kraken.make`` builds talks through a recorder that validates each request and each
    answer; the violations fail the test at the end."""
    recorders: list[RecordingTransport] = []
    real = tlk.make
    c = checker()

    def make(*args, **kw):
        adapter, venue, clock = real(*args, **kw)
        rec = RecordingTransport(venue.transport, c, check_responses=True)
        adapter.rest.transport = rec
        recorders.append(rec)
        return adapter, venue, clock

    monkeypatch.setattr(tlk, "make", make)
    yield recorders
    for rec in recorders:
        rec.assert_clean()


# --------------------------------------------------------------------------------------------- #
# what the specification says about what the adapter sends and reads                            #
# --------------------------------------------------------------------------------------------- #
def test_the_client_order_id_fits_the_specified_free_text_form():
    """``cl_ord_id``: "Free format ascii text up to 18 characters" (or a UUID); it is a deterministic hash."""
    for client_id in ("tw-s-000001", "twa-2026-12-18-3", "é" * 40, "x" * 500, ""):
        cl = cl_ord_id(client_id)
        assert len(cl) <= 18 and cl.isascii() and cl.isprintable() and cl == cl_ord_id(client_id)
    assert len({cl_ord_id(str(i)) for i in range(5000)}) == 5000


def test_an_order_carries_cl_ord_id_and_never_userref_which_the_specification_makes_exclusive(monkeypatch):
    from tradewind.live.kraken import PairTable

    table = PairTable.from_result(tlk.fixture("asset_pairs.json")["result"])
    btc = table.pairs["XXBTZUSD"]
    for otype, extra in (("MKT", {}), ("LMT", {"limit_price": 30000.0}), ("STP", {"stop_price": 29000.0}),
                         ("STP LMT", {"stop_price": 29000.0, "limit_price": 28900.0})):
        f = order_fields(OrderRequest("c", "BTC", 0.5, otype, **extra), btc, cl_ord="twabc", validate=False, now_ns=0)
        assert "cl_ord_id" in f and "userref" not in f
        assert f["type"] in S["add"]["properties"]["type"]["enum"]
        assert f["timeinforce"] in S["add"]["properties"]["timeinforce"]["enum"] if "timeinforce" in f else True
        assert set(f) <= set(S["add"]["properties"]), sorted(set(f) - set(S["add"]["properties"]))


def test_the_order_types_and_flags_the_adapter_sends_are_in_the_enums():
    ordertype = S["ordertype"]["enum"]
    assert {"market", "limit", "stop-loss", "stop-loss-limit"} <= set(ordertype)
    oflags = S["oflags"]
    text = json.dumps(oflags)
    assert "fciq" in text                                    # fees in the quote currency


def test_the_adapter_handles_every_order_status_of_the_specification():
    enum = set(S["open"]["properties"]["status"]["enum"])
    assert enum == {"pending", "open", "closed", "canceled", "expired"}


def test_the_fields_the_adapter_reads_are_named_by_the_specification():
    want = {
        "open": {"status", "vol", "vol_exec", "descr", "cl_ord_id", "trades"},
        "closed": {"status", "vol", "vol_exec", "descr", "cl_ord_id", "reason", "trades"},
        "trade-2": {"ordertxid", "pair", "time", "type", "price", "fee", "vol"},
        "balanceex": {"balance", "hold_trade", "credit", "credit_used"},
    }
    for name, fields in want.items():
        props = set(S[name].get("properties", {}))
        assert fields <= props, f"{name}: {sorted(fields - props)}"
    pair = S["pairs"]["properties"]
    assert {"altname", "wsname", "base", "quote", "lot_decimals", "pair_decimals", "ordermin", "costmin", "tick_size",
            "status"} <= set(pair), sorted({"altname", "wsname", "base", "quote", "lot_decimals", "pair_decimals",
                                            "ordermin", "costmin", "tick_size", "status"} - set(pair))


def test_the_specification_has_the_cursor_the_adapter_follows_and_the_lookups_by_client_id():
    paths = SPEC["paths"]
    for method, field in (("TradesHistory", "with_cursor"), ("TradesHistory", "cursor"), ("OpenOrders", "cl_ord_id"),
                          ("ClosedOrders", "cl_ord_id"), ("CancelOrder", "cl_ord_id")):
        body = paths[f"/private/{method}"]["post"]["requestBody"]
        if "$ref" in body:
            body = SPEC["components"]["requestBodies"][body["$ref"].rsplit("/", 1)[1]]
        schema = body["content"]["application/json"]["schema"]
        if "$ref" in schema:
            schema = S[schema["$ref"].rsplit("/", 1)[1]]
        assert field in schema["properties"], (method, field)
    assert "cursor" in S["history"]["properties"]


def test_the_description_has_the_defects_the_validation_report_lists():
    """Pinned so that the weekly job says when Kraken fixes them (the checker then relaxes its workarounds)."""
    # a non-empty ``error`` is typed as an array of arrays: every error answer is invalid by the file as published
    assert S["add-2"]["properties"]["error"]["items"] == {"$ref": "#/components/schemas/error"}
    assert S["error"]["type"] == "array"
    # QueryOrders' ``oneOf`` [open, closed] is satisfied by both for a closed order (``oneOf`` forbids that)
    assert [x["$ref"].rsplit("/", 1)[1] for x in S["query-2"]["properties"]["result"]["additionalProperties"]["oneOf"]] == [
        "open", "closed"]
    # AddOrder (and every private call) is declared as JSON only; the adapter's form encoding is the one the
    # authentication guide's worked example uses
    ct = SPEC["paths"]["/private/AddOrder"]["post"]["requestBody"]["content"]
    assert list(ct) == ["application/json"]
