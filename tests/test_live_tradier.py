"""Tradier (tradewind.live.tradier), without the network and without a key.

The venue below is a small in-memory Tradier speaking the REST shapes of the documentation
(``tests/fixtures/tradier`` are hand-written from docs.tradier.com, not recorded). It runs the
broker contract (``broker_contract.py``) and the Tradier specifics: the side chosen from the
position, the three JSON shapes of a list, executions priced from the average price, the quota
answer (HTTP 400), and the error paths (401, 429, time-out, malformed answers) that must end in a
typed error or a message, never in a silent fallback.
"""

from __future__ import annotations

import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import SINCE_NS

from tradewind.live import RiskLimits
from tradewind.live.adapter import AdapterError
from tradewind.live.messages import Ack, Connection, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import HttpResponse, RestError, SecretSet
from tradewind.live.tradier import (
    LIVE_URL,
    PAPER_URL,
    TradierAdapter,
    TradierFormatError,
    credentials,
    make_client,
    parse_order,
    quota_transport,
    rows,
)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "tradier")
TOKEN = "SENTINEL-tradier-token-never-to-be-seen-0123"
ACCOUNT = "VA00000001"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def ok(body, status=200, headers=None):
    return HttpResponse(status, body if isinstance(body, str) else json.dumps(body), headers or {})


class Venue:
    """A Tradier that answers from memory. ``transport`` is what the client calls."""

    def __init__(self):
        self.profile = fixture("profile.json")
        self.balances = fixture("balances.json")
        self.positions = fixture("positions.json")
        self.orders: dict[int, dict] = {}
        self.requests: list[tuple[str, str]] = []
        self.posted: list[str] = []
        self._reject: str | None = None
        self._net: bool | None = None
        self._throttle: int | None = None
        self._echo = False
        self._n = 257000

    def reject_next(self, text):
        self._reject = text

    def by_tag(self, tag):
        return next(o for o in self.orders.values() if o["tag"] == tag)

    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return ok(fixture("fault_401.json"), 401)
        if method == "GET" and self._throttle is not None:
            retry, self._throttle = self._throttle, None
            return ok({"fault": {"faultstring": "slow down"}}, 429, {"Retry-After": str(retry)})
        if method == "GET" and self._echo:
            return ok({"fault": {"faultstring": f"forbidden for {TOKEN}"}}, 403)
        path = parts.path
        base = f"/v1/accounts/{ACCOUNT}"
        if method == "GET" and path == "/v1/user/profile":
            return ok(self.profile)
        if method == "GET" and path == base + "/balances":
            return ok(self.balances)
        if method == "GET" and path == base + "/positions":
            return ok(self.positions)
        if method == "GET" and path == base + "/orders":
            rows_ = list(self.orders.values())
            return ok({"orders": "null"} if not rows_ else {"orders": {"order": rows_[0] if len(rows_) == 1 else rows_}})
        if method == "POST" and path == base + "/orders":
            return self._post(body)
        if method == "DELETE" and path.startswith(base + "/orders/"):
            oid = int(path.rsplit("/", 1)[1])
            if oid not in self.orders:
                return ok({"errors": {"error": ["No such order"]}}, 404)
            return ok({"order": {"id": oid, "status": "ok"}})
        return ok({"fault": {"faultstring": f"no route {method} {path}"}}, 404)

    def _post(self, body):
        text = body.decode()
        self.posted.append(text)
        req = dict(urllib.parse.parse_qsl(text))
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(req)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" token={TOKEN}"
            return ok({"errors": {"error": [msg]}}, 400)
        if self._echo:
            return ok({"fault": {"faultstring": f"forbidden for {TOKEN}"}}, 403)
        return ok(self._make(req))

    def _make(self, req):
        self._n += 1
        row = dict(fixture("order_row.json"))
        row.update(id=self._n, symbol=req["symbol"], side=req["side"], quantity=float(req["quantity"]),
                   type=req["type"], duration=req["duration"], tag=req["tag"], status="open",
                   remaining_quantity=float(req["quantity"]), exec_quantity=0.0, avg_fill_price=0.0)
        self.orders[self._n] = row
        return {"order": {"id": self._n, "status": "ok"}}

    def fill(self, tag, fraction, price):
        o = self.by_tag(tag)
        total = o["quantity"]
        cum = round(total * fraction, 8)
        done = o["exec_quantity"]
        if cum <= done:
            return
        o["avg_fill_price"] = (o["avg_fill_price"] * done + price * (cum - done)) / cum
        o.update(exec_quantity=cum, last_fill_price=price, last_fill_quantity=cum - done,
                 remaining_quantity=total - cum, status="filled" if cum >= total else "partially_filled",
                 transaction_date="2026-12-11T14:31:00.000Z")


class TradierHarness:
    secrets = (TOKEN,)
    real_hosts = ("//api.tradier.com",)         # the sandbox host is //sandbox.tradier.com

    def __init__(self, *, live=False, environ=None, limits=None, base_url=PAPER_URL, **kw):
        self.venue = Venue()
        self.slept: list[float] = []
        self.environ = {} if environ is None else environ
        self.limits = limits
        self.live = live
        self.kw = {"poll_every": 0.0, "since": SINCE_NS, **kw}       # the fixtures are stamped 2026-12-11
        self.adapter = self._adapter(base_url)

    def _adapter(self, base_url):
        rest = make_client(SecretSet(token=TOKEN), base_url=base_url, transport=self.venue.transport,
                           sleep=self.slept.append)
        return TradierAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                              sleep=self.slept.append, **self.kw)

    @property
    def requests(self):
        return [(m, u) for m, u in self.venue.requests if "tradier.com" in u]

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
        self.venue.by_tag(client_id)["status"] = "canceled"

    def reject_next(self, text):
        self.venue.reject_next(text)

    def break_network_on_next_order(self, still_accepted):
        self.venue._net = still_accepted

    def throttle_next_read(self, retry_after):
        self.venue._throttle = retry_after

    def make_failures_echo_secrets(self):
        self.venue._echo = True


class TestTradierContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return TradierHarness


# --------------------------------------------------------------------------------------------- #
# Scripted transports for the error paths                                                       #
# --------------------------------------------------------------------------------------------- #
class Script:
    """A transport that plays ``steps`` in order: a response, or an exception to raise. Calls
    after the script ends repeat the last step."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls: list[tuple[str, str]] = []
        self.urls: list[str] = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, urllib.parse.urlsplit(url).path))
        self.urls.append(url)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step


def adapter_on(script, slept=None, **kw):
    slept = [] if slept is None else slept
    rest = make_client(SecretSet(token=TOKEN), transport=script, sleep=slept.append)
    a = TradierAdapter(rest, account_id=ACCOUNT, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a._connected = True                                   # the session itself is tested elsewhere
    return a, slept


def quota():
    return ok(fixture("quota_400.json"), 400)


def quota_text(expires_ms=None):
    """The documented shape: a plain-text body "Quota Violation: Expires <epoch ms>"."""
    body = "Quota Violation" + (f": Expires {expires_ms}" if expires_ms is not None else "")
    return HttpResponse(400, body, {"Content-Type": "plain/text"})


def req(**kw):
    base = {"client_id": "c-1", "symbol": "AAPL", "quantity": 10.0}
    base.update(kw)
    return OrderRequest(**base)


# --------------------------------------------------------------------------------------------- #
# What Tradier adds                                                                             #
# --------------------------------------------------------------------------------------------- #
class TestJsonShapes:
    @pytest.mark.parametrize("payload,n", [
        ({"orders": "null"}, 0),
        ({"orders": {"order": {"id": 1}}}, 1),
        ({"orders": {"order": [{"id": 1}, {"id": 2}]}}, 2),
        ({"orders": None}, 0),
    ])
    def test_three_shapes_of_a_list(self, payload, n):
        assert len(rows(payload, "orders", "order")) == n

    @pytest.mark.parametrize("payload", [
        [], "garbage", {"orders": "unexpected"}, {"orders": {"order": 7}}, {"orders": {"order": [1, 2]}},
        {"errors": {"error": ["x"]}}, {"fault": {"faultstring": "x"}},
    ])
    def test_anything_else_is_a_typed_error_not_an_empty_list(self, payload):
        with pytest.raises(TradierFormatError):
            rows(payload, "orders", "order")

    def test_positions_fixtures(self):
        a, _ = adapter_on(Script(ok(fixture("positions.json"))))
        assert a.fetch_positions() == [("AAPL", 10.0, 140.0), ("TSLA", -5.0, 100.0)]
        a, _ = adapter_on(Script(ok(fixture("positions_single.json"))))
        assert a.fetch_positions() == [("AAPL", 10.0, 140.0)]
        a, _ = adapter_on(Script(ok({"positions": "null"})))
        assert a.fetch_positions() == []

    def test_balances_fixture(self):
        a, _ = adapter_on(Script(ok(fixture("balances.json"))))
        assert a.fetch_account() == (99000.0, 100420.5)

    def test_balances_without_the_fields_are_an_error(self):
        a, _ = adapter_on(Script(ok({"balances": {"account_type": "margin"}})))
        with pytest.raises(TradierFormatError):
            a.fetch_account()


class TestOrderMapping:
    def positioned(self, qty):
        a, _ = adapter_on(Script(ok({"positions": {"position": {"cost_basis": 1.0, "id": 1, "quantity": qty,
                                                                  "symbol": "AAPL"}}} if qty else {"positions": "null"})))
        return a

    def test_buy_and_sell_with_no_position(self):
        p = self.positioned(0).translate(req())
        assert p == {"class": "equity", "symbol": "AAPL", "side": "buy", "quantity": "10", "type": "market",
                     "duration": "day", "tag": "c-1"}
        assert self.positioned(0).translate(req(quantity=-3))["side"] == "sell_short"

    def test_side_follows_the_position(self):
        assert self.positioned(10).translate(req(quantity=-4))["side"] == "sell"
        assert self.positioned(-10).translate(req(quantity=4))["side"] == "buy_to_cover"

    def test_crossing_zero_is_refused(self):
        with pytest.raises(ValueError, match="two orders"):
            self.positioned(3).translate(req(quantity=-5))
        with pytest.raises(ValueError, match="two orders"):
            self.positioned(-3).translate(req(quantity=5))

    def test_unreadable_positions_refuse_the_order(self):
        a, _ = adapter_on(Script(ok({"fault": {"faultstring": "x"}}, 500)), )
        a.rest.retries = 0
        with pytest.raises(ValueError, match="positions could not be read"):
            a.translate(req())

    def test_limit_stop_and_gtc(self):
        p = self.positioned(0).translate(req(order_type="STP LMT", limit_price=99.5, stop_price=100, tif="GTC"))
        assert p["type"] == "stop_limit" and p["price"] == "99.5" and p["stop"] == "100" and p["duration"] == "gtc"

    @pytest.mark.parametrize("kw", [
        {"tif": "OPG"}, {"tif": "GTD", "good_till": 1}, {"order_type": "MOC"},
        {"order_type": "LMT"}, {"order_type": "STP"}, {"quantity": 1.5},
    ])
    def test_what_tradier_cannot_do_is_refused(self, kw):
        with pytest.raises(ValueError):
            self.positioned(0).translate(req(**kw))

    def test_tag_is_the_client_id_when_allowed_else_a_hash(self):
        a, _ = adapter_on(Script(ok({})))
        assert a.token_of("twa-2026-12-11-3") == "twa-2026-12-11-3"
        h = a.token_of("has space_and_underscore")
        assert h.startswith("tw") and h == a.token_of("has space_and_underscore") and "_" not in h

    def test_parse_order(self):
        o = parse_order(fixture("order_row.json"), "tw-test-0001")
        assert (o.broker_id, o.symbol, o.quantity, o.status) == ("228749", "AAPL", 10.0, "working")
        with pytest.raises(TradierFormatError, match="unknown"):
            parse_order({**fixture("order_row.json"), "status": "teleported"}, "x")
        with pytest.raises(TradierFormatError, match="without an id"):
            parse_order({"status": "open"}, "x")


class TestExecutions:
    def test_partial_fills_are_priced_from_the_average(self):
        h = TradierHarness()
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 10))
        drain_all(h.adapter)
        h.fill("c-1", 0.4, 100.0)
        h.fill("c-1", 1.0, 101.0)               # two partials between two polls: one execution at their average
        (e,) = of_type(h.adapter.drain(), Execution)
        assert e.quantity == 10 and e.price == pytest.approx(100.6)

    def test_full_sync_repeats_the_executions_already_reported(self):
        h = TradierHarness()
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 10))
        drain_all(h.adapter)
        h.fill("twa-1", 0.4, 100.0)
        first = of_type(h.adapter.drain(), Execution)
        h.fill("twa-1", 1.0, 101.0)
        snap = h.adapter.snapshot(full_sync=True)
        h.adapter.drain()
        ids = [e.exec_id for e in snap.executions]
        assert first[0].exec_id in ids and len(ids) == len(set(ids)) == 2
        assert sum(e.quantity for e in snap.executions) == 10, "the full sync counts the order once"

    def test_executed_with_no_price_is_an_error_not_a_zero_price(self):
        a, _ = adapter_on(Script(ok({"orders": {"order": {**fixture("order_row.json"), "exec_quantity": 5.0}}})))
        from tradewind.live.rest import _Working

        with pytest.raises(TradierFormatError, match="no fill price"):
            a.fetch_fills([_Working("c-1", "228749", "AAPL", 10.0)])

    def test_restart_follows_open_orders_by_tag(self):
        h = TradierHarness(state_path=None)
        h.adapter.connect()
        h.adapter.place(h.request("twa-9", 10))
        drain_all(h.adapter)
        fresh = TradierHarness()
        fresh.venue = h.venue
        a = fresh._adapter(PAPER_URL)
        a.rest.transport = quota_transport(h.venue.transport)
        a.connect()
        snap = a.snapshot()
        assert [o.client_id for o in snap.open_orders] == ["twa-9"]

    def test_orders_of_others_are_not_ours(self):
        h = TradierHarness()
        h.adapter.connect()
        h.venue._make({"symbol": "MSFT", "side": "buy", "quantity": "5", "type": "market", "duration": "day",
                       "tag": "somebody-elses"})
        assert h.adapter.snapshot().open_orders == ()


class TestSession:
    def test_the_only_account_is_used(self):
        h = TradierHarness()
        h.adapter.connect()
        assert h.adapter.account_id == ACCOUNT

    def test_several_accounts_need_a_choice(self):
        h = TradierHarness()
        acct = h.venue.profile["profile"]["account"]
        h.venue.profile["profile"]["account"] = [acct, {**acct, "account_number": "VA00000002"}]
        with pytest.raises(AdapterError, match="TRADIER_ACCOUNT_ID"):
            h.adapter.connect()
        h2 = TradierHarness(environ={"TRADIER_ACCOUNT_ID": ACCOUNT})
        h2.venue.profile = h.venue.profile
        h2.adapter.connect()
        assert h2.adapter.account_id == ACCOUNT

    def test_an_account_that_is_not_the_logins_is_refused(self):
        h = TradierHarness(account_id="VA99999999")
        with pytest.raises(AdapterError, match="not one of this login"):
            h.adapter.connect()

    def test_credentials_from_environment_name_the_variable_not_the_value(self):
        with pytest.raises(AdapterError) as err:
            credentials({})
        assert "TRADIER_ACCESS_TOKEN" in str(err.value)
        assert credentials({"TRADIER_ACCESS_TOKEN": TOKEN}).get("token") == TOKEN

    def test_unknown_base_url_is_refused(self):
        h = TradierHarness(base_url="https://elsewhere.example/v1")
        with pytest.raises(AdapterError, match="not a known tradier paper endpoint"):
            h.adapter.connect()

    def test_no_futures_no_daily_run_flag(self):
        assert TradierAdapter.order_types == ("MKT", "LMT", "STP", "STP LMT")


# --------------------------------------------------------------------------------------------- #
# Errors: 401, 429, quota, time-out, malformed answers                                          #
# --------------------------------------------------------------------------------------------- #
class TestErrors:
    def test_bad_token_is_a_401_that_says_which_environment_and_names_no_secret(self):
        h = TradierHarness()
        h.adapter.rest = make_client(SecretSet(token="another-" + TOKEN), transport=h.venue.transport)
        with pytest.raises(RestError) as err:
            h.adapter.connect()
        assert err.value.status == 401 and "other environment" in str(err.value)
        assert TOKEN not in str(err.value) and TOKEN not in err.value.body

    def test_429_with_retry_after_is_waited_out_then_succeeds(self):
        script = Script(ok({}, 429, {"Retry-After": "7"}), ok(fixture("balances.json")))
        a, slept = adapter_on(script)
        assert a.fetch_account()[0] == 99000.0
        assert slept == [7.0] and len(script.calls) == 2

    def test_429_that_never_ends_is_a_typed_error(self):
        script = Script(ok({}, 429, {"Retry-After": "1"}))
        a, _ = adapter_on(script)
        with pytest.raises(RestError) as err:
            a.fetch_account()
        assert err.value.status == 429 and len(script.calls) == a.rest.retries + 1

    def test_the_quota_answer_of_a_read_is_a_wait(self):
        script = Script(quota(), ok(fixture("balances.json")))
        a, slept = adapter_on(script)
        assert a.fetch_account()[1] == 100420.5
        assert slept == [60.0]

    def test_the_quota_wait_follows_the_expiry_header(self):
        expiry = {"X-Ratelimit-Expiry": str((1_800_000_000 + 12) * 1000)}
        script = Script(HttpResponse(400, json.dumps(fixture("quota_400.json")), expiry), ok(fixture("balances.json")))
        slept = []
        rest = make_client(SecretSet(token=TOKEN), transport=script, sleep=slept.append, clock=lambda: 1_800_000_000.0)
        a = TradierAdapter(rest, account_id=ACCOUNT, environ={})
        a.fetch_account()
        assert slept == [12.0]

    def test_the_plain_text_quota_answer_is_read_and_its_expiry_followed(self):
        script = Script(quota_text((1_800_000_000 + 9) * 1000), ok(fixture("balances.json")))
        slept = []
        rest = make_client(SecretSet(token=TOKEN), transport=script, sleep=slept.append, clock=lambda: 1_800_000_000.0)
        a = TradierAdapter(rest, account_id=ACCOUNT, environ={})
        assert a.fetch_account()[1] == 100420.5
        assert slept == [9.0]

    def test_an_error_inside_a_200_to_an_order_is_a_refusal_after_a_lookup(self):
        script = Script(ok({"positions": "null"}), ok({"errors": {"error": ["TradingDeniedForSecurity"]}}),
                        ok({"orders": "null"}))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "TradingDeniedForSecurity" in rej.reason and "UNCONFIRMED" not in rej.reason
        assert [m for m, _ in script.calls].count("POST") == 1 and script.calls[-1][0] == "GET"

    def test_an_error_inside_a_200_that_hides_an_order_is_found_by_its_tag(self):
        row = {**fixture("order_row.json"), "tag": "c-1"}
        script = Script(ok({"positions": "null"}), ok({"errors": {"error": ["OmsUnavailable"]}}),
                        ok({"orders": {"order": row}}))
        a, _ = adapter_on(script)
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "228749"

    def test_the_orders_listing_asks_for_a_large_page_and_reads_the_next(self):
        page = [{**fixture("order_row.json"), "id": i, "tag": "x"} for i in range(3)]
        script = Script(ok({"orders": {"order": page}}), ok({"orders": {"order": page[:1]}}))
        a, _ = adapter_on(script)
        a.PAGE = 3
        assert len(a._listing()) == 4
        queries = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query)) for u in script.urls]
        assert [q["page"] for q in queries] == ["1", "2"] and queries[0]["limit"] == "3"
        assert queries[0]["includeTags"] == "true"

    @pytest.mark.parametrize("status,want", [("pending_cancel", "working"), ("cancelled", "canceled"),
                                             ("canceled", "canceled")])
    def test_documented_statuses(self, status, want):
        assert parse_order({**fixture("order_row.json"), "status": status}, "c").status == want

    def test_the_quota_answer_of_an_order_is_a_refusal_never_a_retry(self):
        script = Script(ok(fixture("positions.json")), quota())
        a, slept = adapter_on(script)
        a.place(req(symbol="MSFT"))
        (rej,) = of_type(a.drain(), Rejected)
        assert "Quota Violation" in rej.reason and "UNCONFIRMED" not in rej.reason
        assert [m for m, _ in script.calls].count("POST") == 1 and slept == []

    def test_a_400_that_is_not_a_quota_is_not_rewritten(self):
        script = Script(ok(fixture("error_400.json"), 400))
        a, slept = adapter_on(script)
        with pytest.raises(RestError) as err:
            a.fetch_account()
        assert err.value.status == 400 and "quantity" in str(err.value) and slept == []

    def test_a_timeout_on_a_read_is_retried_then_typed(self):
        script = Script(TimeoutError("timed out"))
        a, _ = adapter_on(script)
        with pytest.raises(RestError) as err:
            a.fetch_account()
        assert err.value.status == 0 and "network" in str(err.value) and len(script.calls) == a.rest.retries + 1

    def test_a_timeout_on_an_order_is_not_retried_and_says_unconfirmed(self):
        script = Script(ok({"positions": "null"}), TimeoutError("timed out"), ok({"orders": "null"}))
        a, _ = adapter_on(script)
        a.place(req())
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason and "do not resend" in rej.reason
        assert [m for m, _ in script.calls].count("POST") == 1

    @pytest.mark.parametrize("answer", [
        ok("<html>bad gateway</html>"),                       # not JSON
        ok('{"order": {"id": 1'),                             # truncated
        ok({"order": {"status": "ok"}}),                      # no id
        ok([]),
    ])
    def test_a_malformed_answer_to_an_order_is_unconfirmed_not_accepted(self, answer):
        script = Script(ok({"positions": "null"}), answer, ok({"orders": "null"}))
        a, _ = adapter_on(script)
        a.place(req())
        out = a.drain()
        assert of_type(out, Ack) == []
        (rej,) = of_type(out, Rejected)
        assert "UNCONFIRMED" in rej.reason

    def test_a_malformed_answer_that_hides_an_accepted_order_is_found_by_its_tag(self):
        row = {**fixture("order_row.json"), "tag": "c-1"}
        script = Script(ok({"positions": "null"}), ok("<html>"), ok({"orders": {"order": row}}))
        a, _ = adapter_on(script)
        a.place(req())
        (ack,) = of_type(drain_all(a), Ack)
        assert ack.broker_id == "228749" and [m for m, _ in script.calls].count("POST") == 1

    def test_a_poll_with_an_unknown_status_is_a_notice_and_the_order_stays_working(self):
        script = Script(ok({"positions": "null"}), ok({"order": {"id": 5, "status": "ok"}}),
                        ok({"orders": {"order": {**fixture("order_row.json"), "id": 5, "status": "teleported",
                                                 "tag": "c-1"}}}))
        a, _ = adapter_on(script)
        a.place(req())
        out = drain_all(a)
        assert any("unknown Tradier order status" in n.message for n in of_type(out, Notice))
        assert "c-1" in a._working

    def test_an_unreadable_snapshot_is_a_down_connection_never_zeros(self):
        script = Script(ok("<html>"))
        a, _ = adapter_on(script)
        snap = a.snapshot()
        assert snap.cash is None and snap.net_liquidation is None
        assert any(isinstance(m, Connection) and not m.connected for m in a.drain())

    def test_a_5xx_on_a_read_is_retried_and_on_an_order_is_not(self):
        script = Script(ok({}, 503), ok(fixture("balances.json")))
        a, slept = adapter_on(script)
        assert a.fetch_account()[0] == 99000.0 and slept == [1.0]
        script = Script(ok({"positions": "null"}), ok({}, 503), ok({"orders": "null"}))
        a, _ = adapter_on(script)
        a.place(req())
        assert [m for m, _ in script.calls].count("POST") == 1
        (rej,) = of_type(a.drain(), Rejected)
        assert "UNCONFIRMED" in rej.reason

    def test_production_is_refused_without_both_keys_even_with_a_client_given(self):
        a = TradierAdapter(make_client(SecretSet(token=TOKEN), base_url=LIVE_URL, transport=Script(ok({}))),
                           live=True, environ={})
        with pytest.raises(AdapterError, match="production endpoint"):
            a.connect()

    def test_risk_limits_see_the_position(self):
        script = Script(ok(fixture("positions.json")))
        a, _ = adapter_on(script, limits=RiskLimits(max_position_notional=1000))
        a.place(req(quantity=5, order_type="LMT", limit_price=100.0))
        (rej,) = of_type(a.drain(), Rejected)
        assert "max_position_notional" in rej.reason
