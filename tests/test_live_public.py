"""Public (tradewind.live.public), without the network and without a key.

Public has **no paper environment**: the contract's "paper by default" tests are replaced here by
the preview-by-default rule (``docs/brokers.md``, rule 2): unarmed, the adapter reads and
previews through the broker's preflight endpoint and refuses to place; armed (``live=True`` and
``TRADEWIND_PUBLIC_LIVE=1``) it places. The venue is a small in-memory Public speaking the shapes
of the documentation (``tests/fixtures/publiccom`` are hand-written from public.com/api/docs and the
official SDK's models, not recorded). It runs the rest of the broker contract and the Public
specifics: the token exchange, the deterministic ``orderId``, executions from ``trades``, the
fresh-order 404, and the error paths.
"""

from __future__ import annotations

import copy
import json
import os
import urllib.parse
import uuid

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import Notice, OrderRequest, Rejected
from tradewind.live.public import (
    DEFAULT_RATE,
    LIVE_URL,
    STATUS,
    PublicAdapter,
    PublicFormatError,
    credentials,
    fills_of,
    make_client,
    order_uuid,
    parse_order,
)
from tradewind.live.rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    RestError,
    SecretSet,
)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "publiccom")
SECRET = "SENTINEL-public-secret-key-0123456789"
ACCESS = "SENTINEL-public-access-token-abcdef"
ACCOUNT = "5OX12345"
ARMED = {"TRADEWIND_PUBLIC_LIVE": "1"}


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


class Venue(BaseVenue):
    """A Public that answers from memory."""

    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.token_calls: list[dict] = []
        self.portfolio = fixture("portfolio.json")
        self.portfolio["positions"].append({"instrument": {"symbol": "MSFT", "name": "Microsoft", "type": "EQUITY"},
                                            "quantity": "100", "costBasis": {"unitCost": "200.00"}})
        self.preflights: list[dict] = []
        self.hide_fresh = False                    # a freshly placed order answers 404 until indexed

    def by_client(self, client_id):
        return self.orders[order_uuid(client_id)]

    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        path = parts.path
        if path == "/userapiauthservice/personal/access-tokens":
            req = json.loads(body)
            self.token_calls.append(req)
            if req.get("secret") != SECRET or "validityInMinutes" not in req:
                return ok(fixture("error_401.json"), 401)
            return ok({"accessToken": ACCESS})
        if headers.get("Authorization") != f"Bearer {ACCESS}":
            return ok(fixture("error_401.json"), 401)
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"error": "Too Many Requests", "message": "slow"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"error": "Forbidden", "message": f"no {ACCESS} {SECRET}"}, 403)
        g = "/userapigateway"
        base = f"{g}/trading/{ACCOUNT}"
        if method == "GET" and path == g + "/trading/account":
            return ok(fixture("accounts.json"))
        if method == "GET" and path == base + "/portfolio/v2":
            return ok(self.portfolio)
        if method == "POST" and path == base + "/preflight/single-leg":
            self.preflights.append(json.loads(body))
            return ok(fixture("preflight.json"))
        if method == "POST" and path == base + "/order":
            return self._post(json.loads(body))
        if method == "POST" and path == base + "/order/search":
            return ok({"orders": list(self.orders.values())})
        if path.startswith(base + "/order/"):
            oid = path.rsplit("/", 1)[1]
            o = self.orders.get(oid)
            if o is None or (self.hide_fresh and method == "GET"):
                return ok({"error": "Not Found", "message": "order not found"}, 404)
            return ok(o) if method == "GET" else ok({})
        return ok({"error": "Not Found", "message": f"no route {method} {path}"}, 404)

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
                msg += f" {SECRET}"
            return ok({"error": "Bad Request", "message": msg}, 400)
        if self._echo:
            return ok({"error": "Forbidden", "message": f"no {ACCESS}"}, 403)
        self._make(req)
        return ok({"orderId": req["orderId"]})

    def _make(self, req):
        row = copy.deepcopy(fixture("order.json"))
        row.update(orderId=req["orderId"], instrument=req["instrument"], side=req["orderSide"], type=req["orderType"],
                   quantity=req["quantity"], expiration=req["expiration"], status="NEW", filledQuantity="0")
        for k in ("limitPrice", "stopPrice"):
            if k in req:
                row[k] = req[k]
        self.orders[req["orderId"]] = row

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        total = float(o["quantity"])
        cum = round(total * fraction, 8)
        done = float(o["filledQuantity"])
        if cum <= done:
            return
        o.setdefault("trades", []).append({"instrument": o["instrument"], "quantity": f"{cum - done:g}", "price": f"{price:g}",
                                           "side": o["side"], "tradeId": f"t{len(o.get('trades', [])) + 1}",
                                           "timestamp": "2026-12-11T14:31:00Z"})
        o.update(filledQuantity=f"{cum:g}", status="FILLED" if cum >= total else "PARTIALLY_FILLED")


class PublicHarness(BaseHarness):
    """Armed by default: the contract's order tests need an adapter that places."""

    secrets = (SECRET, ACCESS)
    real_hosts = ("//api.public.com",)
    paper_url = live_url = LIVE_URL
    host = "public.com"
    symbol = "MSFT"

    def __init__(self, *, live=True, environ=None, **kw):
        super().__init__(live=live, environ=dict(ARMED) if environ is None else environ, **kw)

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(secret=SECRET), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append, rate_limit=(1000, 1.0))
        return PublicAdapter(rest, live=self.live, limits=self.limits, environ=self.environ, account_id=ACCOUNT,
                             sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_client(client_id)["status"] = "CANCELLED"


class TestPublicContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return PublicHarness

    # -- there is no paper environment: these two contract tests are replaced below ------------
    def test_default_mode_never_touches_production(self, h):
        pytest.skip("Public has no paper environment: see TestPreviewByDefault")

    def test_production_endpoint_needs_both_keys(self, factory):
        pytest.skip("Public has no paper environment: see TestPreviewByDefault")

    def test_client_id_reaches_the_broker(self, h):
        h.adapter.place(h.request("c-1", 10))
        assert json.loads(h.orders_sent()[0])["orderId"] == order_uuid("c-1")


class TestPreviewByDefault:
    """No paper environment: unarmed means read and preview, never place."""

    @pytest.mark.parametrize("live,env", [(False, {}), (True, {}), (False, ARMED), (True, {"TRADEWIND_PUBLIC_LIVE": "0"})])
    def test_unarmed_reads_previews_and_refuses_to_place(self, live, env):
        h = PublicHarness(live=live, environ=env)
        h.adapter.connect()
        assert not h.adapter.armed and h.adapter.mode == "preview"
        notes = [m.message for m in h.adapter.drain() if isinstance(m, Notice)]
        assert any("no paper environment" in n for n in notes)
        assert h.adapter.snapshot(full_sync=True).cash is not None, "reading is allowed"
        h.adapter.place(h.request("c-1", 10))
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and "TRADEWIND_PUBLIC_LIVE=1" in rej[0].reason
        assert h.orders_sent() == [] and not any(u.endswith("/order") for m, u in h.venue.requests if m == "POST")

    def test_preview_sends_the_preflight_and_never_an_order(self):
        h = PublicHarness(live=False, environ={})
        h.adapter.connect()
        out = h.adapter.preview(h.request("c-1", 10, order_type="LMT", limit_price=150.5))
        assert out["orderValue"] == "150.25" and out["buyingPowerRequirement"] == "150.25"
        body = h.venue.preflights[0]
        assert "orderId" not in body and body["orderType"] == "LIMIT" and body["limitPrice"] == "150.5"
        assert h.orders_sent() == [] and not any(u.endswith("/order") for m, u in h.venue.requests if m == "POST")
        with pytest.raises(ValueError):
            h.adapter.preview(h.request("c-2", -500))                 # more than held

    def test_both_keys_arm_it(self):
        h = PublicHarness(live=True, environ=ARMED)
        h.adapter.connect()
        assert h.adapter.armed and h.adapter.mode == "LIVE"
        h.adapter.place(h.request("c-1", 10))
        assert len(h.orders_sent()) == 1

    def test_default_adapter_is_unarmed(self):
        a = PublicAdapter(environ={"PUBLIC_SECRET_KEY": "k"})
        assert not a.armed and a.mode == "preview"
        assert make_client(credentials({"PUBLIC_SECRET_KEY": "k"})).base_url == LIVE_URL == "https://api.public.com"


# --------------------------------------------------------------------------------------------- #
# Authentication                                                                                #
# --------------------------------------------------------------------------------------------- #
def test_token_is_exchanged_once_and_renewed_before_it_expires():
    h = PublicHarness()
    clock = [1000.0]
    h.adapter.rest.clock = lambda: clock[0]
    h.adapter.connect()
    h.adapter.snapshot()
    assert len(h.venue.token_calls) == 1
    assert h.venue.token_calls[0] == {"validityInMinutes": 15, "secret": SECRET}
    clock[0] += 15 * 60 - 30                                    # inside the renewal margin
    h.adapter.snapshot()
    assert len(h.venue.token_calls) == 2


def test_a_401_renews_the_token_once():
    script = Script(ok({"accessToken": ACCESS}), ok(fixture("error_401.json"), 401), ok({"accessToken": ACCESS}),
                    ok(fixture("accounts.json")))
    rest = make_client(SecretSet(secret=SECRET), transport=script, sleep=lambda s: None)
    assert rest.get("/userapigateway/trading/account")["accounts"]
    assert [p for _, p in script.paths].count("/userapiauthservice/personal/access-tokens") == 2


def test_a_refused_secret_is_an_error_that_does_not_show_it():
    script = Script(ok(fixture("error_401.json"), 401))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=script, sleep=lambda s: None), environ={})
    with pytest.raises(RestError) as e:
        a.connect()
    assert e.value.status == 401 and SECRET not in str(e.value)
    script = Script(ok({"nope": 1}))
    rest = make_client(SecretSet(secret=SECRET), transport=script)
    with pytest.raises(RestError):
        rest.get("/userapigateway/trading/account")


def test_credentials_validity_and_rate():
    with pytest.raises(AdapterError) as e:
        credentials({})
    assert "PUBLIC_SECRET_KEY" in str(e.value)
    with pytest.raises(ValueError):
        make_client(SecretSet(secret="s"), validity_minutes=4)
    assert DEFAULT_RATE == (10, 1.0)


# --------------------------------------------------------------------------------------------- #
# Session, orders                                                                               #
# --------------------------------------------------------------------------------------------- #
def test_account_choice_and_permissions():
    h = PublicHarness()
    h.adapter.account_id = None
    h.adapter.connect()
    assert h.adapter.account_id == ACCOUNT
    accounts = fixture("accounts.json")
    accounts["accounts"].append({"accountId": "HY1", "accountType": "HIGH_YIELD"})
    accounts["accounts"].append({"accountId": "BR2", "accountType": "BROKERAGE", "tradePermissions": "RESTRICTED_CLOSE_ONLY"})
    script = Script(ok({"accessToken": ACCESS}), ok(accounts))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=script), environ={})
    with pytest.raises(AdapterError) as e:                       # two stock accounts, the cash-management one not counted
        a.connect()
    assert "PUBLIC_ACCOUNT_ID" in str(e.value)
    script = Script(ok({"accessToken": ACCESS}), ok(accounts))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=script), environ={"PUBLIC_ACCOUNT_ID": "BR2"})
    a.connect()
    assert any("RESTRICTED_CLOSE_ONLY" in m.message for m in a.drain() if isinstance(m, Notice))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=Script(ok({"accessToken": ACCESS}), ok(accounts))),
                      environ={}, account_id="nope")
    with pytest.raises(AdapterError):
        a.connect()


def test_order_id_is_a_deterministic_uuid_version_4():
    a = order_uuid("twa-2026-12-11-AAPL")
    assert a == order_uuid("twa-2026-12-11-AAPL") != order_uuid("twa-2026-12-11-MSFT")
    assert uuid.UUID(a).version == 4 and uuid.UUID(a).variant == uuid.RFC_4122
    own = str(uuid.uuid4())
    assert order_uuid(own) == own


def test_body_of_a_stop_limit_order_and_of_a_gtd_order():
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10, order_type="STP LMT", limit_price=199.5, stop_price=200))
    b = json.loads(h.orders_sent()[0])
    assert b["instrument"] == {"symbol": "MSFT", "type": "EQUITY"} and b["orderSide"] == "BUY"
    assert (b["orderType"], b["limitPrice"], b["stopPrice"], b["quantity"]) == ("STOP_LIMIT", "199.5", "200", "10")
    assert b["expiration"] == {"timeInForce": "DAY"}
    h.adapter.place(h.request("c-2", -5, tif="GTD", good_till=1_797_000_000 * 10**9))
    b = json.loads(h.orders_sent()[1])
    assert b["orderSide"] == "SELL" and b["expiration"] == {"timeInForce": "GTD", "expirationTime": "2026-12-11T14:40:00Z"}
    h.adapter.place(h.request("c-3", 10, order_type="LMT"))                 # no limit price
    assert len(h.orders_sent()) == 2 and of_type(drain_all(h.adapter), Rejected)


def test_what_cannot_be_expressed_is_refused_locally():
    h = PublicHarness()
    h.adapter.connect()
    for req in (h.request("c-1", -150),                       # holds 100: this sale would go short
                h.request("c-2", 1.5), h.request("c-3", 1, tif="GTC"), h.request("c-4", 1, tif="GTD")):
        h.adapter.place(req)
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 4 and h.orders_sent() == []


def test_a_400_is_a_refusal_with_the_brokers_words():
    h = PublicHarness()
    h.adapter.connect()
    h.reject_next("insufficient buying power")
    h.adapter.place(h.request("c-1", 10))
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 1 and "insufficient buying power" in rej[0].reason and "UNCONFIRMED" not in rej[0].reason


def test_an_answer_with_another_order_id_is_ambiguous_not_trusted():
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.current_position("MSFT")                       # the positions are read before the answer is replaced
    script = Script(ok({"orderId": "someone-else"}))
    h.adapter.rest.transport = script
    h.adapter.place(h.request("c-1", 10))
    out = of_type(drain_all(h.adapter), Rejected)
    assert len(out) == 1 and "UNCONFIRMED" in out[0].reason


def test_a_fresh_order_that_answers_404_stays_working_and_is_not_an_error():
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.venue.hide_fresh = True
    assert h.adapter.fetch_orders(list(h.adapter._working.values())) == []
    assert not [m for m in drain_all(h.adapter) if isinstance(m, (Rejected,))]
    h.venue.hide_fresh = False
    h.fill("c-1", 1.0, 100.0)
    assert [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]


def test_a_429_on_an_order_is_waited_out_then_a_refusal():
    script = Script(ok({"accessToken": ACCESS}), ok(fixture("portfolio.json")), ok({"error": "x", "message": "slow"}, 429))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=script, sleep=lambda s: None, rate_limit=(1000, 1.0)),
                      live=True, environ=ARMED, account_id=ACCOUNT, sleep=lambda s: None, poll_every=0.0)
    a._connected = True
    a.place(OrderRequest("c-1", "AAPL", 1.0))
    rej = of_type(drain_all(a), Rejected)
    assert len(rej) == 1 and "UNCONFIRMED" not in rej[0].reason
    assert script.count("POST") == 5          # the token, then the order once and three waited-out retries


@pytest.mark.parametrize("code,expected", [("NEW", WORKING), ("PARTIALLY_FILLED", PARTIAL), ("FILLED", FILLED),
                                           ("CANCELLED", CANCELED), ("REJECTED", REJECTED), ("EXPIRED", EXPIRED),
                                           ("PENDING_CANCEL", WORKING), ("QUEUED_CANCELLED", WORKING),
                                           ("PENDING_REPLACE", WORKING), ("REPLACED", CANCELED)])
def test_status_table(code, expected):
    assert STATUS[code] == expected
    assert parse_order({**fixture("order.json"), "status": code}, "c-1").status == expected


def test_unknown_status_and_malformed_orders_are_errors():
    row = fixture("order.json")
    for change in ({"status": "UNKNOWN"}, {"status": "NOPE"}, {"orderId": ""}, {"quantity": "x"}):
        with pytest.raises(PublicFormatError):
            parse_order({**row, **change}, "c-1")
    v = parse_order({**row, "side": "SELL", "status": "REJECTED", "rejectReason": "no shares"}, "c-1")
    assert v.quantity == -1.0 and v.reason == "no shares"


def test_executions_are_the_trades_of_the_order():
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.fill("c-1", 0.4, 100.0)
    h.fill("c-1", 1.0, 101.0)
    ex = [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]
    assert [(e.quantity, e.price) for e in ex] == [(4.0, 100.0), (6.0, 101.0)]
    assert ex[0].exec_id == f"{order_uuid('c-1')}:t1"
    row = {**fixture("order.json"), "trades": [{"quantity": "1", "price": "2"}]}
    with pytest.raises(PublicFormatError):
        fills_of(row, "c-1")
    with pytest.raises(PublicFormatError):
        fills_of({**row, "trades": "x"}, "c-1")
    assert fills_of(fixture("order.json"), "c-1") == []


# --------------------------------------------------------------------------------------------- #
# Account, positions, listings                                                                  #
# --------------------------------------------------------------------------------------------- #
def test_cash_and_value_come_from_the_portfolio():
    h = PublicHarness()
    h.adapter.connect()
    cash, total = h.adapter.fetch_account()
    assert cash == pytest.approx(4849.77) and total == pytest.approx(5000.02), "the CASH entry and the sum of the equity entries"
    h.venue.portfolio.update(cash="10", totalAccountValue="20")
    assert h.adapter.fetch_account() == (10.0, 20.0)
    h.venue.portfolio = {k: v for k, v in h.venue.portfolio.items() if k != "equity"}
    with pytest.raises(PublicFormatError):
        h.adapter.fetch_account()


def test_positions_skip_what_is_not_equity_and_shapes_are_checked():
    h = PublicHarness()
    h.adapter.connect()
    assert h.adapter.fetch_positions() == [("AAPL", 1.0, 150.23), ("MSFT", 100.0, 200.0)]
    h.venue.portfolio["positions"].append({"instrument": {"symbol": "X 261218C1", "name": "x", "type": "OPTION"},
                                           "quantity": "1"})
    assert len(h.adapter.fetch_positions()) == 2
    h.venue.portfolio["positions"] = "x"
    with pytest.raises(PublicFormatError):
        h.adapter.fetch_positions()


def test_open_orders_and_fills_since_are_ours_only_and_since_is_clamped_to_30_days():
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.venue._make({"orderId": "foreign", "instrument": {"symbol": "AAPL", "type": "EQUITY"}, "orderSide": "BUY",
                   "orderType": "MARKET", "quantity": "3", "expiration": {"timeInForce": "DAY"}})
    assert [o.client_id for o in h.adapter.fetch_open_orders()] == ["c-1"]
    h.fill("c-1", 1.0, 215.0)
    snap = h.adapter.snapshot(full_sync=True)
    assert [(e.client_id, e.quantity) for e in snap.executions] == [("c-1", 10.0)]


def test_search_body_is_clamped_and_a_bad_listing_is_an_error():
    script = Script(ok({"accessToken": ACCESS}), ok({"orders": []}), ok({"orders": "x"}))
    a = PublicAdapter(make_client(SecretSet(secret=SECRET), transport=script, rate_limit=(1000, 1.0)), account_id=ACCOUNT,
                      environ={}, clock_ns=lambda: 1_800_000_000 * 10**9)
    assert a.fetch_fills_since(0) == []
    sent = json.loads(script.calls[-1][3])
    assert sent == {"createdAfter": "2026-12-17T08:00:00Z"}, "29 days back at most: the API reaches back 30"
    with pytest.raises(PublicFormatError):
        a.fetch_open_orders()


def test_state_file_lets_a_restart_follow_the_open_order(tmp_path):
    state = str(tmp_path / "state.json")
    h = PublicHarness(state_path=state)
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    again = PublicHarness(state_path=state)
    again.venue = h.venue
    again.adapter = again.make_adapter(LIVE_URL)
    again.adapter.connect()
    assert [o.client_id for o in again.adapter.snapshot().open_orders] == ["c-1"]
    text = (tmp_path / "state.json").read_text()
    assert "SENTINEL" not in text and order_uuid("c-1") in text


def test_unarmed_cancel_sends_nothing():
    armed = PublicHarness()
    armed.adapter.connect()
    armed.adapter.place(armed.request("c-1", 10))
    drain_all(armed.adapter)
    h = PublicHarness(live=False, environ={})
    h.venue = armed.venue
    h.adapter = h.make_adapter(LIVE_URL)
    h.adapter.connect()
    h.adapter._working["c-1"] = __import__("tradewind.live.rest", fromlist=["_Working"])._Working("c-1", order_uuid("c-1"), "MSFT", 10.0)
    h.adapter.cancel("c-1")
    assert not any(m == "DELETE" for m, _ in h.venue.requests)
    assert any("not armed" in m.message for m in h.adapter.drain() if isinstance(m, Notice))


@pytest.mark.parametrize("price", [float("nan"), -5.0, 0.0, float("inf")])
def test_a_price_that_is_not_positive_and_finite_is_refused(price):
    h = PublicHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 1, order_type="LMT", limit_price=price))
    assert len(of_type(drain_all(h.adapter), Rejected)) == 1 and h.orders_sent() == []
