"""Defects found by the adversarial review of PR #80 (order safety), each pinned: redirects and
credentials, ambiguous answers on an order, executions of another order, a final status that
outruns its fills, ids used twice, a lost state file, an empty allow-list. No network, no key."""

from __future__ import annotations

import functools
import http.server
import json
import threading
import urllib.request

import pytest
from test_live_alpaca import KEY, SECRET, AlpacaHarness

from tradewind.live import rest
from tradewind.live.alpaca import PAPER_URL, AlpacaAdapter
from tradewind.live.daily.__main__ import make_account, parser
from tradewind.live.daily.aggregate import ProposedOrder
from tradewind.live.daily.alpaca_account import AlpacaAccount
from tradewind.live.messages import Ack, Canceled, Execution, OrderRequest, Rejected
from tradewind.live.rest import HttpResponse, PreparedRequest, RestClient, RestError, SecretSet


def of_type(items, cls):
    return [m for m in items if isinstance(m, cls)]


def order(symbol, quantity, price=100.0):
    return ProposedOrder(symbol, quantity, price, 0.0, quantity, quantity)


# --- the transport ------------------------------------------------------------------------------
class _Server:
    def __init__(self, handler):
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_redirect_is_not_followed_and_the_keys_stay_home(monkeypatch):
    monkeypatch.setattr(rest._OPENER, "open", functools.partial(urllib.request.OpenerDirector.open, rest._OPENER))
    seen: list[dict] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        log_message = lambda *a: None

    target = _Server(Target)

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", target.url + "/v2/orders")
            self.end_headers()

        log_message = lambda *a: None

    origin = _Server(Redirector)
    try:
        resp = rest.urllib_transport("GET", origin.url + "/x", {"APCA-API-KEY-ID": KEY}, None, 5.0)
    finally:
        origin.close()
        target.close()
    assert resp.status == 302 and seen == []


# --- secrets ------------------------------------------------------------------------------------
def test_a_secret_cut_by_the_truncation_is_still_scrubbed():
    secret = "S" * 40
    body = "x" * 190 + secret                                  # the cut at 200 would split the secret
    auth = rest.HeaderAuth(SecretSet(secret=secret), {"X": "secret"})
    c = RestClient("https://x.test", auth, transport=lambda *a: HttpResponse(502, body), retries=0)
    with pytest.raises(RestError) as err:
        c.get("/a")
    assert "SSSS" not in err.value.body and "SSSS" not in str(err.value)
    c2 = RestClient("https://x.test", auth, transport=lambda *a: HttpResponse(200, body), retries=0)
    with pytest.raises(RestError) as err:
        c2.get("/a")
    assert "SSSS" not in str(err.value)


def test_a_prepared_request_does_not_show_its_headers():
    assert "KEY123" not in repr(PreparedRequest("GET", "u", "/p", headers={"K": "KEY123"}))


def test_a_broken_http_stream_is_a_network_error_not_a_crash():
    import http.client

    def boom(*a):
        raise http.client.IncompleteRead(b"x")

    with pytest.raises(RestError) as err:
        RestClient("https://x.test", None, transport=boom).post("/o", {})
    assert err.value.status == 0


# --- an ambiguous answer on an order -------------------------------------------------------------
class TestAmbiguous:
    def _h(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.drain()
        return h

    def test_an_unreadable_200_is_looked_up_not_called_a_refusal(self):
        h = self._h()
        real = h.venue._post

        def post(body):
            real(body)                                       # accepted at the venue ...
            return HttpResponse(200, "<html>gateway</html>")  # ... but the answer is garbage

        h.venue._post = post
        h.adapter.place(h.request("c-1", 10))
        out = h.adapter.drain()
        assert [a.client_id for a in of_type(out, Ack)] == ["c-1"] and of_type(out, Rejected) == []
        assert len(h.orders_sent()) == 1

    def test_a_non_object_answer_is_ambiguous_too(self):
        h = self._h()
        real = h.venue._post
        h.venue._post = lambda body: (real(body), HttpResponse(200, "[1, 2]"))[1]
        h.adapter.place(h.request("c-1", 10))
        assert [a.client_id for a in of_type(h.adapter.drain(), Ack)] == ["c-1"]

    def test_not_found_says_unconfirmed_and_never_resends(self):
        h = self._h()
        h.venue._post = lambda body: HttpResponse(504, "")
        h.adapter.place(h.request("c-1", 10))
        rej = of_type(h.adapter.drain(), Rejected)
        assert len(rej) == 1 and "UNCONFIRMED" in rej[0].reason and "do not resend" in rej[0].reason

    def test_a_client_id_used_before_is_not_taken_for_the_new_order(self):
        h = self._h()
        h.adapter.place(h.request("c-1", 10))                # yesterday's order, same id
        h.adapter.drain()
        h.venue._post = lambda body: HttpResponse(504, "")   # today's, the same id, another symbol
        h.adapter.place(h.request("c-1", 3, symbol="MSFT"))
        out = h.adapter.drain()
        assert of_type(out, Ack) == [] and len(of_type(out, Rejected)) == 1

    def test_the_guard_is_checked_again_before_each_order(self):
        h = self._h()
        h.adapter.rest.base_url = "https://api.alpaca.markets"        # swapped after connect
        r = h.adapter.submit(h.request("c-1", 1))
        assert r["status"] == "refused" and "production" in r["reason"] and h.orders_sent() == []


# --- executions ----------------------------------------------------------------------------------
class TestExecutions:
    def test_an_activity_of_another_order_is_never_ours(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.adapter.drain()
        # a server that ignores the order_id parameter returns the whole account's fills
        h.venue.activities.append({"id": "z1", "activity_type": "FILL", "order_id": "someone-elses-order",
                                   "symbol": "TSLA", "side": "buy", "qty": "99", "price": "1", "cum_qty": "99",
                                   "transaction_time": "2026-12-11T14:30:00Z"})
        h.venue.transport_real = h.venue.transport
        real = h.venue.transport

        def transport(method, url, headers, body, timeout):
            return real(method, url.replace("order_id=", "ignored="), headers, body, timeout)

        h.adapter.rest.transport = transport
        assert of_type(h.adapter.drain(), Execution) == []

    def test_a_fill_between_the_fills_and_the_order_is_not_lost(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.adapter.drain()
        real = h.adapter.fetch_fills
        calls = {"n": 0}

        def late(working):                                   # the fills are read, then the order fills
            calls["n"] += 1
            out = real(working)
            if calls["n"] == 1:
                h.fill("c-1", 1.0, 101.0)
            return out

        h.adapter.fetch_fills = late
        first = h.adapter.drain()
        assert of_type(first, Execution) == []               # the order says filled, no fill seen yet ...
        second = h.adapter.drain()                           # ... the next poll finds it
        assert [e.quantity for e in of_type(second, Execution)] == [10.0]

    def test_a_cancel_with_a_partial_fill_reports_the_fill_first(self):
        h = AlpacaHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        h.adapter.drain()
        h.fill("c-1", 0.4, 100.0)
        h.cancel_at_venue("c-1")
        h.venue.by_client("c-1")["filled_qty"] = "4"
        out = h.adapter.drain()
        kinds = [type(m) for m in out if isinstance(m, (Execution, Canceled))]
        assert kinds == [Execution, Canceled]


# --- restart --------------------------------------------------------------------------------------
def test_working_orders_are_recognised_without_the_state_file(tmp_path):
    h = AlpacaHarness(state_path=str(tmp_path / "state.json"))
    h.adapter.connect()
    h.adapter.place(h.request("twa-20261210-0001", 10))
    h.adapter.drain()
    (tmp_path / "state.json").unlink()                       # the file is lost
    again = AlpacaHarness(state_path=str(tmp_path / "state.json"))
    again.venue = h.venue
    again.adapter = again._adapter(PAPER_URL)
    again.adapter.rest.transport = h.venue.transport
    again.adapter.connect()
    snap = again.adapter.snapshot(full_sync=True)
    assert [o.client_id for o in snap.open_orders] == ["twa-20261210-0001"]


def test_an_order_of_someone_else_is_still_not_ours():
    a = AlpacaAdapter(None, environ={})
    assert a.client_of("manual-123") is None and a.client_of("twa-20261210-0001") == "twa-20261210-0001"


# --- the daily run -------------------------------------------------------------------------------
class TestDailyLimits:
    def test_an_empty_allow_list_refuses_everything(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALPACA_API_KEY_ID", KEY)
        monkeypatch.setenv("ALPACA_API_SECRET_KEY", SECRET)
        h = AlpacaHarness()
        args = parser().parse_args(["--meta", "m.yaml", "--broker", "alpaca", "--alpaca-allowed", ""])
        monkeypatch.setattr("tradewind.live.daily.alpaca_account.AlpacaAdapter",
                            lambda **kw: AlpacaAdapter(h.adapter.rest, **{k: v for k, v in kw.items() if k != "environ"}))
        acc = make_account(args, str(tmp_path), True)
        rows = acc.place([order("AAPL", 1)], "2026-12-10")
        assert rows[0]["status"] == "refused" and h.venue.posted == []

    @pytest.mark.parametrize("limit", [float("nan"), float("inf"), -1.0])
    def test_an_unusable_notional_limit_is_an_error(self, limit):
        h = AlpacaHarness()
        with pytest.raises(Exception, match="not a usable limit"):
            AlpacaAccount(adapter=h.adapter, max_order_notional=limit)

    def test_a_nan_quantity_is_refused_not_sent(self):
        h = AlpacaHarness()
        acc = AlpacaAccount(send=True, adapter=h.adapter, max_order_notional=1000.0)
        rows = acc.place([order("AAPL", float("nan"))], "2026-12-10")
        assert rows[0]["status"] == "refused" and h.venue.posted == []

    def test_the_run_cannot_arm_the_adapter_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("TRADEWIND_ALPACA_LIVE", "1")
        h = AlpacaHarness(environ={"TRADEWIND_ALPACA_LIVE": "1"})
        acc = AlpacaAccount(send=True, adapter=h.adapter)
        assert not acc.adapter.armed and acc.adapter.rest.base_url == PAPER_URL


def test_a_refusal_with_a_known_status_is_not_ambiguous():
    assert rest._is_definite_refusal(RestError("x", 422)) and rest._is_definite_refusal(RestError("x", 403))
    for status in (0, 200, 302, 408, 500, 503):
        assert not rest._is_definite_refusal(RestError("x", status))
    _ = (json, OrderRequest)
