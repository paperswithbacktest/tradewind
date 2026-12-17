"""Tastytrade (tradewind.live.tastytrade), without the network and without a key.

The venue answers the shapes of the documentation (``tests/fixtures/tastytrade`` are hand-written
from developer.tastytrade.com, not recorded): the OAuth2 refresh (a JSON body, a 15-minute
token), the required ``User-Agent``, accounts, balances, positions, orders with their legs and
fills, and the error envelope.
"""

from __future__ import annotations

import copy
import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import Ack, Connection, Execution, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet
from tradewind.live.tastytrade import (
    LIVE_URL,
    PAPER_URL,
    USER_AGENT,
    TastytradeAdapter,
    TastytradeFormatError,
    credentials,
    fills_of,
    make_client,
    parse_order,
)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "tastytrade")
CLIENT_SECRET = "SENTINEL-tasty-client-secret-0123456789"
REFRESH = "SENTINEL-tasty-refresh-token-never-to-be-seen"
ACCESS = "SENTINEL-tasty-access-jwt-abcdef"
ACCOUNT = "5WX01234"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def token_answer():
    return ok({"access_token": ACCESS, "token_type": "Bearer", "expires_in": 900})


class Venue(BaseVenue):
    def __init__(self):
        super().__init__()
        self.positions = fixture("positions.json")
        self.orders: dict[int, dict] = {}
        self.token_calls: list[dict] = []
        self._n = 4000

    def by_ext(self, ext):
        return next(o for o in self.orders.values() if o["external-identifier"] == ext)

    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        if headers.get("User-Agent") != USER_AGENT:
            return ok("<html>unauthorized</html>", 401)
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        if path == "/oauth/token":
            req = json.loads(body)
            self.token_calls.append(req)
            if headers.get("Content-Type") != "application/json" or req != {"grant_type": "refresh_token",
                                                                           "refresh_token": REFRESH,
                                                                           "client_secret": CLIENT_SECRET}:
                return ok({"error": {"code": "invalid_credentials", "message": "Login failed."}}, 401)
            return token_answer()
        if headers.get("Authorization") != f"Bearer {ACCESS}":
            return ok({"error": {"code": "token_invalid", "message": "expired"}}, 401)
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"error": {"code": "rate_limited", "message": "slow"}}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"error": {"code": "x", "message": f"bad {REFRESH} {CLIENT_SECRET} {ACCESS}"}}, 403)
        base = f"/accounts/{ACCOUNT}"
        if path == "/customers/me/accounts":
            return ok(fixture("accounts.json"))
        if path == base + "/balances":
            return ok(fixture("balances.json"))
        if path == base + "/positions":
            return ok(self.positions)
        if method == "POST" and path == base + "/orders":
            return self._post(json.loads(body))
        if method == "GET" and path == base + "/orders/live":
            return ok({"data": {"items": list(self.orders.values())}, "context": path})
        if method == "GET" and path == base + "/orders":
            return ok({"data": {"items": list(self.orders.values())}, "context": path,
                       "pagination": {"per-page": 200, "page-offset": 0, "total-pages": 1}})
        if path.startswith(base + "/orders/"):
            o = self.orders.get(int(path.rsplit("/", 1)[1]))
            if o is None:
                return ok({"error": {"code": "not_found", "message": "Order not found"}}, 404)
            if method == "DELETE":
                o["status"] = "Cancel Requested"
            return ok({"data": o, "context": path})
        return ok({"error": {"code": "not_found", "message": f"no route {method} {path}"}}, 404)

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
                msg += f" {REFRESH} {ACCESS}"
            return ok({"error": {"code": "preflight_check_failure", "message": msg}}, 422)
        if self._echo:
            return ok({"error": {"code": "forbidden", "message": f"no {ACCESS}"}}, 403)
        o = self._make(req)
        return ok({"data": {"order": o, "warnings": [], "buying-power-effect": {}}, "context": "x"}, 201)

    def _make(self, req):
        self._n += 1
        o = copy.deepcopy(fixture("order.json"))
        leg = req["legs"][0]
        o.update(id=self._n, **{"external-identifier": req["external-identifier"], "order-type": req["order-type"]})
        o["legs"] = [{**leg, "remaining-quantity": leg["quantity"], "fills": []}]
        self.orders[self._n] = o
        return o

    def fill(self, ext, fraction, price):
        o = self.by_ext(ext)
        leg = o["legs"][0]
        total, remaining = leg["quantity"], leg["remaining-quantity"]
        cum = round(total * fraction)
        done = total - remaining
        if cum <= done:
            return
        leg["remaining-quantity"] = total - cum
        leg["fills"].append({"fill-id": f"f{len(leg['fills'])}", "ext-exec-id": "x", "quantity": str(cum - done),
                             "fill-price": f"{price:g}", "filled-at": f"2026-12-11T14:31:0{len(leg['fills'])}.000+00:00",
                             "destination-venue": "SIM"})
        o["status"] = "Filled" if cum >= total else "Live"


class TastytradeHarness(BaseHarness):
    secrets = (CLIENT_SECRET, REFRESH, ACCESS)
    real_hosts = ("//api.tastyworks.com",)
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "tastyworks.com"
    symbol = "MSFT"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(client_secret=CLIENT_SECRET, refresh_token=REFRESH), base_url=base_url,
                           transport=self.venue.transport, sleep=self.slept.append)
        return TastytradeAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                                 sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_ext(client_id)["status"] = "Cancelled"


class TestTastytradeContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return TastytradeHarness


def adapter_on(script, **kw):
    slept: list[float] = []
    rest = make_client(SecretSet(client_secret=CLIENT_SECRET, refresh_token=REFRESH), transport=script,
                       sleep=slept.append)
    a = TastytradeAdapter(rest, environ={}, poll_every=0.0, sleep=slept.append, account_number=ACCOUNT, **kw)
    a._connected = True
    return a, slept


def req(**kw):
    base = {"client_id": "c-1", "symbol": "MSFT", "quantity": 10.0}
    base.update(kw)
    return OrderRequest(**base)


class TestAuth:
    def test_the_token_call_is_json_with_the_user_agent_and_reused(self):
        h = TastytradeHarness()
        h.adapter.connect()
        h.adapter.snapshot()
        assert len(h.venue.token_calls) == 1

    def test_the_token_is_renewed_before_fifteen_minutes(self):
        now = [1000.0]
        script = Script(token_answer(), ok(fixture("balances.json")), token_answer(), ok(fixture("balances.json")))
        rest = make_client(SecretSet(client_secret=CLIENT_SECRET, refresh_token=REFRESH), transport=script,
                           clock=lambda: now[0])
        rest.get("/x")
        now[0] += 15 * 60 - 30
        rest.get("/x")
        assert [u.rsplit("/", 1)[1] for _m, u, _h, _b in script.calls].count("token") == 2

    def test_credentials_name_the_variables_and_take_an_optional_client_id(self):
        with pytest.raises(AdapterError) as e:
            credentials({"TASTYTRADE_CLIENT_SECRET": CLIENT_SECRET})
        assert "TASTYTRADE_REFRESH_TOKEN" in str(e.value) and CLIENT_SECRET not in str(e.value)
        s = credentials({"TASTYTRADE_CLIENT_SECRET": "a", "TASTYTRADE_REFRESH_TOKEN": "b", "TASTYTRADE_CLIENT_ID": "c"})
        assert s.get("client_id") == "c"

    def test_refused_credentials_name_the_causes_not_the_secrets(self):
        script = Script(ok({"error": {"code": "invalid_credentials", "message": f"Login failed {REFRESH}"}}, 401))
        rest = make_client(SecretSet(client_secret=CLIENT_SECRET, refresh_token=REFRESH), transport=script)
        with pytest.raises(RestError) as e:
            TastytradeAdapter(rest, environ={}).connect()
        assert REFRESH not in str(e.value) + e.value.body


class TestOrders:
    def adapter(self):
        h = TastytradeHarness()
        h.adapter.connect()
        return h.adapter

    def test_limit_buy_body(self):
        body = self.adapter().translate(req(order_type="LMT", limit_price=410.5))
        assert body == {"time-in-force": "Day", "order-type": "Limit", "source": "tradewind", "external-identifier": "c-1",
                        "legs": [{"instrument-type": "Equity", "symbol": "MSFT", "quantity": 10, "action": "Buy to Open"}],
                        "price": "410.5", "price-effect": "Debit"}

    def test_actions_follow_the_position(self):
        a = self.adapter()
        assert a.translate(req(symbol="AAPL", quantity=-50))["legs"][0]["action"] == "Sell to Close"
        assert a.translate(req(symbol="TSLA", quantity=5))["legs"][0]["action"] == "Buy to Close"
        assert a.translate(req(quantity=-5))["legs"][0]["action"] == "Sell to Open"
        stop = a.translate(req(quantity=-5, order_type="STP LMT", limit_price=99, stop_price=100, tif="GTC"))
        assert stop["stop-trigger"] == "100" and stop["price-effect"] == "Credit" and stop["time-in-force"] == "GTC"

    @pytest.mark.parametrize("kw,match", [
        ({"symbol": "AAPL", "quantity": -150}, "close the long"), ({"symbol": "TSLA", "quantity": 15}, "cover the short"),
        ({"quantity": 1.5}, "whole shares"), ({"tif": "OPG"}, "not offered"), ({"order_type": "MOC"}, "no Tastytrade"),
        ({"order_type": "LMT"}, "limit price"), ({"order_type": "STP"}, "stop price"),
    ])
    def test_refused_before_sending(self, kw, match):
        with pytest.raises(ValueError, match=match):
            self.adapter().translate(req(**kw))

    def test_parse_order_statuses_and_fills(self):
        o = fixture("order.json")
        assert parse_order(o, "c").status == "working"
        part = copy.deepcopy(o)
        part["legs"][0].update(**{"remaining-quantity": 40})
        assert parse_order(part, "c").status == "partial" and parse_order(part, "c").filled == 60
        assert parse_order({**o, "status": "Partially Removed"}, "c").status == "canceled"
        assert parse_order({**o, "status": "Rejected", "reject-reason": "x"}, "c").reason == "x"
        for bad in ({**o, "status": "Teleported"}, {**o, "id": None}, {**o, "legs": []}):
            with pytest.raises(TastytradeFormatError):
                parse_order(bad, "c")
        withfill = copy.deepcopy(o)
        withfill["legs"][0]["fills"] = [{"fill-id": "9", "quantity": "100", "fill-price": "175.2", "filled-at": "2026-12-11T14:31:00Z"}]
        (f,) = fills_of(withfill, "c")
        assert (f.exec_id, f.quantity, f.price) == ("4567:9", 100.0, 175.2)


class TestAccount:
    def test_snapshot(self):
        h = TastytradeHarness()
        h.adapter.connect()
        snap = h.adapter.snapshot()
        assert (snap.cash, snap.net_liquidation) == (25000.5, 53870.5)
        assert snap.positions == (("AAPL", 100.0, 288.7), ("TSLA", -10.0, 250.0))

    def test_several_accounts_need_a_choice(self):
        script = Script(ok({"data": {"items": [{"account": {"account-number": "A"}}, {"account": {"account-number": "B"}}]}}))
        rest = make_client(SecretSet(client_secret=CLIENT_SECRET, refresh_token=REFRESH, access_token=ACCESS), transport=script)
        rest.auth._expires = 1e18                                   # type: ignore[union-attr]
        with pytest.raises(AdapterError, match="2 accounts"):
            TastytradeAdapter(rest, environ={}).connect()

    def test_full_sync_finds_our_fills(self):
        h = TastytradeHarness(since=0)
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 10))
        drain_all(h.adapter)
        h.fill("twa-1", 1.0, 410.0)
        snap = h.adapter.snapshot(full_sync=True)
        assert [e.quantity for e in snap.executions] == [10.0]

    def test_an_unknown_direction_is_an_error(self):
        h = TastytradeHarness()
        h.venue.positions["data"]["items"][0]["quantity-direction"] = "Sideways"
        h.adapter.connect()
        assert h.adapter.snapshot().cash is None


class TestErrors:
    def test_a_422_is_a_refusal_with_the_reason(self):
        a, _ = adapter_on(Script(token_answer(), ok(fixture("positions.json")), ok(fixture("error_422.json"), 422)))
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "Insufficient buying power" in rej.reason and "UNCONFIRMED" not in rej.reason

    def test_a_429_without_retry_after_uses_the_backoff(self):
        a, slept = adapter_on(Script(token_answer(), ok({"error": {"code": "rate"}}, 429), ok(fixture("balances.json"))))
        assert a.fetch_account()[0] == 25000.5 and slept == [1.0]

    def test_a_timeout_on_an_order_is_looked_up_never_resent(self):
        script = Script(token_answer(), ok(fixture("positions.json")), TimeoutError("timed out"), ok({"data": {"items": []}}))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason and script.count("POST") == 2          # the token, then the order
        assert script.paths[-1] == ("GET", f"/accounts/{ACCOUNT}/orders/live")

    def test_a_5xx_on_an_order_is_found_by_its_external_identifier(self):
        found = {**fixture("order.json"), "external-identifier": "c-1", "legs": [{**fixture("order.json")["legs"][0],
                                                                                    "symbol": "MSFT", "quantity": 10,
                                                                                    "remaining-quantity": 10}]}
        script = Script(token_answer(), ok(fixture("positions.json")), ok({"error": {"code": "x"}}, 502),
                        ok({"data": {"items": [found]}}))
        a, _ = adapter_on(script)
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "4567"

    @pytest.mark.parametrize("answer", [ok("<html>", 201), ok({"data": {}}, 201), ok({"data": {"order": {"id": 1}}}, 201)])
    def test_a_malformed_answer_to_an_order_is_unconfirmed(self, answer):
        a, _ = adapter_on(Script(token_answer(), ok(fixture("positions.json")), answer, ok({"data": {"items": []}})))
        a.place(req())
        out = a.drain()
        assert of_type(out, Ack) == [] and "UNCONFIRMED" in of_type(out, Rejected)[0].reason

    def test_a_timeout_on_a_read_is_retried_then_typed(self):
        script = Script(token_answer(), TimeoutError("timed out"))
        a, _ = adapter_on(script)
        with pytest.raises(RestError) as e:
            a.fetch_account()
        assert e.value.status == 0

    def test_unreadable_balances_are_a_down_connection(self):
        a, _ = adapter_on(Script(token_answer(), ok({"data": {"cash-balance": "1"}})))
        assert a.snapshot().cash is None and any(isinstance(m, Connection) for m in a.drain())

    def test_production_needs_both_keys(self):
        rest = make_client(SecretSet(client_secret="a", refresh_token="b"), base_url=LIVE_URL, transport=Script(ok({})))
        with pytest.raises(AdapterError, match="production endpoint"):
            TastytradeAdapter(rest, live=True, environ={}).connect()

    def test_execution_from_a_fill(self):
        h = TastytradeHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.fill("c-1", 1.0, 410.0)
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert e.quantity == 10.0 and e.commission == 0.0
