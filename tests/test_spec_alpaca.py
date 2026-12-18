"""Alpaca's adapter against the OpenAPI specification Alpaca publishes (docs.alpaca.markets/openapi/
trading-api.json; ``tools/fetch_broker_specs.py`` fetches it and prints its SHA-256).

Two questions, both answered without a key and without the network:

* is every request the adapter builds valid by the specification (method, path, parameters,
  headers, body)?
* is every answer that the tests' fixtures and in-memory venue give valid by the specification?
  (a hand-written fixture that is not valid is a defect of the test, and may hide one of the adapter)
"""

from __future__ import annotations

import glob
import json
import os

import pytest
from broker_contract import BrokerContract
from spec_contract import RecordingTransport, SpecChecker, load_spec
from test_live_alpaca import FIX, KEY, SECRET, AlpacaHarness

from tradewind.live.alpaca import PAPER_URL, AlpacaAdapter, make_client
from tradewind.live.rest import HttpResponse, SecretSet

SPEC = load_spec("alpaca-trading-api.json")
HOST = PAPER_URL.split("//", 1)[1]
HEADERS = {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}


def checker() -> SpecChecker:
    return SpecChecker(SPEC, element_schemas={"/v2/account/activities/FILL": "TradingActivities"})


def fixture_body(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data.pop("_source", None)
        data = data.get("result", data)
    return data


# --------------------------------------------------------------------------------------------- #
# the fixtures                                                                                  #
# --------------------------------------------------------------------------------------------- #
FIXTURES = [  # (file, method, path, status, query)
    ("account.json", "GET", "/v2/account", 200, ""),
    ("positions.json", "GET", "/v2/positions", 200, ""),
    ("order_new.json", "POST", "/v2/orders", 200, ""),
    ("activities_fill.json", "GET", "/v2/account/activities/FILL", 200, ""),
    ("error_422.json", "POST", "/v2/orders", 422, ""),
]


@pytest.mark.parametrize("name,method,path,status,query", FIXTURES)
def test_every_fixture_file_is_a_valid_answer(name, method, path, status, query):
    body = fixture_body(name)
    checker().response(method, f"https://{HOST}{path}", HEADERS, b"{}" if method == "POST" else None, status,
                       json.dumps(body), {"Content-Type": "application/json"})


def test_every_fixture_file_is_covered():
    named = {f[0] for f in FIXTURES} | {"trade_update_fill.json"}      # the stream is not in the OpenAPI file
    assert {os.path.basename(p) for p in glob.glob(os.path.join(FIX, "*.json"))} <= named


# --------------------------------------------------------------------------------------------- #
# the traffic of the contract suite, validated                                                  #
# --------------------------------------------------------------------------------------------- #
class SpecHarness(AlpacaHarness):
    """The contract suite's harness, with a validating transport between the client and the venue."""

    created: list = []  # noqa: RUF012

    def _adapter(self, base_url):
        self.recorder = RecordingTransport(self.venue.transport, checker(), check_responses=True)
        SpecHarness.created.append(self)
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=base_url, transport=self.recorder,
                           sleep=self.slept.append)
        return AlpacaAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                             sleep=self.slept.append, **self.kw)


class TestAlpacaRequestsAreValidBySpec(BrokerContract):
    """Every request the whole contract suite makes, checked against the specification."""

    @pytest.fixture
    def factory(self):
        SpecHarness.created = []
        yield SpecHarness
        for h in SpecHarness.created:
            h.recorder.assert_clean()


# --------------------------------------------------------------------------------------------- #
# the specification's own examples, read by the adapter's parsers                               #
# --------------------------------------------------------------------------------------------- #
def _examples(path: str, method: str = "get", status: str = "200"):
    content = SPEC["paths"][path][method]["responses"][status]["content"]["application/json"]
    out = [e["value"] for e in (content.get("examples") or {}).values() if "value" in e]
    if "example" in content:
        out.append(content["example"])
    return out


def _resolved_examples(path: str, method: str = "get"):
    content = SPEC["paths"][path][method]["responses"]["200"]["content"]["application/json"]
    out = []
    for e in (content.get("examples") or {}).values():
        if "$ref" in e:
            e = SPEC["components"]["examples"][e["$ref"].rsplit("/", 1)[1]]
        if "value" in e:
            out.append(e["value"])
    return out


def test_the_adapter_reads_every_order_example_of_the_specification():
    from tradewind.live.alpaca import parse_order

    n = 0
    for ex in _resolved_examples("/v2/orders", "post") + _resolved_examples("/v2/orders"):
        for o in (ex if isinstance(ex, list) else [ex]):
            v = parse_order(o, lambda token: token)
            assert v is not None and v.broker_id == o["id"]
            assert (v.quantity < 0) == (o.get("side") == "sell")
            n += 1
    assert n >= 5, "the specification's order examples were not found"


def test_the_adapter_maps_every_order_status_of_the_specification():
    from tradewind.live.alpaca import STATUS

    enum = set(SPEC["components"]["schemas"]["OrderStatus"]["enum"])
    assert enum <= set(STATUS), f"statuses the adapter does not map: {sorted(enum - set(STATUS))}"
    assert set(STATUS) <= enum, f"statuses the specification does not know: {sorted(set(STATUS) - enum)}"


def test_the_adapter_reads_the_examples_of_account_positions_and_fills():
    from tradewind.live.alpaca import AlpacaAdapter

    exs = _resolved_examples("/v2/account") or _examples("/v2/account")
    assert exs
    position = SPEC["components"]["schemas"]["Position"].get("examples") or SPEC["components"]["schemas"]["Position"].get("example")
    answers = {"/v2/account": exs[0], "/v2/positions": position if isinstance(position, list) else [position] if position else []}

    def transport(method, url, headers, body, timeout):
        import urllib.parse as up

        p = up.urlsplit(url).path
        return HttpResponse(200, json.dumps(answers[p]))

    rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=transport)
    a = AlpacaAdapter(rest, environ={})
    cash, equity = a.fetch_account()
    assert cash is not None and equity is not None
    assert isinstance(a.fetch_positions(), list)
