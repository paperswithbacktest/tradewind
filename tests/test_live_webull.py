"""Webull (tradewind.live.webull), without the network and without a key.

The venue below is a small in-memory Webull speaking the shapes of the documentation
(``tests/fixtures/webull`` are hand-written from developer.webull.com, not recorded). It **checks
the signature of every request** with the documented algorithm, runs the broker contract
(``broker_contract.py``) and the Webull specifics: the worked example of the "Signature" page,
the side chosen from the position, the lookup by ``client_order_id`` ("Order not present"),
executions priced from the average price, and the error paths that must end in a typed error or a
message, never a silent fallback.
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import OrderRequest, Rejected
from tradewind.live.rest import (
    CANCELED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    RestError,
    SecretSet,
    client_token,
)
from tradewind.live.webull import (
    DEFAULT_RATE,
    LIVE_URL,
    PAPER_URL,
    STATUS,
    WebullAdapter,
    WebullFormatError,
    credentials,
    make_client,
    make_signer,
    order_of,
    parse_order,
    signature,
)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "webull")
APP_KEY = "SENTINEL-webull-app-key-0123456789ab"
APP_SECRET = "SENTINEL-webull-app-secret-0123456789"
TOKEN = "SENTINEL-webull-2fa-token-0123456789"
ACCOUNT = "LOJOQITOD49R6G9BPQM489CISA"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return json.load(fh)["body"]


def counter_nonce():
    n = itertools.count(1)
    return lambda: f"nonce{next(n):06d}"


def tok(client_id: str) -> str:
    return client_token(client_id)


class Venue(BaseVenue):
    """A Webull that answers from memory, and verifies the signature of every request."""

    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.accounts = fixture("accounts.json")
        self.positions = fixture("positions.json")
        self.bad_signatures = 0
        self.headers_seen: list[dict] = []

    def by_client(self, client_id):
        return self.orders[tok(client_id)]

    def _verified(self, method, url, headers, body) -> bool:
        parts = urllib.parse.urlsplit(url)
        want = signature(parts.path, dict(urllib.parse.parse_qsl(parts.query)), body.decode() if body else None,
                         app_key=APP_KEY, app_secret=APP_SECRET, host=parts.netloc, timestamp=headers["x-timestamp"],
                         nonce=headers["x-signature-nonce"])
        return headers.get("x-signature") == want and headers.get("x-app-key") == APP_KEY

    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        self.headers_seen.append(dict(headers))
        if not self._verified(method, url, headers, body):
            self.bad_signatures += 1
            return ok(fixture("error_401.json"), 401)
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"error_code": "TOO_MANY_REQUESTS", "message": "slow"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"error_code": "FORBIDDEN", "message": f"no {APP_SECRET} {TOKEN} {APP_KEY}"}, 403)
        q = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path
        if path == "/trading/accounts/list":
            return ok(self.accounts)
        if q.get("account_id", ACCOUNT) != ACCOUNT and method == "GET":
            return ok({"error_code": "ACCOUNT_ACCESS_DENIED", "message": "Invalid account or insufficient permissions"}, 403)
        if path == "/trading/assets/balances/get":
            return ok(fixture("balances.json"))
        if path == "/trading/assets/positions/list":
            return ok(self.positions)
        if path == "/trading/orders/get":
            o = self.orders.get(q.get("client_order_id", ""))
            if o is None:
                return ok(fixture("error_417_not_present.json"), 417)
            return ok({"client_order_id": o["client_order_id"], "combo_type": "NORMAL", "orders": [o]})
        if path in ("/trading/orders/open-orders/list", "/trading/orders/historical-orders/list"):
            live = path.endswith("open-orders/list")
            rows = [o for o in self.orders.values() if (o["status"] in ("SUBMITTED", "PENDING", "PARTIAL_FILLED")) == live]
            page = int(q.get("pagination_key", "0") or 0)
            chunk = rows[page * 2:(page + 1) * 2]
            out = {"data": [{"client_order_id": o["client_order_id"], "combo_type": "NORMAL", "orders": [o]} for o in chunk]}
            if (page + 1) * 2 < len(rows):
                out["pagination_key"] = str(page + 1)
            return ok(out)
        if method == "POST" and path == "/trading/orders/place":
            return self._post(json.loads(body))
        if method == "POST" and path == "/trading/orders/cancel":
            req = json.loads(body)
            if req["client_order_id"] not in self.orders:
                return ok(fixture("error_417_not_present.json"), 417)
            return ok({"client_order_id": req["client_order_id"]})
        return ok({"error_code": "NOT_FOUND", "message": f"no route {method} {path}"}, 404)

    def _post(self, req):
        self.posted.append(json.dumps(req))
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(req)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" {APP_SECRET}"
            return ok({"error_code": "INVALID_PARAMETER", "message": msg}, 417)
        if self._echo:
            return ok({"error_code": "FORBIDDEN", "message": f"no {TOKEN}"}, 403)
        o = self._make(req)
        return ok({**fixture("place_ok.json"), "client_order_id": o["client_order_id"]})

    def _make(self, req):
        new = req["new_orders"][0]
        row = copy.deepcopy(fixture("order.json")["orders"][0])
        row.update(client_order_id=new["client_order_id"], symbol=new["symbol"], side=new["side"],
                   order_type=new["order_type"], time_in_force=new["time_in_force"], total_quantity=new["quantity"],
                   filled_quantity="0", status="SUBMITTED", order_id="W" + str(len(self.orders) + 1))
        for k in ("limit_price", "stop_price"):
            if k in new:
                row[k] = new[k]
        self.orders[new["client_order_id"]] = row
        return row

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        total = float(o["total_quantity"])
        cum = round(total * fraction, 8)
        done = float(o["filled_quantity"])
        if cum <= done:
            return
        avg = (float(o.get("filled_price", 0)) * done + price * (cum - done)) / cum
        o.update(filled_quantity=f"{cum:g}", filled_price=f"{avg:.10g}",
                 status="FILLED" if cum >= total else "PARTIAL_FILLED", filled_time_at="2026-12-11T14:31:00.000Z")


class WebullHarness(BaseHarness):
    secrets = (APP_KEY, APP_SECRET, TOKEN)
    real_hosts = ("//api.webull.com",)               # the test environment is //api.sandbox.webull.com
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "webull.com"
    symbol = "MSFT"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(app_key=APP_KEY, app_secret=APP_SECRET, access_token=TOKEN), base_url=base_url,
                           transport=self.venue.transport, sleep=self.slept.append, rate_limit=(1000, 1.0),
                           nonce=counter_nonce())
        return WebullAdapter(rest, live=self.live, limits=self.limits, environ=self.environ, account_id=ACCOUNT,
                             sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_client(client_id)["status"] = "CANCELLED"


class TestWebullContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return WebullHarness

    def test_client_id_reaches_the_broker(self, h):
        """The id sent is a deterministic hash of ours (32 characters at most)."""
        h.adapter.place(h.request("c-1", 10))
        sent = json.loads(h.orders_sent()[0])["new_orders"][0]["client_order_id"]
        assert sent == tok("c-1") and len(sent) <= 32


# --------------------------------------------------------------------------------------------- #
# The signature                                                                                 #
# --------------------------------------------------------------------------------------------- #
def test_signature_matches_the_documented_worked_example():
    got = signature("/trade/place_order", {"a1": "webull", "a2": "123", "a3": "xxx", "q1": "yyy"},
                    '{"k1":123,"k2":"this is the api request body","k3":true,"k4":{"foo":[1,2]}}',
                    app_key="776da210ab4a452795d74e726ebd74b6", app_secret="0f50a2e853334a9aae1a783bee120c1f",
                    host="api.webull.com", timestamp="2022-01-04T03:55:31Z", nonce="48ef5afed43d4d91ae514aaeafbc29ba")
    assert got == "WmKFpDtQMSUhCYjmgA66EX5dQo+pS4qOwu3Kl0tb6KU="


def test_every_request_is_signed_and_the_secret_is_never_sent():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    h.adapter.snapshot(full_sync=True)
    assert h.venue.bad_signatures == 0 and h.venue.headers_seen
    for hd in h.venue.headers_seen:
        assert hd["x-version"] == "v3" and hd["x-signature-algorithm"] == "HMAC-SHA256" and hd["x-signature-version"] == "1.0"
        assert hd["x-access-token"] == TOKEN
        assert APP_SECRET not in json.dumps(hd) and not any(k.lower() == "x-app-secret" for k in hd)
    nonces = [hd["x-signature-nonce"] for hd in h.venue.headers_seen]
    assert len(set(nonces)) == len(nonces), "a fresh nonce for each request"


def test_a_signature_over_a_changed_body_is_refused_by_the_venue():
    h = WebullHarness()
    sign = make_signer(counter_nonce())
    from tradewind.live.rest import PreparedRequest
    req = PreparedRequest("POST", PAPER_URL + "/trading/orders/place", "/trading/orders/place", "", b'{"a":1}')
    headers = sign(req, SecretSet(app_key=APP_KEY, app_secret=APP_SECRET), 1_700_000_000)
    assert headers["x-timestamp"] == "2023-11-14T22:13:20Z"
    assert h.venue._verified("POST", req.url, headers, b'{"a":1}')
    assert not h.venue._verified("POST", req.url, headers, b'{"a":2}')


def test_without_a_token_no_token_header_is_sent():
    h = WebullHarness()
    h.adapter.rest.auth.secrets.update("access_token", "")
    h.adapter.connect()
    assert all("x-access-token" not in hd for hd in h.venue.headers_seen)


def test_credentials_token_is_optional():
    assert credentials({"WEBULL_APP_KEY": "k", "WEBULL_APP_SECRET": "s"}).get("access_token") == ""
    assert credentials({"WEBULL_APP_KEY": "k", "WEBULL_APP_SECRET": "s", "WEBULL_ACCESS_TOKEN": "t"}).get("access_token") == "t"
    with pytest.raises(AdapterError) as e:
        credentials({})
    assert "WEBULL_APP_KEY" in str(e.value) and "WEBULL_APP_SECRET" in str(e.value)


def test_default_endpoint_and_rate():
    assert PAPER_URL == "https://api.sandbox.webull.com" and DEFAULT_RATE == (2, 2.0)
    assert make_client(credentials({"WEBULL_APP_KEY": "k", "WEBULL_APP_SECRET": "s"})).base_url == PAPER_URL


# --------------------------------------------------------------------------------------------- #
# Session and account                                                                           #
# --------------------------------------------------------------------------------------------- #
def test_account_choice():
    h = WebullHarness()
    h.adapter.account_id = None
    h.venue.accounts = fixture("accounts.json") + [{"account_id": "CRYPTOID", "account_class": "CRYPTO"}]
    h.adapter.connect()
    assert h.adapter.account_id == ACCOUNT, "a crypto account is not a stock account"
    h = WebullHarness()
    h.adapter.account_id = None
    h.venue.accounts = fixture("accounts.json") + [{"account_id": "MARGINID", "account_class": "INDIVIDUAL_MARGIN"}]
    with pytest.raises(AdapterError) as e:
        h.adapter.connect()
    assert "WEBULL_ACCOUNT_ID" in str(e.value)
    h = WebullHarness()
    h.adapter.account_id = "10010048"                          # the number shown in the app, not the account_id
    with pytest.raises(AdapterError) as e:
        h.adapter.connect()
    assert "account_id" in str(e.value)


def test_401_on_connect_names_the_likely_causes():
    script = Script(ok(fixture("error_401.json"), 401))
    rest = make_client(SecretSet(app_key=APP_KEY, app_secret=APP_SECRET), transport=script, sleep=lambda s: None)
    a = WebullAdapter(rest, environ={}, sleep=lambda s: None)
    with pytest.raises(RestError) as e:
        a.connect()
    assert e.value.status == 401 and "THIS environment" in str(e.value) and APP_SECRET not in str(e.value)


def test_production_url_is_refused_without_both_keys():
    for live, env in ((False, {}), (True, {}), (False, {"TRADEWIND_WEBULL_LIVE": "1"})):
        h = WebullHarness(live=live, environ=env, base_url=LIVE_URL)
        with pytest.raises(AdapterError):
            h.adapter.connect()
        assert h.venue.requests == []


# --------------------------------------------------------------------------------------------- #
# Orders                                                                                        #
# --------------------------------------------------------------------------------------------- #
@pytest.mark.parametrize("position,qty,side", [(0, 5, "BUY"), (0, -5, "SHORT"), (10, -5, "SELL"), (-10, 5, "BUY")])
def test_the_side_follows_the_position(position, qty, side):
    h = WebullHarness()
    h.venue.positions = [{"symbol": "MSFT", "instrument_type": "EQUITY", "quantity": str(position), "cost_price": "200"}] if position else []
    h.adapter.connect()
    h.adapter.place(h.request("c-1", qty))
    assert json.loads(h.orders_sent()[0])["new_orders"][0]["side"] == side


def test_orders_that_cross_zero_fractions_and_unknown_tif_are_refused_locally():
    h = WebullHarness()
    h.adapter.connect()
    for req in (h.request("c-1", -15, symbol="AAPL"),          # the position is +1: this sale crosses zero
                h.request("c-2", 1.5), h.request("c-3", 1, tif="IOC")):
        h.adapter.place(req)
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 3 and h.orders_sent() == []


def test_body_of_a_stop_limit_order():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10, order_type="STP LMT", limit_price=199.5, stop_price=200, tif="GTC"))
    body = json.loads(h.orders_sent()[0])
    o = body["new_orders"][0]
    assert body["account_id"] == ACCOUNT and o["combo_type"] == "NORMAL" and o["instrument_type"] == "EQUITY"
    assert (o["order_type"], o["limit_price"], o["stop_price"], o["time_in_force"]) == ("STOP_LOSS_LIMIT", "199.5", "200", "GTC")
    assert (o["market"], o["entrust_type"], o["support_trading_session"], o["quantity"]) == ("US", "QTY", "CORE", "10")
    h.adapter.place(h.request("c-2", 10, order_type="LMT"))        # no limit price
    assert len(h.orders_sent()) == 1 and of_type(drain_all(h.adapter), Rejected)


def test_a_417_is_a_refusal_with_the_code_and_the_words():
    h = WebullHarness()
    h.adapter.connect()
    h.reject_next("The current period does not support placing night orders")
    h.adapter.place(h.request("c-1", 10))
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 1 and "INVALID_PARAMETER" in rej[0].reason and "night orders" in rej[0].reason
    assert "UNCONFIRMED" not in rej[0].reason


def test_an_answer_that_is_not_ours_is_ambiguous_and_looked_up():
    script = Script(ok(fixture("positions.json")), ok({"order_id": "X"}), ok(fixture("error_417_not_present.json"), 417))
    rest = make_client(SecretSet(app_key=APP_KEY, app_secret=APP_SECRET), transport=script, sleep=lambda s: None,
                       rate_limit=(1000, 1.0))
    a = WebullAdapter(rest, account_id=ACCOUNT, environ={}, poll_every=0.0, sleep=lambda s: None)
    a._connected = True
    a.place(OrderRequest("c-1", "MSFT", 10.0))
    rej = of_type(drain_all(a), Rejected)
    assert len(rej) == 1 and "UNCONFIRMED" in rej[0].reason
    assert [p for m, p in script.paths].count("/trading/orders/get") == 1 and script.count("POST") == 1


def test_order_not_present_is_none_but_other_errors_propagate():
    h = WebullHarness()
    h.adapter.connect()
    assert h.adapter._detail("never-created") is None
    h.venue._echo = True
    with pytest.raises(RestError):
        h.adapter._detail("never-created")


def test_cancel_sends_the_client_order_id():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    h.adapter.cancel("c-1")
    assert h.venue.requests[-1][0] == "POST" and h.venue.requests[-1][1].endswith("/trading/orders/cancel")


@pytest.mark.parametrize("status,expected", [("PENDING", WORKING), ("SUBMITTED", WORKING), ("PARTIAL_FILLED", PARTIAL),
                                             ("FILLED", FILLED), ("CANCELLED", CANCELED), ("FAILED", REJECTED)])
def test_status_table(status, expected):
    assert STATUS[status] == expected
    row = copy.deepcopy(fixture("order.json")["orders"][0])
    row["status"] = status
    assert parse_order(row, "c-1").status == expected


def test_unknown_status_and_malformed_orders_are_errors():
    row = copy.deepcopy(fixture("order.json")["orders"][0])
    for change in ({"status": "ZZZ"}, {"client_order_id": ""}, {"total_quantity": "x"}):
        with pytest.raises(WebullFormatError):
            parse_order({**row, **change}, "c-1")
    with pytest.raises(WebullFormatError):
        order_of({"orders": []})
    with pytest.raises(WebullFormatError):
        order_of({"orders": "x"})
    with pytest.raises(WebullFormatError):
        order_of({"orders": [row, row]})
    assert parse_order({**row, "status": "FAILED"}, "c-1").reason


def test_two_partial_fills_between_polls_are_one_execution_at_their_average():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.fill("c-1", 0.2, 100.0)
    h.fill("c-1", 0.5, 103.0)
    first = [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]
    assert [e.quantity for e in first] == [5.0] and first[0].price == pytest.approx(101.8)
    h.fill("c-1", 1.0, 110.0)
    second = [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]
    assert [e.quantity for e in second] == [5.0] and second[0].price == pytest.approx(110.0)


def test_a_fill_without_a_price_is_an_error_not_a_zero():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    o = h.venue.by_client("c-1")
    o.update(filled_quantity="10", status="FILLED")
    with pytest.raises(WebullFormatError):
        h.adapter._fills_of(o, "c-1")


# --------------------------------------------------------------------------------------------- #
# Account, positions, listings                                                                  #
# --------------------------------------------------------------------------------------------- #
def test_balances_and_positions_shapes_are_checked():
    h = WebullHarness()
    h.adapter.connect()
    assert h.adapter.fetch_account() == (pytest.approx(485705.0), pytest.approx(727687.04))
    assert h.adapter.fetch_positions() == [("AAPL", 1.0, 11.12)]
    h.venue.positions = [{"symbol": "X", "instrument_type": "OPTION", "quantity": "1"},
                         {"symbol": "XYZ", "instrument_type": "EQUITY", "quantity": "-3", "cost_price": "9.5"}]
    assert h.adapter.fetch_positions() == [("XYZ", -3.0, 9.5)]
    h.venue.positions = {"positions": []}
    with pytest.raises(WebullFormatError):
        h.adapter.fetch_positions()
    script = Script(ok({"total_cash_balance": "1"}))
    a = WebullAdapter(make_client(SecretSet(app_key=APP_KEY, app_secret=APP_SECRET), transport=script,
                                  rate_limit=(1000, 1.0)), account_id=ACCOUNT, environ={})
    with pytest.raises(WebullFormatError):
        a.fetch_account()
    a.rest.transport = Script(ok({**fixture("balances.json"), "total_asset_currency": "EUR"}))
    with pytest.raises(WebullFormatError):
        a.fetch_account()


def test_open_orders_are_read_page_by_page_and_only_ours():
    h = WebullHarness()
    h.adapter.connect()
    for i in range(5):
        h.adapter.place(h.request(f"c-{i}", 10))
    h.venue._make({"new_orders": [{"client_order_id": "foreign", "symbol": "AAPL", "side": "BUY", "order_type": "MARKET",
                                   "time_in_force": "DAY", "quantity": "1"}]})
    got = h.adapter.fetch_open_orders()
    assert len(got) == 5, "five of ours over three pages, the foreign one ignored"
    pages = [u for m, u in h.venue.requests if "open-orders" in u]
    assert len(pages) >= 3


def test_a_listing_that_is_not_the_documented_shape_is_an_error():
    h = WebullHarness()
    h.adapter.connect()
    for bad in ({"data": "x"}, {"data": [{"orders": "x"}]}, []):
        h.adapter.rest.transport = Script(ok(bad))
        with pytest.raises(WebullFormatError):
            h.adapter._pages("/trading/orders/open-orders/list", {"account_id": ACCOUNT})


def test_state_file_lets_a_restart_follow_the_open_order(tmp_path):
    state = str(tmp_path / "state.json")
    h = WebullHarness(state_path=state)
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    again = WebullHarness(state_path=state)
    again.venue = h.venue
    again.adapter = again.make_adapter(PAPER_URL)
    again.adapter.connect()
    assert [o.client_id for o in again.adapter.snapshot().open_orders] == ["c-1"]
    text = (tmp_path / "state.json").read_text()
    assert "SENTINEL" not in text and tok("c-1") in text


def test_fills_since_read_history_and_open_orders_and_ignore_foreign_ones():
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.fill("c-1", 1.0, 215.0)
    h.venue._make({"new_orders": [{"client_order_id": "foreign", "symbol": "AAPL", "side": "BUY", "order_type": "MARKET",
                                   "time_in_force": "DAY", "quantity": "3"}]})
    h.venue.orders["foreign"].update(filled_quantity="3", filled_price="10", status="FILLED")
    snap = h.adapter.snapshot(full_sync=True)
    assert [(e.client_id, e.quantity) for e in snap.executions] == [("c-1", 10.0)]
    hist = next(u for m, u in h.venue.requests if "historical-orders" in u)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(hist).query))
    assert q["start_time"].endswith(".000Z") and q["end_time"].endswith(".000Z") and q["account_id"] == ACCOUNT


@pytest.mark.parametrize("price", [float("nan"), -5.0, 0.0])
def test_a_price_that_is_not_positive_and_finite_is_refused(price):
    h = WebullHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 1, order_type="LMT", limit_price=price))
    assert len(of_type(drain_all(h.adapter), Rejected)) == 1 and h.orders_sent() == []
