"""Alpaca (tradewind.live.alpaca), without the network and without a key.

The venue below is a small in-memory Alpaca speaking the REST shapes of the documentation
(``tests/fixtures/alpaca`` are hand-written from docs.alpaca.markets, not recorded). It runs the
broker contract (``broker_contract.py``) and the Alpaca specifics: the order mapping, the
statuses, the executions named alike from a poll and from the stream, the stream thread on a
scripted connection, the daily account on paper.
"""

from __future__ import annotations

import json
import os
import queue
import urllib.parse
import uuid

import pytest
from broker_contract import BrokerContract

from tradewind.live import RiskLimits
from tradewind.live.adapter import AdapterError
from tradewind.live.alpaca import (
    LIVE_URL,
    PAPER_URL,
    AlpacaAdapter,
    TradeUpdateStream,
    exec_id,
    make_client,
    norm,
    order_payload,
    parse_order,
    parse_time,
)
from tradewind.live.messages import Ack, Canceled, Execution, OrderRequest, Rejected
from tradewind.live.rest import HttpResponse, RestError, SecretSet

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "alpaca")
KEY = "PKSENTINELKEY-not-a-real-key"
SECRET = "sentinel-secret-never-to-be-seen-0123456789"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload.get("result", payload) if isinstance(payload, dict) and "result" in payload else payload


class Venue:
    """An Alpaca that answers from memory. ``transport`` is what the client calls."""

    def __init__(self):
        self.account = fixture("account.json")
        self.positions = fixture("positions.json")
        self.orders: dict[str, dict] = {}
        self.activities: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.posted: list[str] = []
        self._reject: str | None = None
        self._net: bool | None = None
        self._throttle: int | None = None
        self._echo = False
        self._n = 0

    # -- scripting -------------------------------------------------------------------------
    def reject_next(self, text):
        self._reject = text

    def by_client(self, client_id):
        return next(o for o in self.orders.values() if o["client_order_id"] == client_id)

    # -- the wire --------------------------------------------------------------------------
    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        query = dict(urllib.parse.parse_qsl(parts.query))
        if headers.get("APCA-API-KEY-ID") != KEY or headers.get("APCA-API-SECRET-KEY") != SECRET:
            return HttpResponse(401, json.dumps({"message": "unauthorized."}))
        if method == "GET" and self._throttle is not None:
            retry, self._throttle = self._throttle, None
            return HttpResponse(429, json.dumps({"message": "rate limit exceeded"}), {"Retry-After": str(retry)})
        path = parts.path
        if method == "GET" and path == "/v2/account":
            return HttpResponse(200, json.dumps(self.account))
        if method == "GET" and path == "/v2/positions":
            return HttpResponse(200, json.dumps(self.positions))
        if method == "GET" and path == "/v2/orders":
            rows = [o for o in self.orders.values()
                    if query.get("status", "open") == "all" or o["status"] in ("accepted", "new", "partially_filled")]
            return HttpResponse(200, json.dumps(rows[::-1]))
        if method == "GET" and path == "/v2/orders:by_client_order_id":
            found = [o for o in self.orders.values() if o["client_order_id"] == query.get("client_order_id")]
            return HttpResponse(200, json.dumps(found[0])) if found else HttpResponse(
                404, json.dumps({"code": 40410000, "message": "order not found"}))
        if method == "POST" and path == "/v2/orders":
            return self._post(body)
        if method == "DELETE" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[1]
            if oid not in self.orders:
                return HttpResponse(404, json.dumps({"message": "order not found"}))
            return HttpResponse(204, "")
        if method == "GET" and path == "/v2/account/activities/FILL":
            rows = [a for a in self.activities if "order_id" not in query or a["order_id"] == query["order_id"]]
            return HttpResponse(200, json.dumps(rows))
        return HttpResponse(404, json.dumps({"message": f"no route {method} {path}"}))

    def _post(self, body):
        text = body.decode()
        self.posted.append(text)
        req = json.loads(text)
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(req)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" key={KEY} secret={SECRET}"
            return HttpResponse(422, json.dumps({"code": 40310000, "message": msg}))
        if self._echo:
            return HttpResponse(403, json.dumps({"code": 40310000, "message": f"forbidden for {KEY}/{SECRET}"}))
        return HttpResponse(200, json.dumps(self._make(req)))

    def _make(self, req):
        self._n += 1
        order = dict(fixture("order_new.json"))
        order.update(id=str(uuid.UUID(int=self._n)), client_order_id=req["client_order_id"], symbol=req["symbol"],
                     qty=req["qty"], side=req["side"], type=req["type"], time_in_force=req["time_in_force"],
                     status="accepted", filled_qty="0")
        self.orders[order["id"]] = order
        return order

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        total = float(o["qty"])
        cum = round(total * fraction, 8)
        done = float(o["filled_qty"])
        if cum <= done:
            return
        o["filled_qty"] = f"{cum:g}"
        o["status"] = "filled" if cum >= total else "partially_filled"
        self.activities.append({
            "id": f"2026121109300{self._n}{len(self.activities)}::{o['id']}", "activity_type": "FILL",
            "type": "fill" if cum >= total else "partial_fill", "order_id": o["id"], "order_status": o["status"],
            "symbol": o["symbol"], "side": o["side"], "qty": f"{cum - done:g}", "price": f"{price:g}",
            "cum_qty": f"{cum:g}", "leaves_qty": f"{total - cum:g}",
            "transaction_time": "2026-12-11T14:30:00.000000000Z"})


class AlpacaHarness:
    secrets = (KEY, SECRET)
    real_hosts = ("//api.alpaca.markets",)         # the paper host is //paper-api.alpaca.markets

    def __init__(self, *, live=False, environ=None, limits=None, base_url=PAPER_URL, **kw):
        self.venue = Venue()
        self.slept: list[float] = []
        self.environ = {} if environ is None else environ
        self.limits = limits
        self.live = live
        self.kw = {"poll_every": 0.0, **kw}       # the contract polls at every drain
        self.adapter = self._adapter(base_url)

    def _adapter(self, base_url):
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append)
        return AlpacaAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                             sleep=self.slept.append, **self.kw)

    @property
    def requests(self):
        return [(m, u) for m, u in self.venue.requests if "alpaca.markets" in u]

    def production(self, live, environ):
        self.live, self.environ = live, environ
        return self._adapter(LIVE_URL)

    def request(self, client_id, quantity, **fields):
        return OrderRequest(client_id, fields.pop("symbol", "AAPL"), float(quantity), **fields)

    def orders_sent(self):
        return list(self.venue.posted)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_client(client_id)["status"] = "canceled"

    def reject_next(self, text):
        self.venue.reject_next(text)

    def break_network_on_next_order(self, still_accepted):
        self.venue._net = still_accepted

    def throttle_next_read(self, retry_after):
        self.venue._throttle = retry_after

    def make_failures_echo_secrets(self):
        self.venue._echo = True


class TestAlpacaContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return AlpacaHarness


# --------------------------------------------------------------------------------------------- #
# What Alpaca adds                                                                              #
# --------------------------------------------------------------------------------------------- #
def req(**kw):
    base = {"client_id": "c-1", "symbol": "AAPL", "quantity": 10.0}
    base.update(kw)
    return OrderRequest(**base)


class TestOrderMapping:
    def test_market_on_open(self):
        p = order_payload(req(tif="OPG"), "c-1")
        assert p == {"symbol": "AAPL", "qty": "10", "side": "buy", "type": "market", "time_in_force": "opg",
                     "client_order_id": "c-1"}

    def test_sell_limit_and_stop_limit(self):
        p = order_payload(req(quantity=-3, order_type="LMT", limit_price=150.25, tif="GTC"), "x")
        assert p["side"] == "sell" and p["limit_price"] == "150.25" and p["time_in_force"] == "gtc"
        p = order_payload(req(order_type="STP LMT", limit_price=99, stop_price=100), "x")
        assert p["type"] == "stop_limit" and p["stop_price"] == "100" and p["limit_price"] == "99"

    def test_market_on_close(self):
        p = order_payload(req(order_type="MOC"), "x")
        assert p["type"] == "market" and p["time_in_force"] == "cls"

    @pytest.mark.parametrize("kw", [
        {"tif": "GTD", "good_till": 1},                                   # gtd is for event contracts
        {"order_type": "LMT"},                                            # no limit price
        {"order_type": "STP"},                                            # no stop price
        {"quantity": 1.5, "order_type": "LMT", "limit_price": 10.0, "tif": "GTC"},   # fractional: day only
        {"quantity": 0.0000000001},                                       # below the 9 decimals Alpaca keeps
        {"order_type": "LMT", "limit_price": 0.00001},                    # rounds to nothing at the increment
        {"symbol": "BTC/USD", "tif": "DAY"},                              # crypto: gtc or ioc
        {"symbol": "BTC/USD", "order_type": "STP", "stop_price": 1.0, "tif": "GTC"},
    ])
    def test_what_alpaca_cannot_do_is_refused(self, kw):
        with pytest.raises(ValueError):
            order_payload(req(**kw), "x")

    def test_fractional_market_day_and_crypto_gtc(self):
        assert order_payload(req(quantity=1.5), "x")["qty"] == "1.5"
        p = order_payload(req(symbol="BTC/USD", quantity=0.25, tif="GTC"), "x")
        assert p["symbol"] == "BTC/USD" and p["time_in_force"] == "gtc"

    def test_long_client_ids_are_hashed_deterministically(self):
        a = AlpacaAdapter(None, environ={})
        long = "x" * 200
        assert a.token_of("short") == "short"
        assert a.token_of(long) == a.token_of(long) and len(a.token_of(long)) <= 128 and a.token_of(long) != long


class TestParsing:
    def test_time_with_nanoseconds(self):
        assert parse_time("2026-12-11T14:30:01.000000000Z") == parse_time("2026-12-11T14:30:01Z")
        assert parse_time("2026-12-11T14:30:00.123456789Z") % 1_000_000_000 == 123456789
        assert parse_time(None) == 0 and parse_time("not a time") == 0

    def test_order_fixture(self):
        o = fixture("order_new.json")
        v = parse_order(o, {"tw-test-0001": "c-1"}.get)
        assert (v.client_id, v.broker_id, v.quantity, v.status) == ("c-1", o["id"], 10.0, "working")
        assert parse_order(o, {}.get) is None                    # not ours

    @pytest.mark.parametrize("status,reduced", [
        ("new", "working"), ("pending_new", "working"), ("partially_filled", "partial"), ("filled", "filled"),
        ("canceled", "canceled"), ("expired", "expired"), ("rejected", "rejected"), ("suspended", "rejected"),
        ("done_for_day", "working"),
    ])
    def test_statuses(self, status, reduced):
        o = dict(fixture("order_new.json"), status=status)
        assert parse_order(o, lambda _t: "c").status == reduced

    def test_positions_snapshot_names_and_signs(self):
        h = AlpacaHarness(symbols=("BTC/USD",))
        h.adapter.connect()
        pos = {s: (q, a) for s, q, a in h.adapter.snapshot().positions}
        assert pos["AAPL"] == (5.0, 100.0) and pos["TSLA"] == (-3.0, 200.0)
        assert pos["BTC/USD"] == (0.5, 60000.0)                  # reported under the strategy's name
        assert norm("BTC/USD") == norm("BTCUSD")


class TestExecutions:
    def test_activities_fixture_names_executions_like_the_stream(self):
        stream_fill = fixture("trade_update_fill.json")["data"]
        a = AlpacaAdapter(None, environ={})
        a._client["tw-test-0001"] = "c-1"
        items = a.parse_update(stream_fill)
        fills = [i for i in items if hasattr(i, "exec_id")]
        assert fills[0].exec_id == exec_id("61e69015-8549-4bfd-b9c3-01e75843f47d", 10.0)
        activity = fixture("activities_fill.json")[1]                    # the second fill: cum_qty 10
        assert exec_id(activity["order_id"], float(activity["cum_qty"])) == fills[0].exec_id
        assert fills[0].quantity == 6.0 and fills[0].price == 101.6

    def test_full_sync_lists_the_session_executions(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.fill("c-1", 0.5, 100.0)
        h.fill("c-1", 1.0, 101.0)
        snap = h.adapter.snapshot(full_sync=True)
        assert [e.quantity for e in snap.executions] == [5.0, 5.0]
        later = [m for m in h.adapter.drain() if isinstance(m, Execution)]
        assert later == [], "a full sync's executions are not reported twice"

    def test_open_orders_of_ours_only(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.venue.orders["foreign"] = dict(fixture("order_new.json"), id="foreign", client_order_id="someone-else")
        snap = h.adapter.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["c-1"]

    def test_restart_follows_working_orders_from_the_state_file(self, tmp_path):
        state = str(tmp_path / "state.json")
        h = AlpacaHarness(state_path=state)
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h2 = AlpacaHarness(state_path=state)
        h2.venue = h.venue
        h2.adapter = h2._adapter(PAPER_URL)
        h2.adapter.connect()
        snap = h2.adapter.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["c-1"]
        h2.fill("c-1", 1.0, 100.0)
        assert [e.client_id for e in h2.adapter.drain() if isinstance(e, Execution)] == ["c-1"]

    def test_rejected_by_the_broker_after_acceptance(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.venue.by_client("c-1")["status"] = "rejected"
        out = h.adapter.drain() + h.adapter.drain()
        assert [m.client_id for m in out if isinstance(m, Rejected)] == ["c-1"]

    def test_expired_is_a_cancellation_flagged_expired(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.venue.by_client("c-1")["status"] = "expired"
        out = [m for m in h.adapter.drain() + h.adapter.drain() if isinstance(m, Canceled)]
        assert len(out) == 1 and out[0].expired

    def test_ack_then_nothing_while_working(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        out = h.adapter.drain() + h.adapter.drain()
        assert [type(m) for m in out if not hasattr(m, "message")] == [Ack]


class TestSafety:
    def test_wrong_key_is_an_error_naming_no_secret(self):
        h = AlpacaHarness()
        bad = make_client(SecretSet(key="wrong", secret="wrong"), transport=h.venue.transport)
        with pytest.raises(RestError) as err:
            AlpacaAdapter(bad, environ={}).connect()
        assert err.value.status == 401 and KEY not in str(err.value)

    def test_unknown_base_url_is_refused(self):
        h = AlpacaHarness()
        rest = make_client(SecretSet(key=KEY, secret=SECRET), base_url="https://example.invalid",
                           transport=h.venue.transport)
        with pytest.raises(AdapterError):
            AlpacaAdapter(rest, environ={}).connect()
        assert h.venue.requests == []

    def test_non_usd_account_is_refused(self):
        h = AlpacaHarness()
        h.venue.account["currency"] = "EUR"
        with pytest.raises(AdapterError):
            h.adapter.connect()

    def test_risk_limits_see_the_position(self):
        h = AlpacaHarness(limits=RiskLimits(allow_short=False))
        h.adapter.connect()
        h.adapter.place(h.request("c-1", -8))                   # holds 5 AAPL: would go short
        assert [m.reason for m in h.adapter.drain() if isinstance(m, Rejected)]
        assert h.orders_sent() == []

    def test_credentials_from_environment(self):
        from tradewind.live.alpaca import credentials

        with pytest.raises(AdapterError) as err:
            credentials({})
        assert "ALPACA_API_KEY_ID" in str(err.value) and "ALPACA_API_SECRET_KEY" in str(err.value)
        s = credentials({"ALPACA_API_KEY_ID": KEY, "ALPACA_API_SECRET_KEY": SECRET})
        assert KEY not in repr(s) and SECRET not in repr(s)


# --------------------------------------------------------------------------------------------- #
# The stream                                                                                    #
# --------------------------------------------------------------------------------------------- #
class ScriptedSocket:
    """A connection that answers the auth, the listen, then plays ``frames`` and ends."""

    def __init__(self, frames, authorized=True):
        self.sent: list[dict] = []
        self.incoming: queue.Queue = queue.Queue()
        self.incoming.put(json.dumps({"stream": "authorization",
                                      "data": {"status": "authorized" if authorized else "unauthorized"}}))
        self.incoming.put(json.dumps({"stream": "listening", "data": {"streams": ["trade_updates"]}}))
        for f in frames:
            self.incoming.put(f)
        self.closed = False

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout=None):
        try:
            return self.incoming.get(timeout=0.2)
        except queue.Empty:
            raise TimeoutError from None

    def close(self):
        self.closed = True


class TestStream:
    def test_fill_event_from_a_binary_frame(self):
        frame = json.dumps(fixture("trade_update_fill.json")).encode()       # the paper stream sends bytes
        sock = ScriptedSocket([frame])
        h = AlpacaHarness(stream=True, stream_factory=lambda url: sock)
        h.adapter.connect()
        h.adapter.place(h.request("tw-test-0001", 10))
        # the venue made its own client id: tell the adapter this one is ours
        h.adapter._client["tw-test-0001"] = "tw-test-0001"
        got = []
        for _ in range(50):
            got += [m for m in h.adapter.drain() if isinstance(m, Execution)]
            if got:
                break
            h.adapter.idle(0.0)
            import time

            time.sleep(0.02)
        h.adapter.disconnect()
        assert sock.sent[0]["action"] == "auth" and sock.sent[0]["key"] == KEY
        assert sock.sent[1] == {"action": "listen", "data": {"streams": ["trade_updates"]}}
        assert got and got[0].quantity == 6.0 and got[0].exec_id.endswith("@10")
        assert sock.closed

    def test_unauthorized_key_goes_down_without_the_secret(self):
        secrets = SecretSet(key=KEY, secret=SECRET)
        sock = ScriptedSocket([], authorized=False)
        stream = TradeUpdateStream("wss://x/stream", secrets, connect=lambda url: sock,
                                   sleep=lambda s: stream._stop.set(), delays=(0.0,))
        stream.start()
        for _ in range(100):
            events = stream.drain()
            if events:
                break
            import time

            time.sleep(0.02)
        stream.stop()
        assert events and events[0][0] == "down" and "refused" in events[0][1]
        assert SECRET not in events[0][1]

    def test_missing_websockets_package_says_how_to_install(self, monkeypatch):
        import builtins

        real = builtins.__import__

        def fake(name, *a, **k):
            if name.startswith("websockets"):
                raise ImportError(name)
            return real(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", fake)
        with pytest.raises(AdapterError) as err:
            TradeUpdateStream._default_connect("wss://x")
        assert "tradewind[alpaca]" in str(err.value)
