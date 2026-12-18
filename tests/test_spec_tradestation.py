"""TradeStation's adapter against the OpenAPI 3.0.3 specification its documentation site publishes
(``api.tradestation.com/docs/specification/``, the JSON embedded in the page;
``tools/fetch_broker_specs.py`` extracts it and prints its SHA-256).

Same two questions as ``test_spec_alpaca.py``: is every request the adapter builds valid by the
specification, and is every answer the tests' fixtures and venue give valid by it? The token
endpoint (``signin.tradestation.com``) is not in the specification and is not checked.
"""

from __future__ import annotations

import glob
import json
import os

import pytest
from broker_contract import BrokerContract
from spec_contract import RecordingTransport, SpecChecker, load_spec
from test_live_tradestation import (
    ACCOUNT,
    CLIENT_ID,
    CLIENT_SECRET,
    FIX,
    REFRESH,
    TradeStationHarness,
)

from tradewind.live.rest import SecretSet
from tradewind.live.tradestation import PAPER_URL, TradeStationAdapter, make_client

SPEC = load_spec("tradestation-openapi.json")
SIM_HOST = PAPER_URL.split("//", 1)[1].split("/", 1)[0]
HOSTS = {SIM_HOST: "api.tradestation.com"}
BEARER = {"Authorization": "Bearer invented-access-token"}


def checker() -> SpecChecker:
    # Place Order: the file declares an array of OrderResponses and shows one object (as the real API does)
    return SpecChecker(SPEC, HOSTS, object_schemas={("POST", "/v3/orderexecution/orders"): "OrderResponses"})


def body_of(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        data = json.load(fh)
    data.pop("_source", None)
    return data


FIXTURES = [  # (file, method, path, status)
    ("accounts.json", "GET", "/v3/brokerage/accounts", 200),
    ("balances.json", "GET", f"/v3/brokerage/accounts/{ACCOUNT}/balances", 200),
    ("positions.json", "GET", f"/v3/brokerage/accounts/{ACCOUNT}/positions", 200),
    ("place_ok.json", "POST", "/v3/orderexecution/orders", 200),
    ("place_error.json", "POST", "/v3/orderexecution/orders", 200),
    ("cancel_ok.json", "DELETE", "/v3/orderexecution/orders/123456789", 200),
    ("error_401.json", "GET", "/v3/brokerage/accounts", 401),
]


@pytest.mark.parametrize("name,method,path,status", FIXTURES)
def test_every_fixture_file_is_a_valid_answer(name, method, path, status):
    sent = json.dumps({"AccountID": ACCOUNT, "Symbol": "MSFT", "Quantity": "1", "OrderType": "Market",
                       "TradeAction": "BUY", "TimeInForce": {"Duration": "DAY"}}).encode() if method == "POST" else None
    checker().response(method, f"https://{SIM_HOST}{path}", BEARER, sent, status, json.dumps(body_of(name)),
                       {"Content-Type": "application/json"})


def test_order_row_is_a_valid_order_answer():
    row = body_of("order_row.json")["Order"]
    checker().response("GET", f"https://{SIM_HOST}/v3/brokerage/accounts/{ACCOUNT}/orders", BEARER, None, 200,
                       json.dumps({"Orders": [row]}), {"Content-Type": "application/json"})
    checker().response("GET", f"https://{SIM_HOST}/v3/brokerage/accounts/{ACCOUNT}/orders/{row['OrderID']}", BEARER, None,
                       200, json.dumps({"Orders": [row]}), {"Content-Type": "application/json"})


def test_every_fixture_file_is_covered():
    named = {f[0] for f in FIXTURES} | {"order_row.json", "token.json"}       # the token endpoint is not in the file
    assert {os.path.basename(p) for p in glob.glob(os.path.join(FIX, "*.json"))} <= named


class SpecHarness(TradeStationHarness):
    created: list = []  # noqa: RUF012

    def make_adapter(self, base_url):
        self.recorder = RecordingTransport(self.venue.transport, checker(), hosts=(SIM_HOST, "api.tradestation.com"))
        SpecHarness.created.append(self)
        rest = make_client(SecretSet(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, refresh_token=REFRESH),
                           base_url=base_url, transport=self.recorder, sleep=self.slept.append)
        return TradeStationAdapter(rest, live=self.live, limits=self.limits, environ=self.environ, account_id=ACCOUNT,
                                   sleep=self.slept.append, **self.kw)


class TestTradeStationRequestsAreValidBySpec(BrokerContract):
    @pytest.fixture
    def factory(self):
        SpecHarness.created = []
        yield SpecHarness
        for h in SpecHarness.created:
            h.recorder.assert_clean()

    def test_client_id_reaches_the_broker(self, h):
        """(TradeStation names it ``OrderConfirmID``: ``test_live_tradestation`` checks that; here, it is
        in the request, which the specification says may hold 22 characters at most.)"""
        h.adapter.place(h.request("c-1", 10))
        sent = json.loads(h.orders_sent()[0])
        assert 0 < len(sent["OrderConfirmID"]) <= 22


# --------------------------------------------------------------------------------------------- #
# the specification's own examples, read by the adapter's parsers                               #
# --------------------------------------------------------------------------------------------- #
def _example(path: str, method: str = "get"):
    content = SPEC["paths"][path][method]["responses"]["200"]["content"]["application/json"]
    return content.get("example") or next(iter((content.get("examples") or {}).values()))["value"]


def test_the_adapter_reads_every_order_example_of_the_specification():
    from tradewind.live.tradestation import listing, parse_order

    rows = listing(_example("/v3/brokerage/accounts/{accounts}/orders"), "Orders")
    assert rows, "no order in the specification's example"
    for row in rows:
        v = parse_order(row, "c")
        assert v.broker_id == str(row["OrderID"]) and v.symbol


def test_every_status_of_the_specification_is_mapped():
    from tradewind.live.tradestation import STATUS

    schema = SPEC["components"]["schemas"]["Status"]
    enum = set(schema.get("enum") or [])
    if not enum:                                                     # the codes are listed in the description
        import re
        enum = set(re.findall(r"^\*\s+([A-Z]{3})\b", schema.get("description", ""), re.MULTILINE))
    assert enum, "no status code found in the specification"
    assert enum <= set(STATUS), f"statuses the adapter does not map: {sorted(enum - set(STATUS))}"


def test_the_adapter_reads_the_balance_and_position_examples():
    from tradewind.live.tradestation import listing

    assert listing(_example("/v3/brokerage/accounts/{accounts}/balances"), "Balances")
    assert listing(_example("/v3/brokerage/accounts/{accounts}/positions"), "Positions")
