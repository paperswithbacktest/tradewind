"""The OANDA adapter against a simulated OANDA v20 REST API (``sim_oanda.py``, from the public description
and pages) over a real HTTP stack: urllib, ``http.client``, a socket on 127.0.0.1. No token (invented strings
only), no account, no broker.

What is checked: the order state machine (accepted, filled in pieces, filled, cancelled, expired, rejected),
the retries (a 429 waited out, a 5xx on a read retried with the backoff, an order never sent twice), the
idempotence of ``clientExtensions.id`` after a lost answer, a cut answer and a time-out, the executions counted
once across a restart, the stop on a 401/403, the double lock of production, and that no secret reaches a repr,
a log, an error, a message or the state file. Every request and answer is also validated against the
description (``spec_contract``).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib

import pytest
from sim_oanda import OandaSim
from spec_contract import SpecChecker, load_spec
from spec_sim import Fault, SimServer, allow_loopback

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import (
    Ack,
    Canceled,
    Connection,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
)
from tradewind.live.oanda import LIVE_URL, PAPER_URL, OandaAdapter, make_client
from tradewind.live.rest import RestError, SecretSet

SPEC = load_spec("oanda-v20-openapi3.json")
TOKEN = "invented-oanda-token-0123456789abcdef-0123456789abcdef"
ACCOUNT = "101-004-7654321-001"


class World:
    """A sim, its server, and an adapter (or several: a restart) pointed at it."""

    def __init__(self, tmp_path, *, timeout=5.0):
        checker = SpecChecker(SPEC, host_map={"api-fxtrade.oanda.com": "api-fxpractice.oanda.com"})
        self.sim = OandaSim(TOKEN, ACCOUNT, checker=checker)
        self.server = SimServer(self.sim)
        self.slept: list[float] = []
        self.timeout = timeout
        self.state = str(tmp_path / "oanda-state.json")
        self.adapters: list[OandaAdapter] = []

    def adapter(self, *, base_url=PAPER_URL, live=False, environ=None, token=TOKEN, **kw) -> OandaAdapter:
        rest = make_client(SecretSet(token=token, account=ACCOUNT), base_url=base_url, transport=self.server.transport(),
                           sleep=self.slept.append, timeout=self.timeout)
        a = OandaAdapter(rest, live=live, environ={} if environ is None else environ, state_path=self.state,
                         poll_every=0.0, sleep=self.slept.append, **kw)
        self.adapters.append(a)
        return a

    def order(self, client_id=None):
        rows = list(self.sim.orders.values())
        return rows[-1] if client_id is None else self.sim.by_client(client_id)


@pytest.fixture
def world(tmp_path, monkeypatch):
    allow_loopback(monkeypatch)
    w = World(tmp_path)
    with w.server:
        yield w
    assert not w.sim.violations, "\n".join(w.sim.violations)       # the description said no to something


def messages(adapter, rounds=2):
    out: list = []
    for _ in range(rounds):
        out.extend(adapter.drain())
    return out


def kinds(items, cls):
    return [m for m in items if isinstance(m, cls)]


def req(client_id="tw-1", qty=1000.0, **kw) -> OrderRequest:
    kw.setdefault("order_type", "LMT")
    kw.setdefault("limit_price", 1.09)
    kw.setdefault("tif", "GTC")
    return OrderRequest(client_id, kw.pop("symbol", "EURUSD"), float(qty), **kw)


# --------------------------------------------------------------------------------------------- #
# the state machine                                                                             #
# --------------------------------------------------------------------------------------------- #
class TestStateMachine:
    def test_accepted_partly_filled_filled(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000, limit_price=1.0912345))
        assert [x.client_id for x in kinds(messages(a), Ack)] == ["tw-1"]
        o = world.order("tw-1")
        assert o["type"] == "LIMIT" and o["price"] == "1.09123" and o["timeInForce"] == "GTC" and o["units"] == "1000"
        world.sim.fill(o["id"], 400, 1.0912)
        assert [(e.quantity, e.price) for e in kinds(messages(a), Execution)] == [(400.0, 1.0912)]
        world.sim.fill(o["id"], 600, 1.0911)
        assert [(e.quantity, e.price) for e in kinds(messages(a), Execution)] == [(600.0, 1.0911)]
        assert messages(a) == [], "nothing more to say once the order is filled"
        snap = a.snapshot()
        assert [(s, q) for s, q, _ in snap.positions] == [("EURUSD", 1000.0)] and snap.open_orders == ()

    def test_a_market_order_is_filled_at_once_at_the_ask_and_a_sale_at_the_bid(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 500, order_type="MKT", limit_price=None, tif="DAY"))
        a.place(req("tw-2", -200, order_type="MKT", limit_price=None, tif="DAY"))
        out = messages(a)
        assert [(e.client_id, e.quantity, e.price) for e in kinds(out, Execution)] == [
            ("tw-1", 500.0, 1.1002), ("tw-2", -200.0, 1.1)]
        assert {s: q for s, q, _ in a.snapshot().positions} == {"EURUSD": 300.0}

    def test_cancel_then_canceled(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        a.cancel("tw-1")
        assert world.order("tw-1")["state"] == "CANCELLED"
        assert [c.client_id for c in kinds(messages(a), Canceled)] == ["tw-1"]

    def test_cancel_after_the_fill_is_quiet_and_the_fill_wins(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        world.sim.fill(world.order("tw-1")["id"], 1000, 1.09)        # filled before the cancel arrives
        a.cancel("tw-1")                                              # the sim answers 404: not pending
        out = messages(a)
        assert not kinds(out, Canceled) and len(kinds(out, Execution)) == 1
        assert not [n for n in kinds(out, Notice) if "cancel" in n.message]

    def test_partial_fill_then_cancel_keeps_the_partial(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        world.sim.fill(world.order("tw-1")["id"], 300, 1.09)
        a.cancel("tw-1")
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [300.0]
        assert [c.client_id for c in kinds(out, Canceled)] == ["tw-1"]

    def test_expired_is_a_cancellation_flagged_expired(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000, tif="DAY"))
        messages(a)
        world.sim.expire(world.order("tw-1")["id"])
        (c,) = kinds(messages(a), Canceled)
        assert c.expired

    @pytest.mark.parametrize("fields", [
        {"order_type": "MKT", "limit_price": None, "tif": "DAY"},
        {"order_type": "MKT", "limit_price": None, "tif": "IOC"},
        {"order_type": "LMT", "limit_price": 1.09},
        {"order_type": "LMT", "limit_price": 1.09, "tif": "DAY"},
        {"order_type": "LMT", "limit_price": 1.09, "tif": "GTD", "good_till": 1_900_000_000 * 10**9},
        {"order_type": "STP", "limit_price": None, "stop_price": 1.2},
        {"order_type": "STP LMT", "stop_price": 1.2, "limit_price": 1.2005},
        {"symbol": "USDJPY", "limit_price": 150.0},
        {"symbol": "XAU_USD", "qty": 1.26, "limit_price": 2600.0},
        {"symbol": "EUR/USD", "qty": -750.0},
    ])
    def test_every_order_shape_is_taken_by_the_server(self, world, fields):
        a = world.adapter()
        a.connect()
        qty = fields.pop("qty", 1000.0)
        a.place(req("tw-1", qty, **fields))
        out = messages(a)
        assert kinds(out, Ack) and not kinds(out, Rejected), [m.reason for m in kinds(out, Rejected)]

    def test_a_price_beyond_the_precision_is_rounded_not_refused(self, world):
        """OANDA rejects more decimals than ``displayPrecision`` (PRICE_PRECISION_EXCEEDED)."""
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000, limit_price=1.0912345))
        a.place(req("tw-2", -1000, limit_price=1.0912345))
        a.place(req("tw-3", 1000, symbol="USDJPY", limit_price=150.12345))
        a.place(req("tw-4", 1.26, symbol="XAU_USD", limit_price=2600.12345))
        out = messages(a)
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        assert world.order("tw-1")["price"] == "1.09123" and world.order("tw-2")["price"] == "1.09124"   # buy down, sell up
        assert world.order("tw-3")["price"] == "150.123" and world.order("tw-4")["price"] == "2600.123"
        assert world.order("tw-4")["units"] == "1.2"                                       # units cut to the precision

    def test_a_server_refusal_is_a_rejected_message_with_the_reason(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 5_000_000))
        (r,) = kinds(messages(a), Rejected)
        assert "INSUFFICIENT_MARGIN" in r.reason and "insufficient margin" in r.reason and not world.sim.orders

    def test_a_replacement_keeps_the_client_working_order(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        new = a.replace("tw-1", limit_price=1.0955)
        assert world.sim.orders[new]["price"] == "1.0955" and world.order("tw-1")["state"] == "CANCELLED"
        assert world.sim.orders[new]["replacesOrderID"]
        extra = world.sim.orders[new]["clientExtensions"]["id"]
        world.sim.fill(new, 1000, 1.0955)
        out = messages(a, 3)
        assert [(e.client_id, e.quantity) for e in kinds(out, Execution)] == [("tw-1", 1000.0)]
        assert not kinds(out, Canceled), "the replaced order is not a cancellation of the client's order"
        assert extra != "tw-1"


# --------------------------------------------------------------------------------------------- #
# retries, time-outs, idempotence                                                               #
# --------------------------------------------------------------------------------------------- #
class TestRetriesAndIdempotence:
    def test_429_is_waited_out_by_retry_after_and_the_order_is_sent_once(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/orders", status=429, body='{"errorMessage":"Too many requests"}',
                                  headers={"Retry-After": "7"}))
        a.place(req("tw-1", 1000))
        assert kinds(messages(a), Ack) and 7.0 in world.slept
        assert len(world.sim.orders) == 1

    def test_429_without_retry_after_uses_the_backoff(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="GET", match="/openPositions", status=429, body='{"errorMessage":"x"}'))
        assert a.snapshot().cash is not None and world.slept[-1] == 1.0

    def test_5xx_on_a_read_is_retried_with_the_backoff(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="GET", match="/openPositions", status=503, times=2))
        assert a.snapshot().cash is not None
        assert world.slept[-2:] == [1.0, 3.0]

    def test_5xx_on_an_order_is_never_blindly_resent(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/orders", status=502, body="bad gateway"))
        a.place(req("tw-1", 1000))
        out = messages(a)
        assert len(world.server.requests("POST", "/orders")) == 1
        (r,) = kinds(out, Rejected)
        assert "UNCONFIRMED" in r.reason and not world.sim.orders

    def test_a_lost_answer_does_not_duplicate_the_order(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop", method="POST", match="/orders"))        # taken, then the line is cut
        a.place(req("tw-1", 1000))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and not kinds(out, Rejected)
        assert len(world.sim.orders) == 1 and len(world.server.requests("POST", "/orders")) == 1
        assert world.server.requests("GET", "/orders/@tw-1")

    def test_a_lost_market_fill_is_found_and_its_execution_counted_once(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop", method="POST", match="/orders"))
        a.place(req("tw-1", 500, order_type="MKT", limit_price=None, tif="DAY"))
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [500.0] and len(world.sim.orders) == 1

    def test_a_timeout_then_a_new_send_does_not_duplicate(self, world):
        w = world
        w.timeout = 0.3
        a = w.adapter()
        a.connect()
        w.server.inject(Fault("delay", method="POST", match="/orders", seconds=0.8))   # taken late, the client gives up
        a.place(req("tw-1", 1000))
        out = messages(a)
        import time
        time.sleep(0.9)
        assert len(w.sim.orders) == 1
        a2 = w.adapter()
        a2.connect()
        a2.place(req("tw-1", 1000))                                  # the same order again: the same client id
        out2 = messages(a2)
        assert len(w.sim.orders) == 1, "a second order exists"
        assert not kinds(out2, Rejected), "the order is held at the broker: it is not a rejection"
        assert kinds(out2, Ack) or kinds(out, Ack)

    def test_a_replayed_send_of_a_held_order_is_adopted_not_rejected(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        b = world.adapter()                                      # a restart that sends the same client id again
        b.connect()
        b.place(req("tw-1", 1000))
        out = messages(b)
        assert len(world.sim.orders) == 1
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        world.sim.fill(world.order("tw-1")["id"], 1000, 1.09)
        assert [e.quantity for e in kinds(messages(b), Execution)] == [1000.0]

    def test_the_same_client_id_for_another_order_is_refused_not_adopted(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        b = world.adapter()
        b.connect()
        b.place(req("tw-1", -700))                                  # same id, another order
        out = messages(b)
        assert kinds(out, Rejected) and len(world.sim.orders) == 1

    def test_a_truncated_answer_to_an_order_is_found_again(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="POST", match="/orders"))
        a.place(req("tw-1", 1000))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["tw-1"] and len(world.sim.orders) == 1

    def test_a_truncated_answer_to_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="GET", match="/openPositions"))
        assert a.snapshot().cash is not None

    def test_a_dropped_connection_on_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop_before", method="GET", match="/summary", times=2))
        assert a.snapshot().cash is not None

    def test_a_slow_read_that_exceeds_the_timeout_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.timeout = 0.3
        a.rest.timeout = 0.3
        world.server.inject(Fault("delay", method="GET", match="/summary", seconds=0.6))
        assert a.snapshot().cash is not None


# --------------------------------------------------------------------------------------------- #
# partial executions across a restart                                                           #
# --------------------------------------------------------------------------------------------- #
class TestRestart:
    def test_no_double_count_of_a_partial_fill_after_a_restart(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        oid = world.order("tw-1")["id"]
        world.sim.fill(oid, 400, 1.0899)
        first = kinds(messages(a), Execution)
        assert [e.quantity for e in first] == [400.0]
        b = world.adapter(since=a.since)                         # the process dies; a new one starts
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["tw-1"]
        synced = {e.exec_id: e.quantity for e in snap.executions}
        assert {e.exec_id for e in first} <= set(synced), "the restart names the same execution differently"
        world.sim.fill(oid, 600, 1.09)
        later = kinds(messages(b), Execution)
        assert [e.quantity for e in later] == [600.0], "the first four hundred were counted again"
        assert sum(e.quantity for e in snap.executions) + sum(e.quantity for e in later) == 1000.0
        assert b.snapshot().open_orders == ()

    def test_a_restart_with_the_state_file_lost_still_knows_its_own_orders(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("twa-2026-12-18-1", 1000))
        messages(a)
        pathlib.Path(world.state).unlink()
        b = world.adapter()
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["twa-2026-12-18-1"]

    def test_a_fill_that_happened_while_down_is_in_the_resync(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        world.sim.fill(world.order("tw-1")["id"], 1000, 1.09)    # the process is not running
        b = world.adapter()
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [e.quantity for e in snap.executions] == [1000.0] and snap.open_orders == ()
        assert kinds(messages(b), Execution) == [], "the fill the resync gave is not reported a second time"

    def test_the_state_file_holds_no_secret(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        assert os.path.exists(world.state)
        text = pathlib.Path(world.state).read_text(encoding="utf-8")
        assert TOKEN not in text and ACCOUNT not in text and json.loads(text)["client"]


# --------------------------------------------------------------------------------------------- #
# credentials, 401/403, double lock, secrets                                                    #
# --------------------------------------------------------------------------------------------- #
class TestCredentialsAndLocks:
    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_credentials_stop_the_session_at_once(self, world, status):
        world.sim.auth_status = status
        a = world.adapter()
        with pytest.raises(RestError) as err:
            a.connect()
        assert err.value.status == status
        assert len(world.server.requests()) == 1, "a refused token is not retried"
        assert TOKEN not in str(err.value) and ACCOUNT not in str(err.value)
        assert not a.is_connected()

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refusal_in_the_middle_of_a_session_is_not_hammered(self, world, status):
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        messages(a)
        world.sim.auth_status = status
        n = len(world.server.requests())
        for _ in range(6):
            a.drain()
        assert len(world.server.requests()) - n <= 3, "the adapter keeps polling with a refused token"
        notes = [m for m in a.drain() if isinstance(m, (Notice, Connection))]
        assert all(TOKEN not in x.message and ACCOUNT not in x.message for x in notes)
        assert not a.is_connected()

    def test_wrong_token_is_an_error_naming_no_secret(self, world):
        a = world.adapter(token="another-invented-token")
        with pytest.raises(RestError) as err:
            a.connect()
        assert "another-invented-token" not in str(err.value) and TOKEN not in str(err.value)

    def test_production_needs_live_and_the_environment(self, world):
        env = {"TRADEWIND_OANDA_LIVE": "1"}
        for live, environ in ((False, {}), (True, {}), (False, env), (True, {"TRADEWIND_OANDA_LIVE": "0"}),
                              (True, {"TRADEWIND_OANDA_LIVE": ""}), (True, {"TRADEWIND_OANDA_LIVE": "true"})):
            a = world.adapter(base_url=LIVE_URL, live=live, environ=environ)
            with pytest.raises(AdapterError):
                a.connect()
        assert world.server.requests() == [], "a refused production URL sent something"
        a = world.adapter(base_url=LIVE_URL, live=True, environ=env)        # armed: the sim stands in for production
        a.connect()
        assert a.armed and a.mode == "LIVE" and world.server.requests()

    def test_unknown_url_is_refused_without_a_request(self, world):
        a = world.adapter(base_url="https://example.invalid")
        with pytest.raises(AdapterError):
            a.connect()
        assert world.server.requests() == []

    def test_no_secret_anywhere(self, world, caplog):
        caplog.set_level(logging.DEBUG)
        a = world.adapter()
        a.connect()
        a.place(req("tw-1", 1000))
        world.server.inject(Fault("status", match="/v3/", status=403, body=json.dumps(
            {"errorMessage": f"forbidden for {TOKEN} / {ACCOUNT}"})))
        world.server.inject(Fault("status", match="/v3/", status=500, body=f"boom {TOKEN} {ACCOUNT}", times=4))
        world.server.inject(Fault("status", match="/v3/", status=400, body=json.dumps({"errorMessage": f"{TOKEN}:{ACCOUNT}"})))
        seen = [repr(a), str(a), repr(a.rest), repr(a.rest.auth.secrets)]
        for i in range(4):
            a.place(req(f"tw-{i + 2}", 1))
            seen += [repr(m) for m in messages(a)]
        try:
            a.snapshot(full_sync=True)
        except Exception as exc:  # noqa: BLE001
            seen.append(str(exc))
        seen.append(caplog.text)
        seen.append(pathlib.Path(world.state).read_text(encoding="utf-8"))
        joined = "\n".join(seen)
        assert TOKEN not in joined
        assert ACCOUNT not in joined.replace(f"/v3/accounts/{ACCOUNT}", "")        # the path of a request is not a secret to the wire
        assert all(TOKEN not in (r["path"] + json.dumps(r["query"]) + r["body"].decode()) for r in world.server.log)
