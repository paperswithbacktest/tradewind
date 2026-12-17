"""Bybit spot (tradewind.live.bybit), without the network and without a key.

The venue answers the V5 shapes of the documentation (``tests/fixtures/bybit`` are hand-written
from bybit-exchange.github.io/docs/v5, not recorded) inside the ``retCode`` envelope, and
**checks the signature** of every private request (timestamp, key, receive window, then the
query string or the JSON body).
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
from tradewind.live.bybit import (
    DEMO_URL,
    LIVE_URL,
    PAPER_URL,
    BybitAdapter,
    BybitFormatError,
    credentials,
    make_client,
    parse_order,
    result,
    sign,
)
from tradewind.live.messages import Ack, Connection, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet, _Working

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bybit")
KEY = "SENTINELbybitKey0123456789"
SECRET = "SENTINELbybitSecret-never-to-be-seen-9876543210"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def env(res=None, code=0, msg="OK"):
    return {"retCode": code, "retMsg": msg, "result": {} if res is None else res, "retExtInfo": {}, "time": 1765470000000}


class Venue(BaseVenue):
    def __init__(self):
        super().__init__()
        self.wallet = fixture("wallet.json")
        self.wallet["result"]["list"][0]["coin"][1]["walletBalance"] = "100"
        self.orders: dict[str, dict] = {}
        self.execs: list[dict] = []
        self.fee_currency = "USDT"
        self._n = 0

    def by_link(self, link):
        return next(o for o in self.orders.values() if o["orderLinkId"] == link)

    def _verify(self, method, url, headers, body):
        parts = urllib.parse.urlsplit(url)
        if parts.path.startswith("/v5/market/"):
            return None
        if headers.get("X-BAPI-API-KEY") != KEY:
            return ok(env(code=10003, msg="API key is invalid."))
        rest = parts.query if method == "GET" else (body or b"").decode()
        ts, rw = headers.get("X-BAPI-TIMESTAMP", ""), headers.get("X-BAPI-RECV-WINDOW", "")
        if headers.get("X-BAPI-SIGN") != sign(ts + KEY + rw + rest, SECRET) or rw != "5000" or not ts.isdigit():
            return ok(env(code=10004, msg="error sign!"))
        return None

    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        bad = self._verify(method, url, headers, body)
        if bad is not None:
            return bad
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok(env(code=10006, msg="Too many visits!"), 200,
                          {"X-Bapi-Limit-Reset-Timestamp": str(int((1_765_470_000 + retry) * 1000))})
            if self._echo and not path.startswith("/v5/market/"):
                return ok(env(code=10016, msg=f"server error {KEY} {SECRET}"))
        if path == "/v5/account/wallet-balance":
            return ok(self.wallet)
        if path == "/v5/market/instruments-info":
            return ok(fixture("instrument_btcusdt.json") if q.get("symbol") == "BTCUSDT" else env({"category": "spot", "list": []}))
        if path == "/v5/market/tickers":
            return ok(fixture("tickers.json"))
        if method == "POST" and path == "/v5/order/create":
            return self._post(json.loads(body))
        if method == "POST" and path == "/v5/order/cancel":
            o = self.orders.get(json.loads(body)["orderId"])
            if o is None or o["orderStatus"] not in ("New", "PartiallyFilled"):
                return ok(env(code=170213, msg="Order does not exist."))
            return ok(env({"orderId": o["orderId"], "orderLinkId": o["orderLinkId"]}))
        if path == "/v5/order/realtime":
            rows = list(self.orders.values())
            if "orderId" in q:
                rows = [o for o in rows if o["orderId"] == q["orderId"]]
            elif "orderLinkId" in q:
                rows = [o for o in rows if o["orderLinkId"] == q["orderLinkId"]]
            if q.get("openOnly") == "0" and "orderId" not in q:
                rows = [o for o in rows if o["orderStatus"] in ("New", "PartiallyFilled", "Untriggered")]
            return ok(env({"category": "spot", "list": rows, "nextPageCursor": ""}))
        if path == "/v5/execution/list":
            rows = [e for e in self.execs if "orderId" not in q or e["orderId"] == q["orderId"]]
            return ok(env({"category": "spot", "list": rows, "nextPageCursor": ""}))
        return ok({"retCode": 10001, "retMsg": f"no route {method} {path}"}, 404)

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
                msg += f" {KEY} {SECRET}"
            return ok(env(code=170131, msg=f"Insufficient balance. {msg}"))
        if self._echo:
            return ok({"retCode": 10005, "retMsg": f"Permission denied {KEY}"}, 403)
        o = self._make(req)
        return ok(env({"orderId": o["orderId"], "orderLinkId": o["orderLinkId"]}))

    def _make(self, req):
        self._n += 1
        o = copy.deepcopy(fixture("order.json"))
        o.update(orderId=str(1000 + self._n), orderLinkId=req["orderLinkId"], symbol=req["symbol"], side=req["side"],
                 qty=req["qty"], orderType=req["orderType"])
        self.orders[o["orderId"]] = o
        return o

    def fill(self, link, fraction, price):
        o = self.by_link(link)
        total, done = float(o["qty"]), float(o["cumExecQty"])
        cum = round(total * fraction, 8)
        if cum <= done:
            return
        o.update(cumExecQty=f"{cum:g}", orderStatus="Filled" if cum >= total else "PartiallyFilled")
        self.execs.append({**fixture("execution.json"), "execId": f"x-{len(self.execs)}", "orderId": o["orderId"],
                           "orderLinkId": o["orderLinkId"], "side": o["side"], "execPrice": f"{price:g}",
                           "execQty": f"{cum - done:g}", "execFee": "0.5", "feeCurrency": self.fee_currency,
                           "execTime": str(1765470001000 + len(self.execs))})


class BybitHarness(BaseHarness):
    secrets = (KEY, SECRET)
    real_hosts = ("//api.bybit.com", "//api.bytick.com")
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "bybit.com"
    symbol = "BTCUSDT"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append, clock=lambda: 1_765_470_000.0)
        return BybitAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                            sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_link(client_id)["orderStatus"] = "Cancelled"


class TestBybitContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return BybitHarness


def adapter_on(script, **kw):
    slept: list[float] = []
    rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=script, sleep=slept.append,
                       clock=lambda: 1_765_470_000.0)
    a = BybitAdapter(rest, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a._connected = True
    return a, slept


def req(**kw):
    base = {"client_id": "c-1", "symbol": "BTCUSDT", "quantity": 0.1}
    base.update(kw)
    return OrderRequest(**base)


class TestSigning:
    def test_get_signs_the_query_and_post_the_body(self):
        script = Script(ok(fixture("wallet.json")), ok(env({"orderId": "1", "orderLinkId": "c"})))
        a, _ = adapter_on(script)
        a.rest.get("/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        a.rest.post("/v5/order/create", {"category": "spot"})
        (_m1, u1, h1, _b1), (_m2, _u2, h2, b2) = script.calls
        assert h1["X-BAPI-SIGN"] == sign("1765470000000" + KEY + "5000" + "accountType=UNIFIED", SECRET)
        assert h2["X-BAPI-SIGN"] == sign("1765470000000" + KEY + "5000" + b2.decode(), SECRET)
        assert h1["X-BAPI-TIMESTAMP"] == "1765470000000" and SECRET not in u1 + json.dumps(h1)

    def test_market_data_is_not_signed(self):
        script = Script(ok(fixture("tickers.json")))
        a, _ = adapter_on(script)
        a.rest.get("/v5/market/tickers", {"category": "spot"})
        assert "X-BAPI-SIGN" not in script.calls[0][2]


class TestOrders:
    def harness(self):
        h = BybitHarness()
        h.adapter.connect()
        return h

    def test_market_buy_counts_in_the_base_coin(self):
        p = self.harness().adapter.translate(req())
        assert p == {"category": "spot", "symbol": "BTCUSDT", "side": "Buy", "orderType": "Market", "qty": "0.1",
                     "orderLinkId": "c-1", "marketUnit": "baseCoin"}

    def test_limit_on_the_tick_and_stop_orders(self):
        a = self.harness().adapter
        buy = a.translate(req(order_type="LMT", limit_price=50000.019, tif="GTC"))
        assert buy["price"] == "50000.01" and buy["timeInForce"] == "GTC"
        sell = a.translate(req(quantity=-0.1, order_type="STP LMT", limit_price=49000.001, stop_price=49500, tif="GTC"))
        assert sell["price"] == "49000.01" and sell["triggerPrice"] == "49500" and sell["orderFilter"] == "StopOrder"
        assert a.translate(req(order_type="STP", stop_price=1.0))["orderType"] == "Market"

    @pytest.mark.parametrize("kw,match", [
        ({"quantity": 0.0000001}, "base precision"),
        ({"order_type": "LMT", "limit_price": 1.0}, "not offered"),
        ({"order_type": "LMT", "limit_price": 1.0, "tif": "GTC"}, "minimum order amount"),
        ({"order_type": "LMT", "tif": "GTC"}, "limit price"),
        ({"order_type": "STP"}, "stop price"),
        ({"order_type": "MOC"}, "no Bybit counterpart"),
        ({"tif": "GTC"}, "immediate or cancel"),
        ({"symbol": "DOGEEUR"}, "not a Bybit spot symbol"),
        ({"quantity": -500.0}, "cannot sell"),
    ])
    def test_what_bybit_cannot_do_is_refused(self, kw, match):
        with pytest.raises(ValueError, match=match):
            self.harness().adapter.translate(req(**kw))

    def test_order_link_ids(self):
        a = self.harness().adapter
        assert a.token_of("twa-2026-12-11-3") == "twa-2026-12-11-3"
        assert a.token_of("has.dot") != "has.dot" and len(a.token_of("x" * 40)) <= 36

    def test_parse_order_and_statuses(self):
        o = fixture("order.json")
        assert parse_order(o, "c").status == "working"
        assert parse_order({**o, "orderStatus": "PartiallyFilledCanceled"}, "c").status == "canceled"
        assert parse_order({**o, "orderStatus": "Rejected", "rejectReason": "EC_NoImmediateQtyToFill"}, "c").reason == \
            "EC_NoImmediateQtyToFill"
        for bad in ({**o, "orderStatus": "Teleported"}, {**o, "orderId": ""}, {**o, "qty": "?"}):
            with pytest.raises(BybitFormatError):
                parse_order(bad, "c")

    def test_the_envelope(self):
        assert result(env({"a": 1}), "x") == {"a": 1}
        with pytest.raises(RestError) as e:
            result(env(code=110007, msg="insufficient"), "x")
        assert e.value.code == 110007
        for bad in ([], {"retCode": "0"}, {"retCode": 0, "result": []}):
            with pytest.raises(BybitFormatError):
                result(bad, "x")


class TestAccount:
    def test_balances_valued_against_the_quote(self):
        h = BybitHarness()
        h.venue.wallet["result"]["list"][0]["coin"][1]["walletBalance"] = "0.6"
        h.adapter.connect()
        snap = h.adapter.snapshot()
        assert snap.cash == 10000.0 and snap.positions == (("BTCUSDT", 0.6, 0.0),)
        assert snap.net_liquidation == pytest.approx(10000 + 0.6 * 50000)
        assert any("XYZ" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_demo_trading_is_a_paper_endpoint(self):
        h = BybitHarness(base_url=DEMO_URL)
        h.adapter.connect()
        assert h.adapter.mode == "paper"

    @pytest.mark.parametrize("asset,want", [("USDT", 0.5), ("BTC", 0.5 * 50000.0), ("ETH", 0.5 * 3000.0)])
    def test_fee_converted_to_the_quote(self, asset, want):
        h = BybitHarness()
        h.adapter.connect()
        h.venue.fee_currency = asset
        h.adapter.place(h.request("c-1", 0.01))
        h.fill("c-1", 1.0, 50000.0)
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert e.commission == pytest.approx(want)

    def test_full_sync_walks_seven_day_windows(self):
        h = BybitHarness(since=1_765_470_000_000_000_000 - 20 * 86_400 * 10**9)
        h.adapter._clock_ns = lambda: 1_765_470_000_000_000_000
        h.adapter.connect()
        h.adapter.snapshot(full_sync=True)
        windows = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query)) for m, u in h.venue.requests
                   if "/v5/execution/list" in u]
        assert len(windows) == 3
        assert all(int(w["endTime"]) - int(w["startTime"]) <= 7 * 86_400_000 for w in windows)

    def test_credentials_name_the_variables(self):
        with pytest.raises(AdapterError) as e:
            credentials({"BYBIT_API_KEY": KEY})
        assert "BYBIT_API_SECRET" in str(e.value) and KEY not in str(e.value)


class TestErrors:
    def test_a_key_of_the_wrong_environment_is_named(self):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=Script(ok(fixture("error_key.json"))))
        with pytest.raises(RestError, match="another environment") as e:
            BybitAdapter(rest, environ={}).connect()
        assert e.value.code == 10003 and KEY not in str(e.value)

    def test_a_clock_off_says_so(self):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=Script(ok(env(code=10002, msg="ts"))))
        with pytest.raises(RestError, match="clock"):
            BybitAdapter(rest, environ={}).connect()

    def test_retcode_10006_on_a_read_is_waited_out(self):
        script = Script(ok(env(code=10006, msg="Too many visits!"), 200,
                           {"X-Bapi-Limit-Reset-Timestamp": str((1_765_470_000 + 3) * 1000)}),
                        ok(fixture("wallet.json")))
        a, slept = adapter_on(script)
        assert a._balances()["USDT"] == 10000.0 and slept == [3.0]

    def test_429_with_retry_after_is_waited_out(self):
        script = Script(ok({"retCode": 10006}, 429, {"Retry-After": "2"}), ok(fixture("wallet.json")))
        a, slept = adapter_on(script)
        a._balances()
        assert slept == [2.0]

    def test_a_403_ip_ban_is_not_retried(self):
        script = Script(ok("access too frequent", 403))
        a, slept = adapter_on(script)
        with pytest.raises(RestError) as e:
            a.fetch_account()
        assert e.value.status == 403 and len(script.calls) == 1 and slept == []

    def test_10006_on_an_order_is_a_refusal_not_a_retry(self):
        script = Script(ok(fixture("wallet.json")), ok(fixture("instrument_btcusdt.json")),
                        ok(env(code=10006, msg="Too many visits!")))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "10006" in rej.reason and "UNCONFIRMED" not in rej.reason and script.count("POST") == 1
        assert [m for m, _ in script.paths].count("GET") == 2

    def test_a_timeout_on_an_order_is_looked_up_by_order_link_id(self):
        script = Script(ok(fixture("wallet.json")), ok(fixture("instrument_btcusdt.json")), TimeoutError("timed out"),
                        ok(env({"list": [], "nextPageCursor": ""})))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason and script.count("POST") == 1
        assert "orderLinkId=c-1" in script.calls[-1][1]

    def test_a_server_error_retcode_on_an_order_is_ambiguous_and_found(self):
        found = {**fixture("order.json"), "orderLinkId": "c-1"}
        script = Script(ok(fixture("wallet.json")), ok(fixture("instrument_btcusdt.json")), ok(env(code=10016, msg="err")),
                        ok(env({"list": [found], "nextPageCursor": ""})))
        a, _ = adapter_on(script)
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "1321003749386327552" and script.count("POST") == 1

    @pytest.mark.parametrize("answer", [ok("<html>"), ok({"retCode": "0"}), ok(env({})), ok([])])
    def test_a_malformed_answer_to_an_order_is_unconfirmed(self, answer):
        script = Script(ok(fixture("wallet.json")), ok(fixture("instrument_btcusdt.json")), answer,
                        ok(env({"list": [], "nextPageCursor": ""})))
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

    def test_an_unreadable_wallet_is_a_down_connection(self):
        a, _ = adapter_on(Script(ok(env({"list": "x"}))))
        snap = a.snapshot()
        assert snap.cash is None and any(isinstance(m, Connection) and not m.connected for m in a.drain())

    def test_a_refused_cancel_is_a_notice(self):
        a, _ = adapter_on(Script(ok(env(code=170213, msg="Order does not exist."))))
        a._working["c-1"] = _Working("c-1", "9", "BTCUSDT", 0.1)
        a.cancel("c-1")
        assert any("170213" in n.message for n in of_type(a.drain(), Notice))

    def test_production_needs_both_keys(self):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=LIVE_URL, transport=Script(ok(env())))
        with pytest.raises(AdapterError, match="production endpoint"):
            BybitAdapter(rest, live=True, environ={}).connect()
