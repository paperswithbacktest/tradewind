"""OANDA's adapter against OANDA's published description of the v20 REST API (the Swagger 2.0 file at
github.com/oanda/v20-openapi, converted to OpenAPI 3.0 by ``tools/fetch_broker_specs.py``, which prints the
SHA-256 of both).

Questions, answered without a token and without the network:

* is every request the adapter builds valid by the description (method, path, parameters, headers, body)?
* is every answer the tests' fixtures and in-memory venue give valid by the description?
* does the adapter read the fields the description names (statuses, instrument precisions, fills)?

What the file cannot say (it has no examples and its order request is an empty base type) is checked by
hand below: the order body is compared with the type-specific request schema's property names and with the
documentation's rules (units signed, a price for LIMIT and STOP).
"""

from __future__ import annotations

import glob
import json
import os

import pytest
from broker_contract import BrokerContract
from spec_contract import RecordingTransport, SpecChecker, load_spec
from test_live_oanda import ACCOUNT, FIX, TOKEN, OandaHarness, adapter_for, req

from tradewind.live.oanda import PAPER_URL, STATE, OandaAdapter, make_client
from tradewind.live.rest import SecretSet

SPEC = load_spec("oanda-v20-openapi3.json")
SWAGGER = load_spec("oanda-v20-swagger.json")
HOST = PAPER_URL.split("//", 1)[1]
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept-Datetime-Format": "RFC3339"}
A = f"/v3/accounts/{ACCOUNT}"


def checker() -> SpecChecker:
    # the description is not valid OpenAPI: a path parameter of ``.../instruments/{instrument}/candles`` is missing
    return SpecChecker(SPEC, host_map={"api-fxtrade.oanda.com": "api-fxpractice.oanda.com"})   # one description, two hosts


def fixture_body(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        data = json.load(fh)
    data.pop("_source", None)
    return data


# --------------------------------------------------------------------------------------------- #
# the fixtures                                                                                  #
# --------------------------------------------------------------------------------------------- #
FIXTURES = [  # (file, method, path, status, query)
    ("accounts.json", "GET", "/v3/accounts", 200, ""),
    ("account_summary.json", "GET", A + "/summary", 200, ""),
    ("instruments.json", "GET", A + "/instruments", 200, ""),
    ("open_positions.json", "GET", A + "/openPositions", 200, ""),
    ("order_create_market.json", "POST", A + "/orders", 201, ""),
    ("order_create_limit.json", "POST", A + "/orders", 201, ""),
    ("pending_orders.json", "GET", A + "/pendingOrders", 200, ""),
    ("order_get.json", "GET", A + "/orders/6372", 200, ""),
    ("order_cancel.json", "PUT", A + "/orders/6372/cancel", 200, ""),
    ("transaction_fill.json", "GET", A + "/transactions/6410", 200, ""),
    ("pricing.json", "GET", A + "/pricing?instruments=EUR_USD", 200, ""),
    ("error_400_reject.json", "POST", A + "/orders", 400, ""),
]
BODY = {"POST": b'{"order":{"type":"MARKET","instrument":"EUR_USD","units":"1"}}'}


@pytest.mark.parametrize("name,method,path,status,query", FIXTURES)
def test_every_fixture_file_is_a_valid_answer(name, method, path, status, query):
    body = fixture_body(name)
    checker().response(method, f"https://{HOST}{path}", HEADERS, BODY.get(method), status, json.dumps(body),
                       {"Content-Type": "application/json"})


def test_every_fixture_file_is_covered():
    named = {f[0] for f in FIXTURES}
    assert {os.path.basename(p) for p in glob.glob(os.path.join(FIX, "*.json"))} <= named


# --------------------------------------------------------------------------------------------- #
# the traffic of the contract suite, validated                                                  #
# --------------------------------------------------------------------------------------------- #
ORDER_SCHEMAS = {"MARKET": "MarketOrderRequest", "LIMIT": "LimitOrderRequest", "STOP": "StopOrderRequest"}
#: what the documentation's own examples send for each type (the request schemas have no ``required`` list)
REQUIRED = {"MARKET": {"type", "instrument", "units", "timeInForce"},
            "LIMIT": {"type", "instrument", "units", "price", "timeInForce"},
            "STOP": {"type", "instrument", "units", "price", "timeInForce"}}


def check_order_body(body: bytes) -> None:
    order = json.loads(body)["order"]
    kind = order["type"]
    schema = SPEC["components"]["schemas"][ORDER_SCHEMAS[kind]]["properties"]
    unknown = set(order) - set(schema)
    assert not unknown, f"{kind} order carries fields the description does not name: {sorted(unknown)}"
    missing = REQUIRED[kind] - set(order)
    assert not missing, f"{kind} order lacks {sorted(missing)}"
    assert order["timeInForce"] in SPEC["components"]["schemas"]["TimeInForce"]["enum"]
    assert order["positionFill"] in SPEC["components"]["schemas"]["OrderPositionFill"]["enum"]
    if kind == "MARKET":
        assert order["timeInForce"] in ("FOK", "IOC"), "the description restricts a market order to FOK or IOC"
    assert isinstance(order["units"], str) and "e" not in order["units"].lower()
    for key in ("price", "priceBound"):
        assert key not in order or (isinstance(order[key], str) and "e" not in order[key].lower())


class SpecRecorder(RecordingTransport):
    def __call__(self, method, url, headers, body, timeout):
        if method == "POST" and url.endswith("/orders") and body:
            try:
                check_order_body(body)
            except AssertionError as exc:
                self.violations.append(f"ORDER BODY {exc}")
        return super().__call__(method, url, headers, body, timeout)


class SpecHarness(OandaHarness):
    """The contract suite's harness, with a validating transport between the client and the venue."""

    created: list = []  # noqa: RUF012

    def make_adapter(self, base_url):
        self.recorder = SpecRecorder(self.venue.transport, checker(), check_responses=True)
        SpecHarness.created.append(self)
        rest = make_client(SecretSet(token=TOKEN, account=ACCOUNT), base_url=base_url, transport=self.recorder,
                           sleep=self.slept.append)
        return OandaAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                            sleep=self.slept.append, **self.kw)


@pytest.fixture
def spec_harnesses():
    SpecHarness.created = []
    yield SpecHarness
    for h in SpecHarness.created:
        h.recorder.assert_clean()


class TestOandaRequestsAreValidBySpec(BrokerContract):
    """Every request the whole contract suite makes, checked against the description."""

    @pytest.fixture
    def factory(self, spec_harnesses):
        return spec_harnesses


def test_every_order_type_the_adapter_sends_is_valid(spec_harnesses):
    h = spec_harnesses()
    h.adapter.connect()
    h.adapter.place(req(client_id="a", order_type="MKT", limit_price=None, tif="DAY"))
    h.adapter.place(req(client_id="b", order_type="LMT", quantity=-500.0, limit_price=1.123456, tif="DAY"))
    h.adapter.place(req(client_id="c", order_type="STP", limit_price=None, stop_price=1.2))
    h.adapter.place(req(client_id="d", order_type="STP LMT", stop_price=1.2, limit_price=1.201, quantity=-10.0))
    h.adapter.place(req(client_id="e", order_type="LMT", tif="GTD", good_till=1_796_900_000 * 10**9))
    h.adapter.place(req(client_id="f", symbol="XAUUSD", quantity=1.26, limit_price=2650.1234))
    for _ in range(3):
        h.adapter.drain()
    assert len(h.venue.posted) == 6
    assert len(h.venue.orders) == 6


def test_every_read_cancel_replace_and_resync_is_valid(spec_harnesses):
    h = spec_harnesses()
    h.adapter.connect()
    h.adapter.place(req(client_id="twa-1", quantity=1000.0))
    h.adapter.place(req(client_id="twa-2", quantity=-1000.0, limit_price=1.2))
    h.adapter.drain()
    h.adapter.snapshot(full_sync=True)
    h.venue.fill("twa-1", 0.4, 1.1)
    h.adapter.drain()
    h.adapter.replace("twa-2", limit_price=1.21)
    h.adapter.cancel("twa-1")
    h.adapter.prices(["EURUSD", "USDJPY"][:1])
    h.adapter.snapshot(full_sync=True)
    h.adapter.drain()
    seen = {(m, p.split(ACCOUNT)[-1].split("/")[1] if ACCOUNT in p else p) for m, p, _s in h.recorder.checker.seen}
    assert {("PUT", "orders"), ("GET", "pricing"), ("GET", "transactions"), ("GET", "openPositions")} <= seen


# --------------------------------------------------------------------------------------------- #
# what the description names                                                                    #
# --------------------------------------------------------------------------------------------- #
def test_the_adapter_maps_every_order_state_of_the_description():
    enum = set(SPEC["components"]["schemas"]["OrderState"]["enum"])
    assert enum == set(STATE), f"states: description {sorted(enum)}, adapter {sorted(STATE)}"


def test_the_order_types_and_time_in_force_the_adapter_sends_exist():
    s = SPEC["components"]["schemas"]
    assert {"MARKET", "LIMIT", "STOP"} <= set(s["OrderType"]["enum"])
    assert {"FOK", "IOC", "GTC", "GFD", "GTD"} <= set(s["TimeInForce"]["enum"])


def test_the_duplicate_client_id_refusal_is_a_documented_reject_reason():
    from tradewind.live.oanda import DUPLICATE

    assert DUPLICATE in SPEC["components"]["schemas"]["MarketOrderRejectTransaction"]["properties"]["rejectReason"]["enum"]
    assert DUPLICATE in SPEC["components"]["schemas"]["LimitOrderRejectTransaction"]["properties"]["rejectReason"]["enum"]


def test_the_fields_the_adapter_reads_are_named_by_the_description():
    s = SPEC["components"]["schemas"]
    want = {
        "AccountSummary": {"balance", "NAV", "currency", "hedgingEnabled", "lastTransactionID"},
        "Instrument": {"name", "pipLocation", "displayPrecision", "tradeUnitsPrecision", "minimumTradeSize",
                       "maximumOrderUnits"},
        "Position": {"instrument", "long", "short"},
        "PositionSide": {"units", "averagePrice"},
        "OrderFillTransaction": {"id", "orderID", "instrument", "units", "price", "commission", "time", "type"},
        "OrderCancelTransaction": {"orderID", "reason"},
        "LimitOrder": {"id", "state", "type", "instrument", "units", "price", "timeInForce", "clientExtensions",
                       "fillingTransactionID", "cancellingTransactionID", "createTime", "filledTime", "cancelledTime"},
        "ClientExtensions": {"id"},
        "ClientPrice": {"instrument", "closeoutBid", "closeoutAsk", "tradeable"},
    }
    for name, fields in want.items():
        assert fields <= set(s[name]["properties"]), f"{name}: {sorted(fields - set(s[name]['properties']))}"


def test_the_description_names_the_cancel_expiry_reason_the_adapter_maps():
    assert "TIME_IN_FORCE_EXPIRED" in SPEC["components"]["schemas"]["OrderCancelReason"]["enum"]


def test_the_order_specifier_takes_a_client_id_with_an_at_sign():
    p = SWAGGER["parameters"]["orderSpecifierPathParam"]
    assert '"@"' in p["format"]


def test_the_description_has_the_defects_the_validation_report_lists():
    """Pinned so that the weekly job says when OANDA fixes them (the converter and the tests then relax)."""
    assert '"type": "int"' in json.dumps(SWAGGER)
    from openapi_core import OpenAPI
    from openapi_core.exceptions import OpenAPIError

    try:
        OpenAPI.from_dict(SPEC)
    except Exception as exc:  # noqa: BLE001
        assert "accountID" in str(exc) or isinstance(exc, OpenAPIError)
    else:                                                       # fixed upstream: the checker no longer needs the bypass
        pytest.fail("OANDA's description is now valid OpenAPI: drop the validator bypass in spec_contract.py")


def test_a_fresh_adapter_reads_the_summary_with_the_checked_fixture():
    a = adapter_for().adapter
    assert a.fetch_account()[0] == pytest.approx(43650.78835)
