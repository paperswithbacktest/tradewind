"""The Kraken adapter against a simulated Kraken spot REST API (``sim_kraken.py``, from Kraken's published
OpenAPI file and guides) over a real HTTP stack: urllib, ``http.client``, a socket on 127.0.0.1. No key (invented
strings only), no account, no broker, and **validation mode** is the default of the adapter under test.

What is checked: the order state machine (open, partly executed, executed, cancelled, expired, refused), the
retries (a read waited out on a 429 / ``EAPI:Rate limit exceeded`` / ``EService: Throttled``, a 5xx on a read, an
order never sent twice), the idempotence of ``cl_ord_id`` after a lost answer, a cut answer, an error page and a
time-out, the executions counted once across a restart (and past the 50 of a first ``TradesHistory`` page), the stop
on a refused key, the double lock of production (validation mode unless ``live=True`` and ``TRADEWIND_KRAKEN_LIVE=1``),
and that no secret reaches a repr, a log, an error, a message or the state file. Every request and answer is also
validated against the specification.
"""

from __future__ import annotations

import base64
import json
import logging
import pathlib
import time
from decimal import Decimal

import pytest
from sim_kraken import KrakenSim
from spec_contract import FormSpecChecker, load_spec
from spec_sim import Fault, SimServer, allow_loopback

from tradewind.live import kraken
from tradewind.live.kraken import (
    LIVE_ENV,
    Credentials,
    KrakenAdapter,
    KrakenError,
    KrakenREST,
)
from tradewind.live.messages import (
    Ack,
    Canceled,
    Connection,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
)

SPEC = load_spec("kraken-spot-rest.yaml")
KEY = "INVENTEDKEY-0123456789abcdef-not-real"
SECRET = base64.b64encode(b"invented-secret-never-to-be-seen-0123456789").decode()
ARMED = {LIVE_ENV: "1"}


class Clock:
    """A clock that only moves when something sleeps: waits are exact and tests do not wait."""

    def __init__(self):
        self.t = 1_900_000_000.0
        self.slept: list[float] = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s

    def ns(self):
        return int(self.t * 1e9)


class World:
    def __init__(self, tmp_path, *, timeout=5.0):
        self.sim = KrakenSim(KEY, SECRET, checker=FormSpecChecker(SPEC))
        self.server = SimServer(self.sim)
        self.clock = Clock()
        self.timeout = timeout
        self.state = str(tmp_path / "kraken-state.json")

    def rest(self, key=KEY, secret=SECRET, **kw) -> KrakenREST:
        return KrakenREST(Credentials(key, secret), transport=self.server.transport(kraken._https), now=self.clock.now,
                          sleep=self.clock.sleep, clock=self.clock.now, timeout=self.timeout, public_interval=0.0,
                          tier="pro", **kw)

    def adapter(self, *, live=False, environ=None, since=None, **kw) -> KrakenAdapter:
        return KrakenAdapter(self.rest(), live=live, environ=ARMED if environ is None and live else (environ or {}),
                             state_path=self.state, poll_every=0.0, clock_ns=self.clock.ns, monotonic=self.clock.now,
                             sleep=self.clock.sleep, since=since, **kw)

    def armed(self, **kw) -> KrakenAdapter:
        return self.adapter(live=True, environ=ARMED, **kw)

    def txid(self, i=-1):
        return list(self.sim.orders)[i]


@pytest.fixture
def world(tmp_path, monkeypatch):
    allow_loopback(monkeypatch)
    w = World(tmp_path)
    with w.server:
        yield w
    assert not w.sim.violations, "\n".join(w.sim.violations)


def messages(adapter, rounds=2):
    out: list = []
    for _ in range(rounds):
        out.extend(adapter.drain())
    return out


def kinds(items, cls):
    return [m for m in items if isinstance(m, cls)]


def req(cid="tw-1", qty=0.01, symbol="BTC", **kw) -> OrderRequest:
    return OrderRequest(cid, symbol, float(qty), kw.pop("order_type", "MKT"), **kw)


def connected(w, **kw):
    a = w.armed(**kw)
    a.connect()
    a.drain()
    return a


# --------------------------------------------------------------------------------------------- #
# validation mode and the double lock                                                           #
# --------------------------------------------------------------------------------------------- #
class TestValidationAndLock:
    def test_validation_mode_is_the_default_and_trades_nothing(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 0.01, order_type="LMT", limit_price=59_000.0, tif="GTC"))
        (r,) = kinds(messages(a), Rejected)
        assert r.reason.startswith("validated by Kraken (validate=true), not sent")
        (sent,) = world.server.requests("POST", "/0/private/AddOrder")
        assert b"validate=true" in sent["body"] and world.sim.orders == {}

    @pytest.mark.parametrize("live,environ", [
        (False, {}), (True, {}), (False, {LIVE_ENV: "1"}), (True, {LIVE_ENV: "0"}), (True, {LIVE_ENV: ""}),
        (True, {LIVE_ENV: "true"}), (True, {LIVE_ENV: "yes"}),
    ])
    def test_every_combination_but_both_keys_stays_in_validation(self, world, live, environ):
        a = world.adapter(live=live, environ=environ)
        a.connect()
        a.place(req("tw-1", 0.01))
        assert [type(m) for m in kinds(messages(a), (Ack, Rejected))] == [Rejected]
        assert world.sim.orders == {} and not a.armed

    def test_both_keys_arm_it(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.01))
        assert kinds(messages(a), Ack) and len(world.sim.orders) == 1 and a.armed
        assert b"validate" not in world.server.requests("POST", "/0/private/AddOrder")[0]["body"]


# --------------------------------------------------------------------------------------------- #
# the state machine                                                                             #
# --------------------------------------------------------------------------------------------- #
class TestStateMachine:
    def test_open_partly_executed_executed(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=59_000.04, tif="GTC"))
        assert [x.client_id for x in kinds(messages(a), Ack)] == ["tw-1"]
        txid = world.txid()
        o = world.sim.orders[txid]
        assert o["descr"]["price"] == "59000.0" and o["descr"]["ordertype"] == "limit"        # a buy goes down
        world.sim.execute(txid, 0.2, 58_990.0)
        assert [(e.quantity, e.price) for e in kinds(messages(a), Execution)] == [(0.2, 58990.0)]
        world.sim.execute(txid, 0.3, 58_995.0)
        assert [(e.quantity, e.price) for e in kinds(messages(a), Execution)] == [(0.3, 58995.0)]
        assert messages(a) == []
        snap = a.snapshot()
        assert [(s, round(q, 8)) for s, q, _ in snap.positions] == [("BTC", 0.5)] and snap.open_orders == ()

    def test_a_market_order_is_executed_and_reported_once(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.0, order_type="MKT"))           # no quantity: refused locally
        assert kinds(messages(a), Rejected) and world.sim.add_calls == 0
        a.place(req("tw-2", 0.01))
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [0.01] and [x.client_id for x in kinds(out, Ack)] == ["tw-2"]
        assert kinds(messages(a), Execution) == []

    def test_cancel_then_canceled(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        a.cancel("tw-1")
        assert world.sim.orders[world.txid()]["status"] == "canceled"
        assert [c.client_id for c in kinds(messages(a), Canceled)] == ["tw-1"]

    def test_partial_fill_then_cancel_keeps_the_partial(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        world.sim.execute(world.txid(), 0.1, 50_000.0)
        a.cancel("tw-1")
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [0.1] and [c.client_id for c in kinds(out, Canceled)] == ["tw-1"]

    def test_expired_is_a_cancellation_flagged_expired(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="DAY"))
        messages(a)
        world.sim.expire(world.txid())
        (c,) = kinds(messages(a), Canceled)
        assert c.expired

    @pytest.mark.parametrize("fields", [
        {"order_type": "MKT"},
        {"order_type": "LMT", "limit_price": 59_000.0, "tif": "GTC"},
        {"order_type": "LMT", "limit_price": 59_000.0, "tif": "DAY"},
        {"order_type": "LMT", "limit_price": 59_000.0, "tif": "GTD", "good_till": 1_900_100_000 * 10**9},
        {"order_type": "STP", "stop_price": 55_000.0, "qty": -0.1},
        {"order_type": "STP LMT", "stop_price": 55_000.0, "limit_price": 54_900.0, "qty": -0.1},
        {"symbol": "ETH", "qty": 0.5, "order_type": "LMT", "limit_price": 2_900.123456, "tif": "GTC"},
        {"symbol": "BTCUSD", "qty": 0.0123456789},
    ])
    def test_every_order_shape_is_taken_by_the_server(self, world, fields):
        world.sim.balances["XXBT"] = world.sim.balances["XETH"] = Decimal(5)
        a = connected(world)
        qty = fields.pop("qty", 0.01)
        a.place(req("tw-1", qty, **fields))
        out = messages(a)
        assert kinds(out, Ack) and not kinds(out, Rejected), [m.reason for m in kinds(out, Rejected)]

    def test_a_price_off_the_tick_is_rounded_in_the_prudent_direction(self, world):
        world.sim.balances["XXBT"] = Decimal(5)
        a = connected(world)
        a.place(req("tw-1", 0.01, order_type="LMT", limit_price=59_000.04, tif="GTC"))
        a.place(req("tw-2", -0.01, order_type="LMT", limit_price=59_000.04, tif="GTC"))
        a.place(req("tw-3", -0.01, order_type="STP", stop_price=55_000.04, tif="GTC"))
        out = messages(a)
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        prices = [o["descr"]["price"] for o in world.sim.orders.values()]
        assert prices == ["59000.0", "59000.1", "55000.0"]          # buy limit down, sell limit up, stop nearest

    def test_a_refusal_by_kraken_is_a_rejected_message_with_its_text_and_one_look_up(self, world):
        a = connected(world)
        world.server.inject(Fault("status", method="POST", match="AddOrder", status=200,
                                  body=json.dumps({"error": ["EOrder:Insufficient funds"]})))
        a.place(req("tw-1", 0.01))
        (r,) = kinds(messages(a), Rejected)
        assert "EOrder:Insufficient funds" in r.reason and "UNCONFIRMED" not in r.reason
        assert len(world.server.requests("POST", "AddOrder")) == 1 and not world.sim.orders

    def test_the_local_balance_guard_refuses_before_sending(self, world):
        a = connected(world)
        world.sim.balances["ZUSD"] = Decimal(10)
        a.place(req("tw-1", 1.0, symbol="ETH"))
        (r,) = kinds(messages(a), Rejected)
        assert "available" in r.reason and world.server.requests("POST", "AddOrder") == []

    def test_a_warning_is_not_an_error(self, world):
        """The answer of a call that went through may carry ``W...`` entries; the order is then held."""
        a = connected(world)
        world.sim.warn = "WGeneral:Deprecated field"
        a.place(req("tw-1", 0.01))
        out = messages(a)
        assert kinds(out, Ack) and not kinds(out, Rejected) and len(world.sim.orders) == 1


# --------------------------------------------------------------------------------------------- #
# retries, time-outs, idempotence                                                               #
# --------------------------------------------------------------------------------------------- #
class TestRetriesAndIdempotence:
    def test_a_throttled_read_is_waited_out_by_the_timestamp_of_the_answer(self, world):
        a = connected(world)
        world.sim.throttle = [f"EService: Throttled: {int(world.clock.t) + 7}"]
        assert a.snapshot().cash is not None
        assert 7.0 in world.clock.slept or any(abs(x - 7.0) < 1.5 for x in world.clock.slept)

    def test_the_rate_limit_error_is_waited_out(self, world):
        a = connected(world)
        world.sim.throttle = ["EAPI:Rate limit exceeded"]
        assert a.snapshot().cash is not None
        assert world.clock.slept[-1] == 2.0

    def test_http_429_with_retry_after_on_a_read_is_waited_out(self, world):
        a = connected(world)
        world.server.inject(Fault("status", method="POST", match="BalanceEx", status=429, body="Too Many Requests",
                                  headers={"Retry-After": "9"}))
        assert a.snapshot().cash is not None
        assert 9.0 in world.clock.slept

    def test_5xx_on_a_read_is_retried_with_the_backoff(self, world):
        a = connected(world)
        world.server.inject(Fault("status", method="POST", match="BalanceEx", status=503, body="<html>unavailable</html>", times=2))
        assert a.snapshot().cash is not None
        assert world.clock.slept[-2:] == [2.0, 5.0]

    def test_5xx_on_an_order_is_never_blindly_resent(self, world):
        a = connected(world)
        world.server.inject(Fault("status", method="POST", match="AddOrder", status=502, body="<html>bad gateway</html>"))
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(a)
        assert len(world.server.requests("POST", "AddOrder")) == 1
        (r,) = kinds(out, Rejected)
        assert "UNCONFIRMED" in r.reason and not world.sim.orders

    def test_an_error_page_after_the_order_was_taken_is_found_again(self, world):
        """A proxy answers 504 after Kraken took the order: it is held, and found by its ``cl_ord_id``."""
        a = connected(world)
        t = a.rest.transport

        def late_gateway(method, url, headers, body, timeout):
            r = t(method, url, headers, body, timeout)
            return (504, "<html>gateway timeout</html>") if url.endswith("AddOrder") else r

        a.rest.transport = late_gateway
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and not kinds(out, Rejected)
        assert len(world.sim.orders) == 1 and world.sim.add_calls == 1

    def test_a_lost_answer_does_not_duplicate_the_order(self, world):
        a = connected(world)
        world.server.inject(Fault("drop", method="POST", match="AddOrder"))         # taken, then the line is cut
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and not kinds(out, Rejected)
        assert len(world.sim.orders) == 1 and world.sim.add_calls == 1
        assert world.server.requests("POST", "OpenOrders")

    def test_a_lost_answer_to_a_market_order_that_already_executed_is_found_in_the_closed_orders(self, world):
        a = connected(world)
        world.server.inject(Fault("drop", method="POST", match="AddOrder"))
        a.place(req("tw-1", 0.01))
        out = messages(a, 3)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and not kinds(out, Rejected)
        assert [e.quantity for e in kinds(out, Execution)] == [0.01] and world.sim.add_calls == 1

    def test_a_truncated_answer_to_an_order_is_found_again(self, world):
        a = connected(world)
        world.server.inject(Fault("truncate", method="POST", match="AddOrder"))
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and len(world.sim.orders) == 1

    def test_a_lost_answer_with_nothing_at_kraken_is_unconfirmed_and_not_resent(self, world):
        a = connected(world)
        world.server.inject(Fault("drop_before", method="POST", match="AddOrder"))
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        (r,) = kinds(messages(a), Rejected)
        assert "UNCONFIRMED" in r.reason and world.sim.add_calls == 0 and len(world.server.requests("POST", "AddOrder")) == 1

    def test_a_timeout_then_a_new_send_does_not_duplicate(self, world):
        w = world
        w.timeout = 0.3
        a = connected(w)
        a.rest.timeout = 0.3
        w.server.inject(Fault("late", method="POST", match="AddOrder", seconds=0.8))      # taken, answered after the time-out
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(a)
        time.sleep(0.9)
        assert len(w.sim.orders) == 1 and (kinds(out, Ack) or kinds(out, Rejected))
        b = connected(w)
        b.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out2 = messages(b)
        assert len(w.sim.orders) == 1, "a second order exists"
        assert not kinds(out2, Rejected) and kinds(out2, Ack)

    def test_a_replayed_send_of_a_held_order_is_adopted_not_rejected(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        b = connected(world)                                     # a restart sends the same client id again
        b.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(b)
        assert len(world.sim.orders) == 1 and not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        world.sim.execute(world.txid(), 0.5, 50_000.0)
        assert [round(e.quantity, 8) for e in kinds(messages(b, 3), Execution)] == [0.5]

    def test_the_same_client_id_for_another_order_is_refused_not_adopted(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        b = connected(world)
        b.place(req("tw-1", 0.3, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        out = messages(b)
        assert kinds(out, Rejected) and len(world.sim.orders) == 1 and not kinds(out, Ack)


# --------------------------------------------------------------------------------------------- #
# executions across a restart                                                                   #
# --------------------------------------------------------------------------------------------- #
class TestRestart:
    def test_no_double_count_of_a_partial_fill_after_a_restart(self, world):
        a = connected(world, since=world.clock.ns() - 10**13)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        txid = world.txid()
        world.sim.execute(txid, 0.2, 49_990.0)
        first = kinds(messages(a), Execution)
        assert [e.quantity for e in first] == [0.2]
        b = world.armed(since=a.since)                           # the process dies; a new one starts
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["tw-1"]
        synced = {e.exec_id: e.quantity for e in snap.executions}
        assert {e.exec_id for e in first} <= set(synced), "the restart names the same execution differently"
        world.sim.execute(txid, 0.3, 49_995.0)
        later = kinds(messages(b, 3), Execution)
        assert [round(e.quantity, 8) for e in later] == [0.3], "the first 0.2 were counted again"
        assert round(sum(e.quantity for e in snap.executions) + sum(e.quantity for e in later), 8) == 0.5

    def test_a_resync_reads_every_page_of_the_trade_history(self, world):
        a = connected(world, since=world.clock.ns() - 10**13)
        a.place(req("tw-1", 1.0, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        txid = world.txid()
        for _ in range(120):                                   # 120 executions: three pages of fifty
            world.sim.execute(txid, 0.001, 50_000.0)
        b = world.armed(since=a.since)
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert len(snap.executions) == 120 and len({e.exec_id for e in snap.executions}) == 120
        assert round(sum(e.quantity for e in snap.executions), 8) == 0.12
        assert len(world.server.requests("POST", "TradesHistory")) == 3

    def test_the_state_file_holds_no_secret(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.01))
        text = pathlib.Path(world.state).read_text(encoding="utf-8")
        assert KEY not in text and SECRET not in text and json.loads(text)["cl_ord_id"]


# --------------------------------------------------------------------------------------------- #
# credentials, refusal, secrets                                                                 #
# --------------------------------------------------------------------------------------------- #
class TestCredentialsAndSecrets:
    def test_a_wrong_key_is_an_error_naming_no_secret(self, world):
        a = KrakenAdapter(world.rest(key="another-key"), environ={})
        with pytest.raises(KrakenError) as err:
            a.connect()
        assert "Invalid key" in str(err.value) and "another-key" not in str(err.value) and SECRET not in str(err.value)
        assert len(world.server.requests("POST", "/0/private/")) == 1

    @pytest.mark.parametrize("how", ["http401", "http403", "invalid_key", "invalid_signature", "permission_denied"])
    def test_a_key_refused_in_the_middle_of_a_session_stops_it_after_one_notice(self, world, how):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        if how.startswith("http"):
            world.sim.http_auth = int(how[4:])
        else:
            world.sim.error_auth = {"invalid_key": "EAPI:Invalid key", "invalid_signature": "EAPI:Invalid signature",
                                    "permission_denied": "EGeneral:Permission denied"}[how]
        n = len(world.server.requests("POST", "/0/private/"))
        out = []
        for _ in range(6):
            out += a.drain()
        assert len(world.server.requests("POST", "/0/private/")) - n <= 2, "the adapter keeps asking with a refused key"
        conn = kinds(out, Connection)
        assert len(conn) == 1 and not conn[0].connected and not a.is_connected()
        assert all(KEY not in m.message and SECRET not in m.message for m in out if hasattr(m, "message"))

    def test_an_unreadable_error_never_stops_the_session(self, world):
        a = connected(world)
        a.place(req("tw-1", 0.5, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        world.server.inject(Fault("status", method="POST", match="QueryOrders", status=500, body="boom", times=9))
        a.drain()
        assert a.is_connected()

    def test_no_secret_anywhere(self, world, caplog):
        caplog.set_level(logging.DEBUG)
        a = connected(world)
        a.place(req("tw-1", 0.01))
        world.server.inject(Fault("status", match="/0/private/", status=403, body=json.dumps(
            {"error": [f"EGeneral:Permission denied {KEY} / {SECRET}"]})))
        world.server.inject(Fault("status", match="/0/private/", status=500, body=f"boom {SECRET} {KEY}", times=4))
        seen = [repr(a), str(a), repr(a.rest), repr(a.rest.credentials)]
        for i in range(3):
            a.place(req(f"tw-{i + 2}", 0.01))
            seen += [repr(m) for m in messages(a)]
        try:
            a.snapshot(full_sync=True)
        except Exception as exc:  # noqa: BLE001
            seen.append(str(exc))
        seen += [repr(m) for m in a.drain()]
        seen += [caplog.text, pathlib.Path(world.state).read_text(encoding="utf-8")]
        joined = "\n".join(seen)
        assert KEY not in joined and SECRET not in joined
        assert all(SECRET not in (r["path"] + json.dumps(r["query"]) + r["body"].decode()) for r in world.server.log)
        assert all(r["headers"].get("API-Key") in (None, KEY) for r in world.server.log)

    def test_a_redirect_is_never_followed_with_the_key(self, world):
        """The shared transport refuses redirects: ``API-Key`` and ``API-Sign`` would follow ``Location``. A second
        simulated server stands where the redirect points; it must never receive a request."""

        class Elsewhere:
            def handle(self, method, path, query, headers, body):
                return 200, {}, json.dumps({"error": [], "result": {}})

        a = connected(world)
        with SimServer(Elsewhere()) as other:
            world.server.inject(Fault("status", method="POST", match="BalanceEx", status=302, body="", times=9,
                                      headers={"Location": f"http://127.0.0.1:{other.port}/0/private/BalanceEx"}))
            snap = a.snapshot()
            assert snap.cash is None
            assert other.log == [], "the key was sent where the redirect pointed"
            assert any(r["method"] == "POST" for r in world.server.log)

    def test_a_503_with_a_json_error_after_a_market_order_executed_finds_the_order_in_the_closed_ones(self, world):
        a = connected(world)
        t = a.rest.transport

        def unavailable(method, url, headers, body, timeout):
            r = t(method, url, headers, body, timeout)
            if url.endswith("AddOrder"):
                return 503, json.dumps({"error": ["EService:Unavailable"]})
            return r

        a.rest.transport = unavailable
        a.place(req("tw-1", 0.01))
        out = messages(a, 3)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and not kinds(out, Rejected)
        assert [e.quantity for e in kinds(out, Execution)] == [0.01] and world.sim.add_calls == 1

    def test_a_resync_that_hits_the_page_cap_says_so(self, world, monkeypatch):
        monkeypatch.setattr(kraken, "MAX_PAGES", 2)
        a = connected(world, since=world.clock.ns() - 10**13)
        a.place(req("tw-1", 1.0, order_type="LMT", limit_price=50_000.0, tif="GTC"))
        messages(a)
        for _ in range(120):
            world.sim.execute(world.txid(), 0.001, 50_000.0)
        b = world.armed(since=a.since)
        b.connect()
        b.drain()
        snap = b.snapshot(full_sync=True)
        assert len(snap.executions) == 100 and b.history_truncated
        assert any("cut after 2 pages" in n.message for n in kinds(b.drain(), Notice))
