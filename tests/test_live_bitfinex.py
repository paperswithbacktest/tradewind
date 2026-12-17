"""Bitfinex (tradewind.live.bitfinex), without the network and without a key.

The venue answers the positional arrays of the documentation (``tests/fixtures/bitfinex`` are
hand-written from docs.bitfinex.com, not recorded), **checks every signature** and that the
nonce strictly increases, and says whether the key is a paper-trading sub-account's
(``PPT_ENABLED``): paper is a property of the key, not of the host.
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
from tradewind.live.bitfinex import (
    LIVE_URL,
    BitfinexAdapter,
    BitfinexFormatError,
    cid_of,
    credentials,
    make_client,
    pair_of,
    parse_order,
    signature,
    status_of,
)
from tradewind.live.messages import Ack, Connection, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bitfinex")
KEY = "SENTINELbitfinexKey0123456789"
SECRET = "SENTINELbitfinexSecret-never-to-be-seen-987"
FAST = (10**6, 60.0)            # the default (10 a minute, the documented floor) would make the tests wait for real


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return json.load(fh)["result"]


def note(data, status="SUCCESS", text="ok", kind="on-req"):
    return [1765470000000, kind, 1, None, data, None, status, text]


class Venue(BaseVenue):
    def __init__(self, paper=True):
        super().__init__()
        self.info = fixture("user_info.json")
        self.info[21] = 1 if paper else None
        self.wallets = fixture("wallets.json")
        self.wallets[1][2] = 100
        self.orders: dict[int, list] = {}
        self.closed: dict[int, list] = {}
        self.trades: list[list] = []
        self.nonces: list[int] = []
        self._n = 0

    def by_cid(self, cid):
        return next(o for o in list(self.orders.values()) + list(self.closed.values()) if o[2] == cid)

    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        parts = urllib.parse.urlsplit(url)
        if parts.netloc == "api-pub.bitfinex.com":
            return ok([["tBTCUSD", 0, 0, 0, 0, 0, 0, 50000, 0, 0, 0, 0], ["tETHUSD", 0, 0, 0, 0, 0, 0, 3000, 0, 0, 0, 0]])
        path = parts.path[len("/v2"):]
        text = (body or b"").decode()
        nonce = headers.get("bfx-nonce", "")
        if headers.get("bfx-apikey") != KEY or headers.get("bfx-signature") != signature(path, nonce, text, SECRET):
            return ok(["error", 10100, "apikey: invalid"], 500)
        if self.nonces and int(nonce) <= self.nonces[-1]:
            return ok(["error", 10114, "nonce: small"], 500)
        self.nonces.append(int(nonce))
        req = json.loads(text) if text else {}
        if path.startswith("/auth/r/"):
            retry = self.take_throttle()
            if retry is not None:
                return ok({"error": "ERR_RATE_LIMIT"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok(["error", 10001, f"bad {KEY} {SECRET}"], 500)
        if path == "/auth/r/info/user":
            return ok(self.info)
        if path == "/auth/r/wallets":
            return ok(self.wallets)
        if path == "/auth/r/orders":
            rows = list(self.orders.values())
            if "id" in req:
                rows = [o for o in rows if o[0] in req["id"]]
            if "cid" in req:
                rows = [o for o in rows if o[2] == req["cid"]]
            return ok(rows)
        if path == "/auth/r/orders/hist":
            rows = list(self.closed.values())
            if "id" in req:
                rows = [o for o in rows if o[0] in req["id"]]
            return ok(rows)
        if path.startswith("/auth/r/order/") and path.endswith("/trades"):
            oid = int(path.split(":")[-1].split("/")[0])
            return ok([t for t in self.trades if t[3] == oid])
        if path == "/auth/w/order/submit":
            return self._post(req)
        if path == "/auth/w/order/cancel":
            o = self.orders.get(req["id"])
            if o is None:
                return ok(note(None, "ERROR", "Order not found."))
            return ok(note(o, "SUCCESS", "Submitted for cancellation; waiting for confirmation", "oc-req"))
        return ok(["error", 10020, f"no route {path}"], 500)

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
            return ok(note(None, "ERROR", f"Invalid order: not enough exchange balance {msg}"))
        if self._echo:
            return ok(["error", 10100, f"apikey: invalid {KEY}"], 500)
        return ok(note([self._make(req)], "SUCCESS", "Submitting exchange limit buy order"))

    def _make(self, req):
        self._n += 1
        o = copy.deepcopy(fixture("order.json"))
        amount = float(req["amount"])
        o[0], o[2], o[3], o[6], o[7], o[8] = 9000 + self._n, req["cid"], req["symbol"], amount, amount, req["type"]
        self.orders[o[0]] = o
        return o

    def fill(self, cid, fraction, price):
        o = self.by_cid(cid)
        orig, left = o[7], o[6]
        cum = round(orig * fraction, 8)
        done = orig - left
        if abs(cum) <= abs(done):
            return
        o[6] = orig - cum
        o[13] = f"EXECUTED @ {price}({cum})" if fraction >= 1 else f"PARTIALLY FILLED @ {price}({cum - done})"
        if fraction >= 1:
            self.closed[o[0]] = self.orders.pop(o[0])
        t = fixture("trade.json")
        t[0], t[1], t[2], t[3], t[4], t[5], t[9], t[10] = (500 + len(self.trades), o[3], 1765470001000 + len(self.trades),
                                                          o[0], cum - done, price, -0.5, "USD")
        self.trades.append(t)


class BitfinexHarness(BaseHarness):
    secrets = (KEY, SECRET)
    real_hosts = ()                         # the paper sub-account trades on the production host: see the tests below
    paper_url = live_url = LIVE_URL
    host = "bitfinex.com"
    symbol = "BTC/USD"
    paper = True

    def make_venue(self):
        return Venue(self.paper)

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append, rate_limit=FAST)
        self._names = {}
        a = BitfinexAdapter(rest, live=self.live, limits=self.limits, environ=self.environ, sleep=self.slept.append,
                            **self.kw)
        a.state_path = None
        return a

    def production(self, live, environ):
        self.venue.info[21] = None                       # a real account's key
        return super().production(live, environ)

    def orders_sent(self):
        return [s.replace(str(cid_of("c-1")), "c-1").replace(str(cid_of("c-2")), "c-2").replace(str(cid_of("c-3")), "c-3")
                for s in self.venue.posted]

    def fill(self, client_id, fraction, price):
        self.venue.fill(cid_of(client_id), fraction, price)

    def cancel_at_venue(self, client_id):
        o = self.venue.by_cid(cid_of(client_id))
        o[13] = "CANCELED"
        self.venue.closed[o[0]] = self.venue.orders.pop(o[0])


class TestBitfinexContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return BitfinexHarness


def adapter_on(script, paper=True, **kw):
    slept: list[float] = []
    rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=script, sleep=slept.append, rate_limit=FAST)
    a = BitfinexAdapter(rest, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a.paper = paper
    a._connected = True
    return a, slept


def req(**kw):
    base = {"client_id": "c-1", "symbol": "BTC/USD", "quantity": 0.1}
    base.update(kw)
    return OrderRequest(**base)


class TestKeyIsTheGuard:
    def test_a_real_accounts_key_without_arming_is_refused_and_writes_nothing(self):
        h = BitfinexHarness()
        h.venue.info[21] = None
        a = h.make_adapter(LIVE_URL)
        with pytest.raises(AdapterError, match="not a paper-trading"):
            a.connect()
        assert not any("/auth/w/" in u for _m, u in h.venue.requests)

    def test_a_paper_key_trades_and_says_so(self):
        h = BitfinexHarness()
        h.adapter.connect()
        assert h.adapter.mode == "paper" and not h.adapter.armed
        assert any("paper-trading sub-account" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_another_host_is_refused(self):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url="https://api.example.invalid/v2",
                           transport=Script(ok([])))
        with pytest.raises(AdapterError, match="not Bitfinex"):
            BitfinexAdapter(rest, environ={}).connect()


class TestSigning:
    def test_signature_and_increasing_nonce(self):
        script = Script(ok(fixture("wallets.json")))
        a, _ = adapter_on(script)
        a.rest.clock = lambda: 1000.0
        a._read("/auth/r/wallets")
        a._read("/auth/r/wallets", {"x": 1})
        (_m1, _u1, h1, _b1), (_m2, _u2, h2, b2) = script.calls
        assert h1["bfx-signature"] == signature("/auth/r/wallets", h1["bfx-nonce"], "", SECRET)
        assert h2["bfx-signature"] == signature("/auth/r/wallets", h2["bfx-nonce"], b2.decode(), SECRET)
        assert int(h2["bfx-nonce"]) == int(h1["bfx-nonce"]) + 1 == 1_000_001

    def test_public_tickers_are_not_signed(self):
        script = Script(ok([["tBTCUSD", 0, 0, 0, 0, 0, 0, 50000, 0, 0, 0, 0]]))
        a, _ = adapter_on(script)
        assert a._prices() == {"tBTCUSD": 50000.0}
        assert "bfx-signature" not in script.calls[0][2] and "api-pub.bitfinex.com" in script.calls[0][1]


class TestOrders:
    def adapter(self):
        h = BitfinexHarness()
        h.adapter.connect()
        return h.adapter

    def test_pairs(self):
        assert pair_of("BTC/USD") == "tBTCUSD" and pair_of("TESTBTC/TESTUSD") == "tTESTBTC:TESTUSD"
        assert pair_of("tBTCUSD") == "tBTCUSD"
        with pytest.raises(ValueError):
            pair_of("BTCUSD")

    def test_bodies(self):
        a = self.adapter()
        assert a.translate(req()) == {"symbol": "tBTCUSD", "amount": "0.1", "cid": cid_of("c-1"), "type": "EXCHANGE MARKET",
                                      "price": "0"}
        lim = a.translate(req(quantity=-0.1, order_type="LMT", limit_price=50000, tif="IOC"))
        assert lim["type"] == "EXCHANGE IOC" and lim["amount"] == "-0.1" and lim["price"] == "50000"
        stp = a.translate(req(order_type="STP LMT", stop_price=51000, limit_price=51500, tif="GTC"))
        assert stp["type"] == "EXCHANGE STOP LIMIT" and stp["price"] == "51000" and stp["price_aux_limit"] == "51500"

    @pytest.mark.parametrize("kw,match", [({"order_type": "LMT", "limit_price": 1.0}, "no day orders"),
                                          ({"order_type": "LMT", "tif": "GTC"}, "limit price"),
                                          ({"order_type": "STP", "stop_price": 1.0}, "GTC"),
                                          ({"order_type": "MOC"}, "no Bitfinex"), ({"quantity": -500.0}, "cannot sell")])
    def test_refused_before_sending(self, kw, match):
        with pytest.raises(ValueError, match=match):
            self.adapter().translate(req(**kw))

    @pytest.mark.parametrize("text,active,want", [("ACTIVE", True, "working"), ("EXECUTED @ 50000.0(0.1)", False, "filled"),
                                                  ("PARTIALLY FILLED @ 1(0.05)", True, "partial"),
                                                  ("PARTIALLY FILLED @ 1(0.05)", False, "canceled"),
                                                  ("IOC CANCELED", False, "canceled"), ("INSUFFICIENT BALANCE (U1)", False, "canceled"),
                                                  ("RSN_PAUSE", False, "canceled")])
    def test_statuses(self, text, active, want):
        assert status_of(text, active) == want

    def test_unknown_status_and_short_rows_are_errors(self):
        with pytest.raises(BitfinexFormatError):
            status_of("TELEPORTED", True)
        with pytest.raises(BitfinexFormatError):
            parse_order([1, 2, 3], "c", True)

    def test_fee_in_the_base_is_valued_in_the_quote(self):
        h = BitfinexHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 0.1))
        h.fill("c-1", 1.0, 50000.0)
        h.venue.trades[-1][9], h.venue.trades[-1][10] = -0.0002, "BTC"
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert e.commission == pytest.approx(0.0002 * 50000)


class TestAccount:
    def test_exchange_wallet_only_and_an_unpriced_asset_named(self):
        h = BitfinexHarness()
        h.venue.wallets[1][2] = 0.6
        h.adapter.connect()
        snap = h.adapter.snapshot()
        assert snap.cash == 10000 and snap.positions == (("tBTCUSD", 0.6, 0.0),)
        assert snap.net_liquidation == pytest.approx(10000 + 0.6 * 50000)
        assert any("XYZ" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_full_sync_reads_the_trades_of_our_orders(self):
        h = BitfinexHarness(since=0)
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 0.1))
        drain_all(h.adapter)
        h.fill("twa-1", 1.0, 50000.0)
        snap = h.adapter.snapshot(full_sync=True)
        assert [e.quantity for e in snap.executions] == [pytest.approx(0.1)]

    def test_credentials(self):
        with pytest.raises(AdapterError) as e:
            credentials({"BITFINEX_API_KEY": KEY})
        assert "BITFINEX_API_SECRET" in str(e.value) and KEY not in str(e.value)


class TestErrors:
    def test_err_rate_limit_on_a_read_waits_sixty_seconds(self):
        a, slept = adapter_on(Script(ok({"error": "ERR_RATE_LIMIT"}, 200), ok(fixture("wallets.json"))))
        assert a._balances()["USD"] == 10000 and slept == [60.0]

    def test_err_rate_limit_on_an_order_is_a_refusal(self):
        a, _ = adapter_on(Script(ok(fixture("wallets.json")), ok({"error": "ERR_RATE_LIMIT"}, 200)))
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "ERR_RATE_LIMIT" in rej.reason and "UNCONFIRMED" not in rej.reason

    def test_an_error_notification_is_a_refusal(self):
        a, _ = adapter_on(Script(ok(fixture("wallets.json")), ok(note(None, "ERROR", "Invalid order: minimum size"))))
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "minimum size" in rej.reason and "UNCONFIRMED" not in rej.reason

    def test_a_timeout_on_an_order_is_looked_up_by_cid_then_the_history(self):
        script = Script(ok(fixture("wallets.json")), TimeoutError("timed out"), ok([]), ok([]))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason
        assert [p for _m, p in script.paths][-2:] == ["/v2/auth/r/orders", "/v2/auth/r/orders/hist"]
        assert json.loads(script.calls[2][3])["cid"] == cid_of("c-1")

    def test_a_5xx_on_an_order_is_found_again(self):
        found = fixture("order.json")
        found[2], found[6], found[7] = cid_of("c-1"), 0.1, 0.1
        a, _ = adapter_on(Script(ok(fixture("wallets.json")), ok(["error", 10000, "unknown"], 500), ok([found])))
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "1747566428"

    @pytest.mark.parametrize("answer", [ok("<html>"), ok([1, 2]), ok(note([[1]]))])
    def test_a_malformed_answer_to_an_order_is_unconfirmed(self, answer):
        a, _ = adapter_on(Script(ok(fixture("wallets.json")), answer, ok([]), ok([])))
        a.place(req())
        out = a.drain()
        assert of_type(out, Ack) == [] and "UNCONFIRMED" in of_type(out, Rejected)[0].reason

    def test_a_refused_key_names_the_causes(self):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), transport=Script(ok(["error", 10100, "apikey: invalid"], 401)))
        with pytest.raises(RestError, match="nonce") as e:
            BitfinexAdapter(rest, environ={}).connect()
        assert KEY not in str(e.value)

    def test_unreadable_wallets_are_a_down_connection(self):
        a, _ = adapter_on(Script(ok({"wallets": 1})))
        assert a.snapshot().cash is None and any(isinstance(m, Connection) for m in a.drain())
