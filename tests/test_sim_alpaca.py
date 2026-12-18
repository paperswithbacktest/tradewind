"""The Alpaca adapter against a simulated Alpaca Trading API (``sim_alpaca.py``, from the public
OpenAPI file and pages) over a real HTTP stack: urllib, ``http.client``, a socket on 127.0.0.1.
No key (invented strings only), no account, no broker.

What is checked: the order state machine (accepted, partly filled, filled, cancelled, rejected),
the retries (a 429 waited out by its ``Retry-After``, a 5xx on a read retried with the backoff, an
order never sent twice), the idempotence of ``client_order_id`` after a lost answer and after a
time-out, the executions counted once across a restart, the stop on a 403, the double lock of
production, and that no secret reaches a repr, a log, an error, a message or the state file.
Every request and answer is also validated against the specification (``spec_contract``).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib

import pytest
from sim_alpaca import AlpacaSim
from spec_contract import SpecChecker, load_spec
from spec_sim import Fault, SimServer, allow_loopback

from tradewind.live.adapter import AdapterError
from tradewind.live.alpaca import LIVE_URL, PAPER_URL, AlpacaAdapter, make_client
from tradewind.live.messages import Ack, Canceled, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet

SPEC = load_spec("alpaca-trading-api.json")
KEY = "PKINVENTEDKEY0000000000"
SECRET = "invented-secret-0123456789abcdef-not-real"


class World:
    """A sim, its server, and an adapter (or several: a restart) pointed at it."""

    def __init__(self, tmp_path, *, timeout=5.0, strict=True):
        checker = SpecChecker(SPEC, element_schemas={"/v2/account/activities/FILL": "TradingActivities"})
        self.sim = AlpacaSim(KEY, SECRET, checker=checker)
        self.server = SimServer(self.sim)
        self.slept: list[float] = []
        self.timeout = timeout
        self.state = str(tmp_path / "alpaca-state.json")
        self.strict = strict
        self.adapters: list[AlpacaAdapter] = []

    def adapter(self, *, base_url=PAPER_URL, live=False, environ=None, secret=SECRET, **kw) -> AlpacaAdapter:
        rest = make_client(SecretSet(key=KEY, secret=secret), base_url=base_url, transport=self.server.transport(),
                           sleep=self.slept.append, timeout=self.timeout)
        a = AlpacaAdapter(rest, live=live, environ={} if environ is None else environ, state_path=self.state,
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
    assert not w.sim.violations, "\n".join(w.sim.violations)       # the specification said no to something


def messages(adapter, rounds=2):
    out: list = []
    for _ in range(rounds):
        out.extend(adapter.drain())
    return out


def kinds(items, cls):
    return [m for m in items if isinstance(m, cls)]


def req(client_id="c-1", qty=10.0, **kw) -> OrderRequest:
    return OrderRequest(client_id, kw.pop("symbol", "AAPL"), float(qty), **kw)


# --------------------------------------------------------------------------------------------- #
# the state machine                                                                             #
# --------------------------------------------------------------------------------------------- #
class TestStateMachine:
    def test_accepted_partly_filled_filled(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=150.25, tif="GTC"))
        assert [x.client_id for x in kinds(messages(a), Ack)] == ["c-1"]
        o = world.order("c-1")
        assert o["type"] == "limit" and o["limit_price"] == "150.25" and o["time_in_force"] == "gtc"
        world.sim.fill(o["id"], 4, 150.0)
        execs = kinds(messages(a), Execution)
        assert [(e.quantity, e.price) for e in execs] == [(4.0, 150.0)]
        world.sim.fill(o["id"], 6, 150.1)
        execs = kinds(messages(a), Execution)
        assert [(e.quantity, e.price) for e in execs] == [(6.0, 150.1)]
        assert messages(a) == [], "nothing more to say once the order is filled"
        snap = a.snapshot()
        assert {s: q for s, q, _ in snap.positions} == {"AAPL": 10.0} and snap.open_orders == ()

    def test_sell_is_signed(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", -3))
        messages(a)
        world.sim.fill(world.order("c-1")["id"], 3, 99.5)
        (e,) = kinds(messages(a), Execution)
        assert e.quantity == -3.0

    def test_cancel_then_canceled(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        messages(a)
        a.cancel("c-1")
        assert world.order("c-1")["status"] == "canceled"
        assert [c.client_id for c in kinds(messages(a), Canceled)] == ["c-1"]

    def test_cancel_after_the_fill_is_quiet_and_the_fill_wins(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10))
        messages(a)
        world.sim.fill(world.order("c-1")["id"], 10, 100.0)         # filled before the cancel arrives
        a.cancel("c-1")                                              # the sim answers 422: not cancelable
        out = messages(a)
        assert not kinds(out, Canceled) and len(kinds(out, Execution)) == 1
        assert not [n for n in kinds(out, Notice) if "cancel" in n.message]

    def test_partial_fill_then_cancel_keeps_the_partial(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        messages(a)
        world.sim.fill(world.order("c-1")["id"], 3, 10.0)
        a.cancel("c-1")
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [3.0]
        assert [c.client_id for c in kinds(out, Canceled)] == ["c-1"]

    def test_expired_is_a_cancellation_flagged_expired(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0))
        messages(a)
        world.sim.expire(world.order("c-1")["id"])
        (c,) = kinds(messages(a), Canceled)
        assert c.expired

    @pytest.mark.parametrize("fields", [
        {},                                                                            # market, day
        {"order_type": "LMT", "limit_price": 101.5},
        {"order_type": "STP", "stop_price": 95.0},
        {"order_type": "STP LMT", "stop_price": 95.0, "limit_price": 94.5},
        {"order_type": "LMT", "limit_price": 101.5, "tif": "GTC"},
        {"qty": 1.5},                                                                     # fractional, day
        {"qty": 1.5, "order_type": "LMT", "limit_price": 101.5},                                # fractional limit
        {"order_type": "MOC"},
        {"tif": "OPG"},
        {"qty": 0.25, "symbol": "BTC/USD", "tif": "GTC"},
        {"qty": 0.00005, "symbol": "BTC/USD", "tif": "GTC"},                                    # a small crypto quantity
        {"qty": 0.25, "symbol": "BTC/USD", "tif": "GTC", "order_type": "LMT", "limit_price": 61000.5},
    ])
    def test_every_order_shape_is_taken_by_the_server(self, world, fields):
        a = world.adapter()
        a.connect()
        qty = fields.pop("qty", 10.0)
        a.place(req("c-1", qty, **fields))
        out = messages(a)
        assert kinds(out, Ack) and not kinds(out, Rejected), [m for m in out if isinstance(m, Rejected)]

    def test_a_price_off_the_tick_is_rounded_not_refused(self, world):
        """Alpaca rejects a sub-penny limit/stop price ('Orders at Alpaca', sub-penny increments)."""
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=150.30015, tif="GTC"))
        a.place(req("c-2", 10, order_type="STP", stop_price=0.123456, tif="GTC"))
        a.place(req("c-3", -10, order_type="LMT", limit_price=150.30015, tif="GTC"))
        out = messages(a)
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        assert world.order("c-1")["limit_price"] == "150.3" and world.order("c-2")["stop_price"] == "0.1235"
        assert world.order("c-3")["limit_price"] == "150.31"       # a sell limit goes up, a buy limit down

    def test_a_server_refusal_is_a_rejected_message(self, world):
        a = world.adapter()
        a.connect()
        world.sim.cash = 10.0                                     # no buying power
        a.place(req("c-1", 1000))
        (r,) = kinds(messages(a), Rejected)
        assert "insufficient buying power" in r.reason and not world.sim.orders


# --------------------------------------------------------------------------------------------- #
# retries, time-outs, idempotence                                                               #
# --------------------------------------------------------------------------------------------- #
class TestRetriesAndIdempotence:
    def test_429_is_waited_out_by_retry_after_and_the_order_is_sent_once(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/v2/orders", status=429, body='{"message":"too many requests"}',
                                  headers={"Retry-After": "7"}))
        a.place(req("c-1", 10))
        assert kinds(messages(a), Ack) and 7.0 in world.slept
        assert len(world.sim.orders) == 1

    def test_5xx_on_a_read_is_retried_with_the_backoff(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="GET", match="/v2/positions", status=503, times=2))
        snap = a.snapshot()
        assert snap.cash is not None
        assert world.slept[-2:] == [1.0, 3.0]

    def test_5xx_on_an_order_that_the_server_did_not_take_is_never_blindly_resent(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/v2/orders", status=502, body="bad gateway"))
        a.place(req("c-1", 10))
        out = messages(a)
        assert len(world.server.requests("POST", "/v2/orders")) == 1
        (r,) = kinds(out, Rejected)
        assert "UNCONFIRMED" in r.reason and not world.sim.orders

    def test_a_lost_answer_does_not_duplicate_the_order(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop", method="POST", match="/v2/orders"))        # taken, then the line is cut
        a.place(req("c-1", 10))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["c-1"] and not kinds(out, Rejected)
        assert len(world.sim.orders) == 1
        assert len(world.server.requests("POST", "/v2/orders")) == 1
        assert world.server.requests("GET", "/v2/orders")

    def test_a_timeout_then_a_new_send_does_not_duplicate(self, world):
        w = world
        w.timeout = 0.3
        a = w.adapter()
        a.connect()
        w.server.inject(Fault("delay", method="POST", match="/v2/orders", seconds=0.8))   # taken late, the client gives up
        a.place(req("c-1", 10))
        out = messages(a)
        import time
        time.sleep(0.9)                                          # the server finishes the order after the client left
        assert len(w.sim.orders) == 1
        # the engine (or the user) sends the same order again: the same client id
        a2 = w.adapter()
        a2.connect()
        a2.place(req("c-1", 10))
        out2 = messages(a2)
        assert len(w.sim.orders) == 1, "a second order exists"
        assert not kinds(out2, Rejected), "the order is held at the broker: it is not a rejection"
        assert kinds(out2, Ack) or kinds(out, Ack)

    def test_a_replayed_send_of_a_held_order_is_adopted_not_rejected(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        messages(a)
        b = world.adapter()                                      # a restart that sends the same client id again
        b.connect()
        b.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        out = messages(b)
        assert len(world.sim.orders) == 1
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]
        world.sim.fill(world.order("c-1")["id"], 10, 10.0)
        assert [e.quantity for e in kinds(messages(b), Execution)] == [10.0]

    def test_the_same_client_id_for_another_order_is_refused_not_adopted(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        messages(a)
        b = world.adapter()
        b.connect()
        b.place(req("c-1", -7, order_type="LMT", limit_price=10.0, tif="GTC"))     # same id, another order
        out = messages(b)
        assert kinds(out, Rejected) and len(world.sim.orders) == 1

    def test_a_truncated_answer_to_an_order_is_found_again(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="POST", match="/v2/orders"))
        a.place(req("c-1", 10))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["c-1"] and len(world.sim.orders) == 1

    def test_a_truncated_answer_to_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="GET", match="/v2/positions"))
        assert a.snapshot().cash is not None

    def test_a_dropped_connection_on_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop_before", method="GET", match="/v2/account", times=2))
        assert a.snapshot().cash is not None


# --------------------------------------------------------------------------------------------- #
# partial executions across a restart                                                           #
# --------------------------------------------------------------------------------------------- #
class TestRestart:
    def test_no_double_count_of_a_partial_fill_after_a_restart(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=150.0, tif="GTC"))
        messages(a)
        oid = world.order("c-1")["id"]
        world.sim.fill(oid, 4, 149.9)
        first = kinds(messages(a), Execution)
        assert [e.quantity for e in first] == [4.0]
        # the process dies; a new one starts from the state file and the engine's journal
        b = world.adapter(since=a.since)
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["c-1"] and snap.open_orders[0].filled == 4.0
        synced = {e.exec_id: e.quantity for e in snap.executions}
        assert {e.exec_id for e in first} <= set(synced), "the restart names the same execution differently"
        world.sim.fill(oid, 6, 150.0)
        later = kinds(messages(b), Execution)
        assert [e.quantity for e in later] == [6.0], "the first four were counted again"
        total = sum(e.quantity for e in snap.executions) + sum(e.quantity for e in later)
        assert total == 10.0
        assert b.snapshot().open_orders == ()

    def test_the_state_file_holds_no_secret(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10))
        assert os.path.exists(world.state)
        text = pathlib.Path(world.state).read_text(encoding="utf-8")
        assert KEY not in text and SECRET not in text and json.loads(text)["client"]


# --------------------------------------------------------------------------------------------- #
# credentials, 403, double lock, secrets                                                        #
# --------------------------------------------------------------------------------------------- #
class TestCredentialsAndLocks:
    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_credentials_stop_the_session_at_once(self, world, status):
        world.sim.auth_status = status
        a = world.adapter()
        with pytest.raises(RestError) as err:
            a.connect()
        assert err.value.status == status
        assert len(world.server.requests()) == 1, "a refused key is not retried"
        assert KEY not in str(err.value) and SECRET not in str(err.value)
        assert not a.is_connected()

    def test_a_403_in_the_middle_of_a_session_is_not_hammered(self, world):
        """The key is revoked while orders work: one notice, not a request at every poll."""
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=10.0, tif="GTC"))
        messages(a)
        world.sim.auth_status = 403
        n = len(world.server.requests())
        for _ in range(6):
            a.drain()
        assert len(world.server.requests()) - n <= 3, "the adapter keeps polling with a refused key"
        notes = [m for m in a.drain() if isinstance(m, Notice)]
        assert all(KEY not in x.message and SECRET not in x.message for x in notes)

    def test_wrong_secret_is_an_error_naming_no_secret(self, world):
        a = world.adapter(secret="another-invented-secret")
        with pytest.raises(RestError) as err:
            a.connect()
        assert "another-invented-secret" not in str(err.value) and SECRET not in str(err.value)

    def test_production_needs_live_and_the_environment(self, world):
        env = {"TRADEWIND_ALPACA_LIVE": "1"}
        for live, environ in ((False, {}), (True, {}), (False, env), (True, {"TRADEWIND_ALPACA_LIVE": "0"})):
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
        a.place(req("c-1", 10))
        world.server.inject(Fault("status", match="/v2/", status=403, body=json.dumps(
            {"code": 40310000, "message": f"forbidden for {KEY} / {SECRET}"})))
        world.server.inject(Fault("status", match="/v2/", status=500, body=f"boom {SECRET} {KEY}", times=4))
        world.server.inject(Fault("status", match="/v2/", status=422, body=json.dumps({"message": f"{KEY}:{SECRET}"})))
        seen = [repr(a), str(a), repr(a.rest), repr(a.rest.auth.secrets)]
        for _ in range(4):
            a.place(req(f"c-{_ + 2}", 1))
            seen += [repr(m) for m in messages(a)]
        try:
            a.snapshot(full_sync=True)
        except Exception as exc:  # noqa: BLE001
            seen.append(str(exc))
        seen.append(caplog.text)
        seen.append(pathlib.Path(world.state).read_text(encoding="utf-8"))
        joined = "\n".join(seen)
        assert KEY not in joined and SECRET not in joined
        # and what the client sent: the key is in the headers of the wire and nowhere else
        assert all(KEY not in (r["path"] + json.dumps(r["query"]) + r["body"].decode()) for r in world.server.log)
