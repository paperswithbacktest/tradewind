"""Binance spot (tradewind.live.binance), without the network and without a key.

The venue below is a small in-memory Binance speaking the REST shapes of the documentation
(``tests/fixtures/binance`` are hand-written from the Spot API docs, not recorded). It **checks the
signature** of every signed request, so the contract also tests the signing. It runs the broker
contract (``broker_contract.py``) and the Binance specifics: the documented signature example,
fresh timestamps on a retry, lot and tick rounding, spot balances as positions, commissions in
another asset, and the error paths (401, 418, 429, -1021, time-out, malformed answers), which
must end in a typed error or a message, never in a silent fallback.
"""

from __future__ import annotations

import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type

from tradewind.live import RiskLimits
from tradewind.live.adapter import AdapterError
from tradewind.live.binance import (
    LIVE_URL,
    PAPER_URL,
    BinanceAdapter,
    BinanceFormatError,
    credentials,
    make_client,
    norm,
    parse_order,
    plain,
    sign_query,
)
from tradewind.live.messages import Ack, Connection, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import HttpResponse, RestError, SecretSet, _Working

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "binance")
KEY = "SENTINELkeyBinance0123456789abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ"
SECRET = "SENTINELsecretBinance-never-to-be-seen-9876543210zyxwvutsrqponmlkjihgfedcba"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload.get("result", payload) if isinstance(payload, dict) and "result" in payload else payload


def ok(body, status=200, headers=None):
    return HttpResponse(status, body if isinstance(body, str) else json.dumps(body), headers or {})


def err(name, status=400, headers=None):
    return ok(fixture(name), status, headers)


class Venue:
    """A Binance spot that answers from memory and verifies signatures."""

    def __init__(self):
        self.account = fixture("account.json")
        self.account["balances"][1].update(free="100.00000000", locked="0.00000000")   # enough BTC to sell
        self.orders: dict[int, dict] = {}
        self.trades: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.posted: list[str] = []
        self.commission_asset = "USDT"
        self._reject: str | None = None
        self._net: bool | None = None
        self._throttle: int | None = None
        self._echo = False
        self._n = 0

    def reject_next(self, text):
        self._reject = text

    def by_client(self, client_id):
        return next(o for o in self.orders.values() if o["clientOrderId"] == client_id)

    def _verify(self, method, headers, parts) -> HttpResponse | None:
        if headers.get("X-MBX-APIKEY") != KEY:
            return err("error_key.json", 401)
        if parts.path in ("/api/v3/exchangeInfo", "/api/v3/ticker/price"):
            return None
        raw = parts.query
        head, sep, sig = raw.rpartition("&signature=")
        q = dict(urllib.parse.parse_qsl(head))
        if not sep or sig != sign_query(head, SECRET):
            return ok({"code": -1022, "msg": "Signature for this request is not valid."}, 400)
        if not q.get("timestamp", "").isdigit() or q.get("recvWindow") != "5000":
            return ok({"code": -1102, "msg": "Mandatory parameter 'timestamp' was not sent."}, 400)
        return None

    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        bad = self._verify(method, headers, parts)
        if bad is not None:
            return bad
        query = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path
        if method == "GET" and self._throttle is not None:
            retry, self._throttle = self._throttle, None
            return ok({"code": -1003, "msg": "Too many requests"}, 429, {"Retry-After": str(retry)})
        if method == "GET" and self._echo:
            return ok({"code": -1000, "msg": f"unknown error for {KEY} {SECRET}"}, 400)
        if method == "GET" and path == "/api/v3/exchangeInfo":
            if query.get("symbol") != "BTCUSDT":
                return ok({"code": -1121, "msg": "Invalid symbol."}, 400)
            return ok(fixture("exchange_info_btcusdt.json"))
        if method == "GET" and path == "/api/v3/ticker/price":
            return ok(fixture("ticker_prices.json"))
        if method == "GET" and path == "/api/v3/account":
            return ok(self.account)
        if method == "POST" and path == "/api/v3/order":
            return self._post(query)
        if path == "/api/v3/order" and method in ("GET", "DELETE"):
            o = self._find(query)
            if o is None:
                return err("error_no_order.json")
            if method == "DELETE":
                o["status"] = "CANCELED"
            return ok(o)
        if method == "GET" and path == "/api/v3/openOrders":
            return ok([o for o in self.orders.values() if o["status"] in ("NEW", "PARTIALLY_FILLED")])
        if method == "GET" and path == "/api/v3/allOrders":
            return ok(list(self.orders.values()))
        if method == "GET" and path == "/api/v3/myTrades":
            return ok([t for t in self.trades if "orderId" not in query or str(t["orderId"]) == query["orderId"]])
        return ok({"code": -1000, "msg": f"no route {method} {path}"}, 404)

    def _find(self, query):
        if "orderId" in query:
            return self.orders.get(int(query["orderId"]))
        return next((o for o in self.orders.values() if o["clientOrderId"] == query.get("origClientOrderId")), None)

    def _post(self, query):
        self.posted.append(urllib.parse.urlencode(query))
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(query)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" key={KEY} secret={SECRET}"
            return ok({"code": -2010, "msg": msg}, 400)
        if self._echo:
            return ok({"code": -1000, "msg": f"forbidden for {KEY}/{SECRET}"}, 403)
        return ok(self._make(query))

    def _make(self, q):
        self._n += 1
        o = dict(fixture("order_result.json"))
        o.update(orderId=self._n, clientOrderId=q["newClientOrderId"], symbol=q["symbol"], side=q["side"], type=q["type"],
                 origQty=q["quantity"], executedQty="0.00000000", status="NEW", price=q.get("price", "0.00000000"))
        self.orders[self._n] = o
        return o

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        total, done = float(o["origQty"]), float(o["executedQty"])
        cum = round(total * fraction, 8)
        if cum <= done:
            return
        o["executedQty"] = f"{cum:g}"
        o["status"] = "FILLED" if cum >= total else "PARTIALLY_FILLED"
        o["updateTime"] = 1765470002000
        qty = cum - done
        self.trades.append({"symbol": o["symbol"], "id": 28000 + len(self.trades), "orderId": o["orderId"], "price": f"{price:g}",
                            "qty": f"{qty:g}", "quoteQty": f"{qty * price:g}", "commission": f"{qty * price * 0.001:g}",
                            "commissionAsset": self.commission_asset, "time": 1765470001000 + len(self.trades),
                            "isBuyer": o["side"] == "BUY", "isMaker": False})


class BinanceHarness:
    secrets = (KEY, SECRET)
    real_hosts = ("//api.binance.com",)          # the testnet host is //testnet.binance.vision

    def __init__(self, *, live=False, environ=None, limits=None, base_url=PAPER_URL, **kw):
        self.venue = Venue()
        self.slept: list[float] = []
        self.environ = {} if environ is None else environ
        self.limits = limits
        self.live = live
        self.kw = {"poll_every": 0.0, **kw}
        self.adapter = self._adapter(base_url)

    def _adapter(self, base_url):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append)
        return BinanceAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                              sleep=self.slept.append, **self.kw)

    @property
    def requests(self):
        return [(m, u) for m, u in self.venue.requests if "binance" in u]

    def production(self, live, environ):
        self.live, self.environ = live, environ
        return self._adapter(LIVE_URL)

    def request(self, client_id, quantity, **fields):
        return OrderRequest(client_id, fields.pop("symbol", "BTCUSDT"), float(quantity), **fields)

    def orders_sent(self):
        return list(self.venue.posted)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_client(client_id)["status"] = "CANCELED"

    def reject_next(self, text):
        self.venue.reject_next(text)

    def break_network_on_next_order(self, still_accepted):
        self.venue._net = still_accepted

    def throttle_next_read(self, retry_after):
        self.venue._throttle = retry_after

    def make_failures_echo_secrets(self):
        self.venue._echo = True


class TestBinanceContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return BinanceHarness


# --------------------------------------------------------------------------------------------- #
# Scripted transports                                                                           #
# --------------------------------------------------------------------------------------------- #
class Script:
    """A transport that plays ``steps`` in order (a response, or an exception to raise); the last
    step repeats. It records the URLs."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers)))
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step

    @property
    def paths(self):
        return [(m, urllib.parse.urlsplit(u).path) for m, u, _h in self.calls]


def adapter_on(script, clock=None, **kw):
    slept: list[float] = []
    extra = {} if clock is None else {"clock": clock}
    rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=script, sleep=slept.append, **extra)
    a = BinanceAdapter(rest, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a._connected = True
    return a, slept


def req(**kw):
    base = {"client_id": "c-1", "symbol": "BTCUSDT", "quantity": 1.0}
    base.update(kw)
    return OrderRequest(**base)


# --------------------------------------------------------------------------------------------- #
# Signing                                                                                       #
# --------------------------------------------------------------------------------------------- #
class TestSigning:
    def test_the_documented_example(self):
        query = ("symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1&recvWindow=5000"
                 "&timestamp=1499827319559")
        secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
        assert sign_query(query, secret) == "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"

    def test_a_signed_request_carries_key_window_timestamp_and_the_signature_last(self):
        script = Script(ok(fixture("account.json")))
        a, _ = adapter_on(script, clock=lambda: 1_765_470_000.25)
        a.rest.get("/api/v3/account", {"x": "1"})
        (_m, url, headers), = script.calls
        assert headers["X-MBX-APIKEY"] == KEY
        query = urllib.parse.urlsplit(url).query
        head, _, sig = query.rpartition("&signature=")
        assert head == "x=1&recvWindow=5000&timestamp=1765470000250"
        assert sig == sign_query(head, SECRET)

    def test_a_public_endpoint_is_not_signed(self):
        script = Script(ok(fixture("ticker_prices.json")))
        a, _ = adapter_on(script)
        a.rest.get("/api/v3/ticker/price")
        (_m, url, headers), = script.calls
        assert "signature" not in url and "timestamp" not in url and headers["X-MBX-APIKEY"] == KEY

    def test_a_retry_is_signed_again_with_a_new_timestamp(self):
        times = iter([1000.0, 1007.0])
        script = Script(ok({"code": -1003, "msg": "slow"}, 429, {"Retry-After": "7"}), ok(fixture("account.json")))
        a, slept = adapter_on(script, clock=lambda: next(times))
        a.rest.get("/api/v3/account")
        stamps = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query))["timestamp"] for _m, u, _h in script.calls]
        assert stamps == ["1000000", "1007000"] and slept == [7.0]

    def test_the_secret_is_never_in_the_url_or_the_headers(self):
        script = Script(ok(fixture("account.json")))
        a, _ = adapter_on(script)
        a.rest.get("/api/v3/account")
        (_m, url, headers), = script.calls
        assert SECRET not in url and SECRET not in json.dumps(headers)


# --------------------------------------------------------------------------------------------- #
# What Binance adds                                                                             #
# --------------------------------------------------------------------------------------------- #
class TestOrderMapping:
    def adapter(self, held=100.0):
        h = BinanceHarness()
        h.venue.account["balances"][1].update(free=f"{held:g}")
        h.adapter.connect()
        return h

    def test_market_buy(self):
        p = self.adapter().adapter.translate(req(quantity=0.5))
        assert p == {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "0.5", "newClientOrderId": "c-1",
                     "newOrderRespType": "RESULT"}

    def test_limit_on_the_tick_passive_side_and_gtc(self):
        a = self.adapter().adapter
        buy = a.translate(req(quantity=1, order_type="LMT", limit_price=50000.019, tif="GTC"))
        sell = a.translate(req(quantity=-1, order_type="LMT", limit_price=50000.011, tif="GTC"))
        assert buy["price"] == "50000.01" and sell["price"] == "50000.02" and buy["timeInForce"] == "GTC"

    def test_stop_loss_limit(self):
        p = self.adapter().adapter.translate(req(quantity=-1, order_type="STP LMT", limit_price=49000, stop_price=49500,
                                                 tif="GTC"))
        assert p["type"] == "STOP_LOSS_LIMIT" and p["stopPrice"] == "49500" and p["price"] == "49000"

    def test_quantity_is_rounded_down_to_the_lot_step_and_says_so(self):
        h = self.adapter()
        p = h.adapter.translate(req(quantity=0.123456789))
        assert p["quantity"] == "0.12345"
        assert any("rounded down" in n.message for n in of_type(h.adapter.drain(), Notice))

    @pytest.mark.parametrize("kw,match", [
        ({"quantity": 0.000001}, "lot size"),
        ({"order_type": "LMT", "limit_price": 1.0}, "no day orders"),
        ({"order_type": "LMT", "tif": "GTC"}, "needs a limit price"),
        ({"order_type": "STP"}, "needs a stop price"),
        ({"order_type": "MOC"}, "no Binance counterpart"),
        ({"tif": "GTD", "good_till": 1}, "not offered"),
        ({"symbol": "DOGEEUR"}, "not a Binance spot symbol"),
        ({"quantity": -150}, "cannot sell"),
    ])
    def test_what_binance_cannot_do_is_refused(self, kw, match):
        with pytest.raises(ValueError, match=match):
            self.adapter().adapter.translate(req(**kw))

    def test_slash_and_case_are_one_symbol(self):
        assert norm("btc/usdt") == norm("BTC-USDT") == "BTCUSDT"
        p = self.adapter().adapter.translate(req(symbol="btc/usdt"))
        assert p["symbol"] == "BTCUSDT"

    def test_a_halted_symbol_is_refused(self):
        h = self.adapter()
        h.adapter.symbol_info("BTCUSDT")["status"] = "BREAK"
        with pytest.raises(ValueError, match="BREAK"):
            h.adapter.translate(req())

    def test_client_ids_are_kept_if_binance_takes_them_else_hashed(self):
        a = self.adapter().adapter
        assert a.token_of("twa-2026-12-11-3") == "twa-2026-12-11-3"
        long = "x" * 40
        assert len(a.token_of(long)) <= 36 and a.token_of(long) == a.token_of(long) != long
        assert a.token_of("has space") != "has space"

    def test_plain_has_no_exponent(self):
        from decimal import Decimal

        assert plain(Decimal("1E+1")) == "10" and plain(Decimal("0.10000")) == "0.1"

    def test_parse_order(self):
        v = parse_order(fixture("order_result.json"), "tw-test-0001")
        assert (v.broker_id, v.quantity, v.status, v.filled) == ("28", 10.0, "working", 0.0)
        for bad in ({"orderId": 1, "status": "TELEPORTED"}, {"status": "NEW"}, {"orderId": 1, "status": "NEW", "origQty": "x"}):
            with pytest.raises(BinanceFormatError):
                parse_order(bad, "x")


class TestAccount:
    def test_balances_are_positions_priced_against_the_quote(self):
        h = BinanceHarness()
        h.venue.account["balances"][1].update(free="0.5", locked="0.1")
        h.adapter.connect()
        snap = h.adapter.snapshot()
        assert snap.cash == 10000.0
        assert snap.positions == (("BTCUSDT", pytest.approx(0.6), 0.0),)
        assert snap.net_liquidation == pytest.approx(10000 + 0.6 * 50000)

    def test_an_asset_with_no_price_pair_is_named_not_valued_at_zero_silently(self):
        h = BinanceHarness()
        h.adapter.connect()
        h.adapter.snapshot()
        notes = [n.message for n in of_type(h.adapter.drain(), Notice)]
        assert any("LDOGE" in n and "left out of the equity" in n for n in notes)
        h.adapter.snapshot()
        assert not any("LDOGE" in n.message for n in of_type(h.adapter.drain(), Notice)), "told once"

    def test_open_orders_of_ours_only_and_a_restart_follows_them(self):
        h = BinanceHarness()
        h.adapter.connect()
        h.adapter.place(h.request("twa-9", 1))
        h.venue._make({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1", "newClientOrderId": "somebody-else"})
        drain_all(h.adapter)
        fresh = BinanceHarness()
        fresh.venue = h.venue
        a = fresh._adapter(PAPER_URL)
        a.connect()
        assert [o.client_id for o in a.snapshot().open_orders] == ["twa-9"]

    def test_full_sync_reads_the_trades_of_known_symbols(self):
        h = BinanceHarness(symbols=["BTC/USDT"], since=0)
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 1))
        drain_all(h.adapter)
        h.fill("twa-1", 0.4, 50000.0)
        first = of_type(h.adapter.drain(), Execution)
        h.fill("twa-1", 1.0, 50100.0)
        snap = h.adapter.snapshot(full_sync=True)
        h.adapter.drain()
        ids = [e.exec_id for e in snap.executions]
        assert first[0].exec_id in ids and len(ids) == len(set(ids)) == 2
        assert sum(e.quantity for e in snap.executions) == pytest.approx(1.0)
        assert all(e.symbol == "BTC/USDT" for e in snap.executions)

    @pytest.mark.parametrize("asset,fee,want", [("USDT", "0.2", 0.2), ("BTC", "0.000004", 0.000004 * 50000),
                                                ("BNB", "0.0005", 0.0005 * 600)])
    def test_commission_in_the_quote_the_base_and_another_asset(self, asset, fee, want):
        h = BinanceHarness()
        h.adapter.connect()
        h.venue.commission_asset = asset
        h.adapter.place(h.request("c-1", 0.004))
        h.fill("c-1", 1.0, 50000.0)
        h.venue.trades[-1]["commission"] = fee
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert e.commission == pytest.approx(want)

    def test_a_commission_that_cannot_be_priced_is_zero_and_a_notice(self):
        h = BinanceHarness()
        h.adapter.connect()
        h.venue.commission_asset = "XYZ"
        h.adapter.place(h.request("c-1", 0.004))
        h.fill("c-1", 1.0, 50000.0)
        out = drain_all(h.adapter)
        assert of_type(out, Execution)[0].commission == 0.0
        assert any("XYZ" in n.message and "could not be priced" in n.message for n in of_type(out, Notice))

    def test_credentials_from_environment_name_the_variables_not_the_values(self):
        with pytest.raises(AdapterError) as e:
            credentials({"BINANCE_API_KEY": KEY})
        assert "BINANCE_API_SECRET" in str(e.value) and KEY not in str(e.value)
        assert credentials({"BINANCE_API_KEY": KEY, "BINANCE_API_SECRET": SECRET}).get("secret") == SECRET

    def test_unknown_base_url_is_refused(self):
        with pytest.raises(AdapterError, match="not a known binance paper endpoint"):
            BinanceHarness(base_url="https://api.binance.us").adapter.connect()

    def test_risk_limits_see_the_balances(self):
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")))
        a, _ = adapter_on(script, limits=RiskLimits(max_position_notional=1000))
        a.place(req(quantity=1, order_type="LMT", limit_price=50000.0, tif="GTC"))
        (rej,) = of_type(a.drain(), Rejected)
        assert "max_position_notional" in rej.reason


# --------------------------------------------------------------------------------------------- #
# Errors                                                                                        #
# --------------------------------------------------------------------------------------------- #
class TestErrors:
    def connect_on(self, *steps):
        script = Script(*steps)
        rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=script, sleep=lambda s: None)
        return BinanceAdapter(rest, environ={}), script

    def test_a_refused_key_is_a_401_that_names_the_likely_causes_and_no_secret(self):
        a, _ = self.connect_on(err("error_key.json", 401))
        with pytest.raises(RestError) as e:
            a.connect()
        assert e.value.status == 401 and e.value.code == -2015 and "other environment" in str(e.value)
        assert KEY not in str(e.value) and SECRET not in str(e.value)

    def test_a_clock_off_says_so(self):
        a, _ = self.connect_on(err("error_timestamp.json"))
        with pytest.raises(RestError, match="clock is off") as e:
            a.connect()
        assert e.value.code == -1021

    def test_an_account_that_is_not_an_account_is_a_format_error(self):
        a, _ = self.connect_on(ok({"balances": "none"}))
        with pytest.raises(BinanceFormatError):
            a.connect()

    def test_429_with_retry_after_is_waited_out(self):
        script = Script(ok({"code": -1003, "msg": "x"}, 429, {"Retry-After": "11"}), ok(fixture("account.json")))
        a, slept = adapter_on(script)
        assert a._balances()["USDT"] == 10000.0
        assert slept == [11.0]

    def test_418_an_ip_ban_is_never_retried_and_is_typed(self):
        script = Script(err("error_ban.json", 418, {"Retry-After": "3600"}))
        a, slept = adapter_on(script)
        with pytest.raises(RestError) as e:
            a.rest.get("/api/v3/account")
        assert e.value.status == 418 and e.value.code == -1003 and "banned" in str(e.value)
        assert len(script.calls) == 1 and slept == []

    def test_the_insufficient_balance_of_an_order_is_a_refusal_with_binances_text(self):
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")), err("error_insufficient.json"))
        a, slept = adapter_on(script)
        a.place(req(quantity=0.1))
        (rej,) = of_type(a.drain(), Rejected)
        assert "insufficient balance" in rej.reason and "UNCONFIRMED" not in rej.reason
        assert [m for m, _ in script.paths].count("POST") == 1 and slept == []

    def test_a_timeout_on_a_read_is_retried_then_typed(self):
        script = Script(TimeoutError("timed out"))
        a, _ = adapter_on(script)
        with pytest.raises(RestError) as e:
            a.fetch_account()
        assert e.value.status == 0 and "network" in str(e.value) and len(script.calls) == a.rest.retries + 1

    def test_a_timeout_on_an_order_is_not_retried_and_the_client_id_is_looked_up(self):
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")), TimeoutError("timed out"),
                        err("error_no_order.json"))
        a, _ = adapter_on(script)
        a.place(req(quantity=0.1))
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason and "do not resend" in rej.reason
        assert [m for m, _ in script.paths].count("POST") == 1
        assert script.paths[-1] == ("GET", "/api/v3/order")
        assert "origClientOrderId=c-1" in script.calls[-1][1]

    def test_a_5xx_on_an_order_is_found_again_by_its_client_id(self):
        found = {**fixture("order_result.json"), "clientOrderId": "c-1", "origQty": "0.10000000"}
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")),
                        ok({"code": -1007, "msg": "Timeout waiting for response from backend server. Send status unknown"}, 503),
                        ok(found))
        a, _ = adapter_on(script)
        a.place(req(quantity=0.1))
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "28" and [m for m, _ in script.paths].count("POST") == 1

    @pytest.mark.parametrize("answer", [
        ok("<html>bad gateway</html>"), ok('{"orderId": 1'), ok({"status": "NEW"}), ok([]), ok({"orderId": 1, "status": "NEW", "origQty": "?"}),
    ])
    def test_a_malformed_answer_to_an_order_is_unconfirmed_not_accepted(self, answer):
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")), answer, err("error_no_order.json"))
        a, _ = adapter_on(script)
        a.place(req(quantity=0.1))
        out = a.drain()
        assert of_type(out, Ack) == []
        (rej,) = of_type(out, Rejected)
        assert "UNCONFIRMED" in rej.reason

    def test_a_poll_with_an_unknown_status_is_a_notice_and_the_order_stays_working(self):
        weird = {**fixture("order_result.json"), "clientOrderId": "c-1", "status": "TELEPORTED"}
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")), ok(fixture("order_result.json")),
                        ok([]), ok(weird))
        a, _ = adapter_on(script)
        a.place(req(quantity=0.1))
        a.rest.limiter = None
        out = drain_all(a)
        assert any("unknown Binance order status" in n.message for n in of_type(out, Notice))
        assert "c-1" in a._working

    def test_unreadable_balances_are_a_down_connection_never_zeros(self):
        a, _ = adapter_on(Script(ok({"balances": "?"})))
        snap = a.snapshot()
        assert snap.cash is None and snap.net_liquidation is None
        assert any(isinstance(m, Connection) and not m.connected for m in a.drain())

    def test_a_price_that_is_not_a_number_is_a_format_error(self):
        script = Script(ok(fixture("account.json")), ok([{"symbol": "BTCUSDT", "price": "n/a"}]))
        a, _ = adapter_on(script)
        with pytest.raises(BinanceFormatError):
            a.fetch_account()

    def test_a_sale_the_balances_cannot_cover_is_refused_before_sending(self):
        script = Script(ok(fixture("account.json")), ok(fixture("exchange_info_btcusdt.json")))
        a, _ = adapter_on(script)
        a.place(req(quantity=-5))
        (rej,) = of_type(a.drain(), Rejected)
        assert "cannot sell" in rej.reason and "POST" not in [m for m, _ in script.paths]

    def test_production_is_refused_without_both_keys_even_with_a_client_given(self):
        a = BinanceAdapter(make_client(SecretSet(key=KEY, secret=SECRET), base_url=LIVE_URL, transport=Script(ok({}))),
                           live=True, environ={})
        with pytest.raises(AdapterError, match="production endpoint"):
            a.connect()

    def test_cancel_of_an_order_already_gone_is_a_notice_not_a_crash(self):
        script = Script(err("error_no_order.json"))
        a, _ = adapter_on(script)
        a._working["c-1"] = _Working("c-1", "28", "BTCUSDT", 1.0)
        a.cancel("c-1")
        assert any("cancel c-1" in n.message for n in of_type(a.drain(), Notice))
