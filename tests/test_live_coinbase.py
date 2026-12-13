"""Coinbase Advanced Trade (tradewind.live.coinbase), without the network and without a key.

The venue below answers the REST shapes of the documentation (``tests/fixtures/coinbase`` are
hand-written from docs.cdp.coinbase.com, not recorded) and **checks the JWT** of every request
(the ``uri`` claim, the two-minute life, the key name), signed here with a stand-in for ES256 so
the tests need no cryptography package; one test signs with the real ES256 when it is installed.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.coinbase import (
    LIVE_URL,
    PAPER_URL,
    CoinbaseAdapter,
    CoinbaseFormatError,
    build_jwt,
    credentials,
    make_client,
    parse_order,
    product_of,
)
from tradewind.live.messages import Ack, Connection, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet, _Working

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "coinbase")
KEY_NAME = "organizations/SENTINEL-org/apiKeys/SENTINEL-coinbase-key-0001"
PEM = "-----BEGIN EC PRIVATE KEY-----\nSENTINELcoinbasePrivateKeyNeverToBeSeen0123456789\n-----END EC PRIVATE KEY-----\n"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def fake_sign(message: bytes, pem: str) -> bytes:
    """A stand-in for ES256 (64 bytes, keyed by the PEM): the venue recomputes it."""
    return hashlib.sha512(pem.encode() + message).digest()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Venue(BaseVenue):
    def __init__(self):
        super().__init__()
        self.accounts = fixture("accounts.json")
        self.accounts["accounts"][1]["available_balance"]["value"] = "1000"      # enough BTC to sell
        self.orders: dict[str, dict] = {}
        self.fills: list[dict] = []
        self.now = 1_765_470_000.0
        self._n = 0

    def by_client(self, client_id):
        return next(o for o in self.orders.values() if o["client_order_id"] == client_id)

    def _verify(self, method, url, headers):
        auth = headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return ok({"error": "unauthorized", "message": "no token"}, 401)
        head, payload, sig = auth[7:].split(".")
        header, claims = json.loads(_unb64(head)), json.loads(_unb64(payload))
        parts = urllib.parse.urlsplit(url)
        good = (_unb64(sig) == fake_sign(f"{head}.{payload}".encode(), PEM) and header.get("kid") == KEY_NAME
                and header.get("alg") == "ES256" and header.get("nonce") and claims.get("sub") == KEY_NAME
                and claims.get("iss") == "cdp" and claims["exp"] - claims["nbf"] == 120
                and claims.get("uri") == f"{method} {parts.netloc}{parts.path}")
        return None if good else ok({"error": "unauthorized", "message": "invalid jwt"}, 401)

    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        bad = self._verify(method, url, headers)
        if bad is not None:
            return bad
        parts = urllib.parse.urlsplit(url)
        path = parts.path.replace("/api/v3/brokerage", "", 1)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"error": "rate_limited", "message": "too many"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"error": "forbidden", "message": f"bad key {KEY_NAME} {PEM}"}, 403)
        if method == "GET" and path == "/accounts":
            return ok(self.accounts)
        if method == "GET" and path.startswith("/products/"):
            if path.endswith("/BTC-USD"):
                return ok(fixture("product_btc_usd.json"))
            return ok({"error": "NOT_FOUND", "message": "product not found"}, 404)
        if method == "POST" and path == "/orders":
            return self._post(json.loads(body))
        if method == "POST" and path == "/orders/batch_cancel":
            oid = json.loads(body)["order_ids"][0]
            o = self.orders.get(oid)
            if o is None or o["status"] != "OPEN":
                return ok({"results": [{"success": False, "failure_reason": "UNKNOWN_CANCEL_ORDER", "order_id": oid}]})
            return ok({"results": [{"success": True, "failure_reason": "UNKNOWN_CANCEL_FAILURE_REASON", "order_id": oid}]})
        if method == "GET" and path == "/orders/historical/batch":
            rows = list(self.orders.values())
            if "order_status" in query:
                rows = [o for o in rows if o["status"] == query["order_status"]]
            return ok({"orders": rows, "has_next": False, "cursor": ""})
        if method == "GET" and path == "/orders/historical/fills":
            rows = [f for f in self.fills if "order_ids" not in query or f["order_id"] == query["order_ids"]]
            return ok({"fills": rows, "cursor": ""})
        if method == "GET" and path.startswith("/orders/historical/"):
            o = self.orders.get(path.rsplit("/", 1)[1])
            return ok({"order": o}) if o else ok({"error": "NOT_FOUND", "message": "no order"}, 404)
        return ok({"error": "NOT_FOUND", "message": f"no route {method} {path}"}, 404)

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
                msg += f" {KEY_NAME} {PEM}"
            return ok({"success": False, "error_response": {"error": "INSUFFICIENT_FUND", "message": msg,
                                                            "new_order_failure_reason": "INSUFFICIENT_FUND"}})
        if self._echo:
            return ok({"error": "forbidden", "message": f"bad key {KEY_NAME}"}, 403)
        o = self._make(req)
        return ok({"success": True, "success_response": {"order_id": o["order_id"], "product_id": o["product_id"],
                                                         "side": o["side"], "client_order_id": o["client_order_id"]}})

    def _make(self, req):
        self._n += 1
        o = copy.deepcopy(fixture("order.json")["order"])
        o.update(order_id=f"ord-{self._n}", product_id=req["product_id"], side=req["side"],
                 client_order_id=req["client_order_id"], order_configuration=req["order_configuration"])
        self.orders[o["order_id"]] = o
        return o

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        total = float(next(iter(o["order_configuration"].values()))["base_size"])
        done = float(o["filled_size"])
        cum = round(total * fraction, 8)
        if cum <= done:
            return
        o.update(filled_size=f"{cum:g}", status="FILLED" if cum >= total else "OPEN", last_fill_time="2026-12-11T14:31:00Z")
        self.fills.append({**fixture("fills.json")["fills"][0], "entry_id": f"e-{len(self.fills)}", "order_id": o["order_id"],
                           "price": f"{price:g}", "size": f"{cum - done:g}", "side": o["side"],
                           "trade_time": f"2026-12-11T14:31:{len(self.fills):02d}Z"})


class CoinbaseHarness(BaseHarness):
    secrets = (KEY_NAME, PEM, "SENTINELcoinbasePrivateKeyNeverToBeSeen0123456789")
    real_hosts = ("//api.coinbase.com",)
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "coinbase.com"
    symbol = "BTC-USD"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(key_name=KEY_NAME, private_key=PEM), base_url=base_url,
                           transport=self.venue.transport, sleep=self.slept.append, sign=fake_sign,
                           clock=lambda: self.venue.now)
        return CoinbaseAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                               sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_client(client_id)["status"] = "CANCELLED"


class TestCoinbaseContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return CoinbaseHarness


# --------------------------------------------------------------------------------------------- #
def adapter_on(script, **kw):
    slept: list[float] = []
    rest = make_client(SecretSet(key_name=KEY_NAME, private_key=PEM), transport=script, sleep=slept.append,
                       sign=fake_sign)
    a = CoinbaseAdapter(rest, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a._connected = True
    return a, slept


def req(**kw):
    base = {"client_id": "c-1", "symbol": "BTC-USD", "quantity": 0.1}
    base.update(kw)
    return OrderRequest(**base)


class TestJwt:
    def test_claims_and_header(self):
        token = build_jwt("GET", LIVE_URL + "/accounts?limit=250", KEY_NAME, PEM, 1000.9, fake_sign, nonce="ab")
        head, payload, _sig = token.split(".")
        assert json.loads(_unb64(head)) == {"alg": "ES256", "kid": KEY_NAME, "nonce": "ab", "typ": "JWT"}
        assert json.loads(_unb64(payload)) == {"sub": KEY_NAME, "iss": "cdp", "nbf": 1000, "exp": 1120,
                                               "uri": "GET api.coinbase.com/api/v3/brokerage/accounts"}

    def test_a_new_token_and_nonce_for_every_request(self):
        script = Script(ok(fixture("accounts.json")))
        a, _ = adapter_on(script)
        a.rest.get("/accounts")
        a.rest.get("/accounts")
        tokens = [h["Authorization"] for _m, _u, h, _b in script.calls]
        assert tokens[0] != tokens[1]

    def test_the_private_key_is_not_in_the_request(self):
        script = Script(ok(fixture("accounts.json")))
        a, _ = adapter_on(script)
        a.rest.get("/accounts")
        (_m, url, headers, _b), = script.calls
        assert "SENTINELcoinbasePrivateKey" not in url + json.dumps(headers)

    def test_real_es256_when_cryptography_is_installed(self):
        crypto = pytest.importorskip("cryptography")
        del crypto
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

        from tradewind.live.coinbase import es256_sign

        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption()).decode()
        token = build_jwt("GET", LIVE_URL + "/accounts", "k", pem, 1000.0, es256_sign)
        head, payload, sig = token.split(".")
        raw = _unb64(sig)
        key.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                                f"{head}.{payload}".encode(), ec.ECDSA(hashes.SHA256()))

    def test_without_cryptography_the_error_names_the_extra(self, monkeypatch):
        import builtins

        real = builtins.__import__

        def no_crypto(name, *a, **k):
            if name.startswith("cryptography"):
                raise ImportError(name)
            return real(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", no_crypto)
        from tradewind.live.coinbase import es256_sign

        with pytest.raises(RestError, match=r"tradewind\[coinbase\]"):
            es256_sign(b"x", PEM)


class TestOrders:
    def harness(self):
        h = CoinbaseHarness()
        h.adapter.connect()
        return h

    def test_market_buy(self):
        p = self.harness().adapter.translate(req())
        assert p == {"client_order_id": "c-1", "product_id": "BTC-USD", "side": "BUY",
                     "order_configuration": {"market_market_ioc": {"base_size": "0.1"}}}

    def test_limit_gtc_ioc_fok_on_the_tick(self):
        a = self.harness().adapter
        assert a.translate(req(order_type="LMT", limit_price=50000.019, tif="GTC"))["order_configuration"] == \
            {"limit_limit_gtc": {"base_size": "0.1", "limit_price": "50000.01"}}
        assert "sor_limit_ioc" in a.translate(req(order_type="LMT", limit_price=1.0, tif="IOC"))["order_configuration"]
        assert "limit_limit_fok" in a.translate(req(order_type="LMT", limit_price=1.0, tif="FOK"))["order_configuration"]
        sell = a.translate(req(quantity=-0.1, order_type="LMT", limit_price=50000.011, tif="GTC"))
        assert sell["order_configuration"]["limit_limit_gtc"]["limit_price"] == "50000.02"

    def test_stop_limit_direction_follows_the_side(self):
        a = self.harness().adapter
        buy = a.translate(req(order_type="STP LMT", limit_price=51000, stop_price=50500, tif="GTC"))
        sell = a.translate(req(quantity=-0.1, order_type="STP LMT", limit_price=49000, stop_price=49500, tif="GTC"))
        assert buy["order_configuration"]["stop_limit_stop_limit_gtc"]["stop_direction"] == "STOP_DIRECTION_STOP_UP"
        assert sell["order_configuration"]["stop_limit_stop_limit_gtc"]["stop_direction"] == "STOP_DIRECTION_STOP_DOWN"

    @pytest.mark.parametrize("kw,match", [
        ({"quantity": 0.000001}, "minimum"),
        ({"order_type": "LMT", "tif": "GTC"}, "limit price"),
        ({"order_type": "LMT", "limit_price": 1.0}, "not offered"),
        ({"order_type": "STP"}, "no Coinbase counterpart"),
        ({"order_type": "MKT", "tif": "GTC"}, "immediate or cancel"),
        ({"symbol": "DOGE-EUR"}, "not a Coinbase product"),
        ({"quantity": -5000.0}, "cannot sell"),
    ])
    def test_what_coinbase_cannot_do_is_refused(self, kw, match):
        with pytest.raises(ValueError, match=match):
            self.harness().adapter.translate(req(**kw))

    def test_size_rounded_down_and_said(self):
        h = self.harness()
        assert h.adapter.translate(req(quantity=0.123456789123))["order_configuration"]["market_market_ioc"]["base_size"] == \
            "0.12345678"
        assert any("rounded down" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_a_disabled_product_is_refused(self):
        h = self.harness()
        h.adapter.product("BTC-USD")["blocked"] = True
        with pytest.raises(ValueError, match="not open"):
            h.adapter.translate(req())

    def test_product_ids(self):
        assert product_of("btc/usd") == product_of("BTC-USD") == "BTC-USD"

    def test_parse_order(self):
        o = fixture("order.json")["order"]
        v = parse_order(o, "c-1")
        assert (v.broker_id, v.quantity, v.status) == ("11111-00000-000000", 0.1, "working")
        assert parse_order({**o, "filled_size": "0.05"}, "c").status == "partial"
        assert parse_order({**o, "status": "FAILED", "reject_reason": "HOLD_FAILURE"}, "c").reason == "HOLD_FAILURE"
        for bad in ({**o, "status": "UNKNOWN_ORDER_STATUS"}, {**o, "order_id": ""}, {**o, "filled_size": "?"}):
            with pytest.raises(CoinbaseFormatError):
                parse_order(bad, "c")


class TestAccount:
    def test_balances_valued_and_an_unpriced_asset_named(self):
        h = CoinbaseHarness()
        h.venue.accounts["accounts"][1]["available_balance"]["value"] = "0.5"
        h.adapter.connect()
        snap = h.adapter.snapshot()
        assert snap.cash == 10000.0 and snap.positions == (("BTC-USD", pytest.approx(0.6), 0.0),)
        assert snap.net_liquidation == pytest.approx(10000 + 0.6 * 50000)
        assert any("XYZ" in n.message and "left out" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_the_sandbox_says_it_executes_nothing(self):
        h = CoinbaseHarness()
        h.adapter.connect()
        assert any("static responses" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_accounts_are_read_page_by_page(self):
        page1 = {**fixture("accounts.json"), "has_next": True, "cursor": "next-1"}
        page1["accounts"] = page1["accounts"][:1]
        page2 = {**fixture("accounts.json"), "has_next": False, "cursor": ""}
        page2["accounts"] = page2["accounts"][1:2]
        script = Script(ok(page1), ok(page2))
        a, _ = adapter_on(script)
        assert set(a._balances()) == {"USD", "BTC"}
        assert "cursor=next-1" in script.calls[1][1]

    def test_full_sync_finds_our_fills_and_an_adjusted_fill_is_a_notice(self):
        h = CoinbaseHarness(since=0)
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 10))
        drain_all(h.adapter)
        h.fill("twa-1", 1.0, 50000.0)
        h.venue.fills.append({**h.venue.fills[0], "entry_id": "rev-1", "trade_type": "REVERSAL"})
        snap = h.adapter.snapshot(full_sync=True)
        assert [e.exec_id for e in snap.executions] == ["e-0"]
        assert any("REVERSAL" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_open_orders_of_ours_after_a_restart(self):
        h = CoinbaseHarness()
        h.adapter.connect()
        h.adapter.place(h.request("twa-9", 1))
        h.venue._make({"product_id": "BTC-USD", "side": "BUY", "client_order_id": "someone-else",
                       "order_configuration": {"market_market_ioc": {"base_size": "0.01"}}})
        fresh = h.make_adapter(PAPER_URL)
        fresh.connect()
        assert [o.client_id for o in fresh.snapshot().open_orders] == ["twa-9"]

    def test_commission_reported(self):
        h = CoinbaseHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.fill("c-1", 1.0, 50000.0)
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert e.commission == 1.25

    def test_credentials_name_the_variables(self):
        with pytest.raises(AdapterError) as e:
            credentials({"COINBASE_API_KEY_NAME": KEY_NAME})
        assert "COINBASE_API_PRIVATE_KEY" in str(e.value) and KEY_NAME not in str(e.value)

    def test_unknown_base_url_is_refused(self):
        with pytest.raises(AdapterError, match="not a known coinbase paper endpoint"):
            CoinbaseHarness(base_url="https://api.exchange.coinbase.com").adapter.connect()


class TestErrors:
    def test_401_on_connect_names_the_causes_not_the_key(self):
        script = Script(ok({"error": "unauthorized", "message": f"bad {KEY_NAME}"}, 401))
        rest = make_client(SecretSet(key_name=KEY_NAME, private_key=PEM), transport=script, sign=fake_sign)
        a = CoinbaseAdapter(rest, environ={})
        with pytest.raises(RestError) as e:
            a.connect()
        assert e.value.status == 401 and "clock" in str(e.value) and KEY_NAME not in str(e.value) + e.value.body

    def test_429_with_retry_after_is_waited_out(self):
        script = Script(ok({"error": "rate"}, 429, {"Retry-After": "4"}), ok(fixture("accounts.json")))
        a, slept = adapter_on(script)
        assert a._balances()["USD"] == 10000.0 and slept == [4.0]

    def test_a_business_refusal_is_rejected_with_the_reason(self):
        script = Script(ok(fixture("accounts.json")), ok(fixture("product_btc_usd.json")), ok(fixture("order_refused.json")))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "INSUFFICIENT_FUND" in rej.reason and "UNCONFIRMED" not in rej.reason

    def test_a_timeout_on_an_order_is_not_resent_and_is_looked_up(self):
        script = Script(ok(fixture("accounts.json")), ok(fixture("product_btc_usd.json")), TimeoutError("timed out"),
                        ok({"orders": [], "has_next": False, "cursor": ""}))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason and script.count("POST") == 1
        assert script.paths[-1] == ("GET", "/api/v3/brokerage/orders/historical/batch")

    def test_a_5xx_on_an_order_is_found_again_by_client_order_id(self):
        found = {**fixture("order.json")["order"], "client_order_id": "c-1"}
        script = Script(ok(fixture("accounts.json")), ok(fixture("product_btc_usd.json")), ok({"error": "internal"}, 503),
                        ok({"orders": [found], "has_next": False, "cursor": ""}))
        a, _ = adapter_on(script)
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "11111-00000-000000" and script.count("POST") == 1

    @pytest.mark.parametrize("answer", [ok("<html>"), ok({"success": "yes"}), ok({"success": True}),
                                        ok({"success": False}), ok([])])
    def test_a_malformed_answer_to_an_order_is_unconfirmed(self, answer):
        script = Script(ok(fixture("accounts.json")), ok(fixture("product_btc_usd.json")), answer, ok({"orders": [], "has_next": False, "cursor": ""}))
        a, _ = adapter_on(script)
        a.place(req())
        out = a.drain()
        assert of_type(out, Ack) == [] and "UNCONFIRMED" in of_type(out, Rejected)[0].reason

    def test_a_timeout_on_a_read_is_retried_then_typed(self):
        script = Script(TimeoutError("timed out"))
        a, _ = adapter_on(script)
        with pytest.raises(RestError) as e:
            a.fetch_account()
        assert e.value.status == 0 and len(script.calls) == a.rest.retries + 1

    def test_unreadable_accounts_are_a_down_connection_never_zeros(self):
        a, _ = adapter_on(Script(ok({"accounts": "none"})))
        snap = a.snapshot()
        assert snap.cash is None and any(isinstance(m, Connection) and not m.connected for m in a.drain())

    def test_a_refused_cancel_is_a_notice(self):
        a, _ = adapter_on(Script(ok(fixture("cancel.json"))))
        a._working["c-1"] = _Working("c-1", "11111-00000-000000", "BTC-USD", 0.1)
        a.cancel("c-1")
        assert any("ORDER_IS_FULLY_FILLED" in n.message for n in of_type(a.drain(), Notice))

    def test_production_needs_both_keys_even_with_a_client_given(self):
        rest = make_client(SecretSet(key_name=KEY_NAME, private_key=PEM), base_url=LIVE_URL, transport=Script(ok({})),
                           sign=fake_sign)
        with pytest.raises(AdapterError, match="production endpoint"):
            CoinbaseAdapter(rest, live=True, environ={}).connect()
