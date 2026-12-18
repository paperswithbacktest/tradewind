"""Webull's adapter against the OpenAPI definitions embedded in the Markdown reference pages of
developer.webull.com (Account List, Account Balance, Account Positions, Place Order, Replace
Order, Cancel Order, Open Orders, Order Detail, Order History), merged by
``tools/fetch_broker_specs.py`` into one file whose SHA-256 it prints.

Two header parameters are listed as required by every page yet are not sent by design:
``x-app-secret`` ("the secret only computes the signature: it is never sent", Signature page) and
``x-access-token`` (only when two-factor authentication is on). They are made optional here, and
and the capitalised JSON Schema types are lower-cased: those are the only changes made to the file.
"""

from __future__ import annotations

import copy
import glob
import json
import os

import pytest
from broker_contract import BrokerContract
from spec_contract import RecordingTransport, SpecChecker, load_spec
from test_live_webull import ACCOUNT, APP_KEY, APP_SECRET, FIX, TOKEN, WebullHarness, counter_nonce

from tradewind.live.rest import SecretSet
from tradewind.live.webull import PAPER_URL, WebullAdapter, make_client


def _lower_types(node):
    """The pages write JSON Schema types capitalised (``"type": "String"``), which no validator reads:
    lower-cased, the one mechanical repair made to the file."""
    if isinstance(node, dict):
        for k, v in list(node.items()):
            if k == "type" and isinstance(v, str):
                node[k] = v.lower()
            else:
                _lower_types(v)
    elif isinstance(node, list):
        for v in node:
            _lower_types(v)


SPEC = copy.deepcopy(load_spec("webull-reference-openapi.json"))
_lower_types(SPEC)
for _path in SPEC["paths"].values():
    for _op in _path.values():
        for _p in _op.get("parameters", []):
            if _p["name"] in ("x-app-secret", "x-access-token"):
                _p["required"] = False
HOST = PAPER_URL.split("//", 1)[1]


def checker() -> SpecChecker:
    return SpecChecker(SPEC, {"api.webull.com": "api.sandbox.webull.com"})   # production = the same paths


class SpecHarness(WebullHarness):
    created: list = []  # noqa: RUF012

    def make_adapter(self, base_url):
        self.recorder = RecordingTransport(self.venue.transport, checker(), check_responses=False)
        SpecHarness.created.append(self)
        rest = make_client(SecretSet(app_key=APP_KEY, app_secret=APP_SECRET, access_token=TOKEN), base_url=base_url,
                           transport=self.recorder, sleep=self.slept.append, rate_limit=(1000, 1.0),
                           nonce=counter_nonce())
        return WebullAdapter(rest, live=self.live, limits=self.limits, environ=self.environ, account_id=ACCOUNT,
                             sleep=self.slept.append, **self.kw)


class TestWebullRequestsAreValidBySpec(BrokerContract):
    """Every request of the whole contract suite, checked against the reference pages."""

    @pytest.fixture
    def factory(self):
        SpecHarness.created = []
        yield SpecHarness
        for h in SpecHarness.created:
            h.recorder.assert_clean()

    def test_client_id_reaches_the_broker(self, h):
        h.adapter.place(h.request("c-1", 10))
        assert 0 < len(json.loads(h.orders_sent()[0])["new_orders"][0]["client_order_id"]) <= 32


FIXTURES = [  # (file, method, path)
    ("accounts.json", "GET", "/trading/accounts/list"),
    ("balances.json", "GET", "/trading/assets/balances/get"),
    ("positions.json", "GET", "/trading/assets/positions/list"),
    ("order.json", "GET", "/trading/orders/get"),
    ("place_ok.json", "POST", "/trading/orders/place"),
]
HEADERS = {k: "x" for k in ("x-app-key", "x-timestamp", "x-signature-version", "x-signature-algorithm",
                            "x-signature-nonce", "x-version", "x-signature")}


@pytest.mark.parametrize("name,method,path", FIXTURES)
def test_every_fixture_file_is_a_valid_answer(name, method, path):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        body = json.load(fh)["body"]
    c = checker()
    q = "?account_id=A&client_order_id=B" if method == "GET" and "orders" in path else "?account_id=A" if method == "GET" and "accounts/list" not in path else ""
    c.response(method, f"https://{HOST}{path}{q}", HEADERS, b"{}" if method == "POST" else None, 200,
               json.dumps(body), {"Content-Type": "application/json"})


def test_every_fixture_file_is_covered():
    named = {f[0] for f in FIXTURES} | {"error_401.json", "error_417.json", "error_417_not_present.json"}
    assert {os.path.basename(p) for p in glob.glob(os.path.join(FIX, "*.json"))} <= named
