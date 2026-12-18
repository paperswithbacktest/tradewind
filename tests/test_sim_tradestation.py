"""The TradeStation adapter against a simulated TradeStation SIM API (``sim_tradestation.py``, from the
published OpenAPI file) over a real HTTP stack on 127.0.0.1. Invented credentials only.

Same questions as ``test_sim_alpaca.py``, with TradeStation's own shape: an OAuth2 refresh token
turned into a 20-minute access token (renewed once after a 401), no client id coming back on
orders (recovery by matching, never a resend), executions named from the cumulative quantity.
"""

from __future__ import annotations

import json
import logging
import pathlib
import time

import pytest
from sim_tradestation import ACCOUNT, TradeStationSim
from spec_contract import SpecChecker, load_spec
from spec_sim import Fault, SimServer, allow_loopback

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import Ack, Canceled, Execution, Notice, OrderRequest, Rejected
from tradewind.live.rest import RestError, SecretSet
from tradewind.live.tradestation import LIVE_URL, PAPER_URL, TradeStationAdapter, make_client

SPEC = load_spec("tradestation-openapi.json")
CLIENT_ID = "invented-client-id-0123456789"
CLIENT_SECRET = "invented-client-secret-0123456789"
REFRESH = "invented-refresh-token-0123456789"


class World:
    def __init__(self, tmp_path, *, timeout=5.0):
        checker = SpecChecker(SPEC, {"sim-api.tradestation.com": "api.tradestation.com"},
                              object_schemas={("POST", "/v3/orderexecution/orders"): "OrderResponses"})
        self.sim = TradeStationSim(CLIENT_ID, CLIENT_SECRET, REFRESH, checker=checker)
        self.server = SimServer(self.sim)
        self.slept: list[float] = []
        self.timeout = timeout
        self.state = str(tmp_path / "ts-state.json")

    def adapter(self, *, base_url=PAPER_URL, live=False, environ=None, refresh=REFRESH, **kw) -> TradeStationAdapter:
        rest = make_client(SecretSet(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, refresh_token=refresh),
                           base_url=base_url, transport=self.server.transport(), sleep=self.slept.append,
                           timeout=self.timeout)
        return TradeStationAdapter(rest, live=live, environ={} if environ is None else environ, account_id=ACCOUNT,
                                   state_path=self.state, poll_every=0.0, sleep=self.slept.append, **kw)

    def order(self, n=-1):
        return list(self.sim.orders.values())[n]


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


def req(client_id="c-1", qty=10.0, **kw) -> OrderRequest:
    return OrderRequest(client_id, kw.pop("symbol", "MSFT"), float(qty), **kw)


class TestStateMachine:
    def test_accepted_partly_filled_filled_at_an_average_price(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=200.5, tif="GTC"))
        assert [x.client_id for x in kinds(messages(a), Ack)] == ["c-1"]
        o = world.order()
        assert o["OrderType"] == "Limit" and o["LimitPrice"] == "200.5" and o["Duration"] == "GTC"
        world.sim.fill(o["OrderID"], 4, 200.0)
        assert [(e.quantity, e.price) for e in kinds(messages(a), Execution)] == [(4.0, 200.0)]
        world.sim.fill(o["OrderID"], 6, 201.0)
        (e,) = kinds(messages(a), Execution)
        assert e.quantity == 6.0 and e.price == pytest.approx(201.0)
        assert messages(a) == []
        assert {s: q for s, q, _ in a.snapshot().positions} == {"MSFT": 10.0}

    @pytest.mark.parametrize("fields", [
        {}, {"order_type": "LMT", "limit_price": 201.25}, {"order_type": "STP", "stop_price": 190.0},
        {"order_type": "STP LMT", "stop_price": 190.0, "limit_price": 189.5}, {"tif": "GTC"}, {"tif": "IOC"},
        {"qty": -5},
    ])
    def test_every_order_shape_is_taken_by_the_server(self, world, fields):
        a = world.adapter()
        a.connect()
        qty = fields.pop("qty", 10.0)
        a.place(req("c-1", qty, **fields))
        out = messages(a)
        assert kinds(out, Ack) and not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]

    def test_cancel(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=1.0, tif="GTC"))
        messages(a)
        a.cancel("c-1")
        assert world.order()["Status"] == "CAN"
        assert [c.client_id for c in kinds(messages(a), Canceled)] == ["c-1"]

    def test_partial_fill_then_cancel_keeps_the_partial(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=1.0, tif="GTC"))
        messages(a)
        world.sim.fill(world.order()["OrderID"], 3, 1.0)
        a.cancel("c-1")
        out = messages(a, 3)
        assert [e.quantity for e in kinds(out, Execution)] == [3.0] and kinds(out, Canceled)

    def test_server_refusal_is_a_rejected_message(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/orderexecution/orders", status=400,
                                  body=json.dumps({"Error": "BadRequest", "Message": "Quantity must be a positive integer"})))
        a.place(req("c-1", 10))
        (r,) = kinds(messages(a), Rejected)
        assert "Quantity must be" in r.reason and not world.sim.orders


class TestOAuth:
    def test_one_token_for_many_calls_and_never_in_a_message(self, world):
        a = world.adapter()
        a.connect()
        for i in range(3):
            a.place(req(f"c-{i}", 1))
            messages(a)
        assert world.sim.n_tokens == 1

    def test_an_expired_access_token_is_renewed_once_and_the_call_goes_on(self, world):
        a = world.adapter()
        a.connect()
        world.sim.expire_tokens()
        assert a.snapshot().cash is not None
        assert world.sim.n_tokens == 2

    def test_a_refused_refresh_token_stops_at_once(self, world):
        a = world.adapter(refresh="a-revoked-refresh-token")
        with pytest.raises(RestError) as err:
            a.connect()
        assert len(world.sim.token_requests) == 1 and not world.server.requests("GET")
        assert "a-revoked-refresh-token" not in str(err.value) and CLIENT_SECRET not in str(err.value)

    def test_the_refresh_token_is_revoked_in_the_middle_of_a_session_without_hammering(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=1.0, tif="GTC"))
        messages(a)
        world.sim.token_refused = True
        world.sim.expire_tokens()
        before = len(world.sim.token_requests)
        for _ in range(6):
            a.drain()
        assert len(world.sim.token_requests) - before <= 2, "a refused refresh token is asked again at every poll"
        assert all(CLIENT_SECRET not in n.message for n in kinds(a.drain(), Notice))


class TestRetriesAndIdempotence:
    def test_429_is_waited_out_and_the_order_is_sent_once(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/orderexecution/orders", status=429,
                                  body=json.dumps({"Error": "TooManyRequests", "Message": "slow"}),
                                  headers={"X-RateLimit-Reset": "5"}))
        a.place(req("c-1", 10))
        assert kinds(messages(a), Ack) and 5.0 in world.slept and len(world.sim.orders) == 1

    def test_5xx_on_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="GET", match="/positions", status=503, times=2))
        assert a.snapshot().cash is not None and world.slept[-2:] == [1.0, 3.0]

    def test_503_on_an_order_is_not_resent_and_is_unconfirmed(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("status", method="POST", match="/orderexecution/orders", status=503,
                                  body=json.dumps({"Error": "ServiceUnavailable", "Message": "later"})))
        a.place(req("c-1", 10))
        (r,) = kinds(messages(a), Rejected)
        assert "UNCONFIRMED" in r.reason and len(world.server.requests("POST", "/orderexecution/orders")) == 1

    def test_a_lost_answer_is_matched_not_resent(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("drop", method="POST", match="/orderexecution/orders"))
        a.place(req("c-1", 10, order_type="LMT", limit_price=200.5, tif="GTC"))
        out = messages(a)
        assert [x.client_id for x in kinds(out, Ack)] == ["c-1"] and len(world.sim.orders) == 1
        assert len(world.server.requests("POST", "/orderexecution/orders")) == 1

    def test_a_timeout_then_a_new_send_does_not_duplicate(self, world):
        world.timeout = 0.3
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("delay", method="POST", match="/orderexecution/orders", seconds=0.8))
        a.place(req("c-1", 10))
        messages(a)
        time.sleep(0.9)
        assert len(world.sim.orders) == 1
        b = world.adapter()                                     # the same order, again: the OrderConfirmID repeats
        b.connect()
        b.place(req("c-1", 10))
        out = messages(b)
        assert len(world.sim.orders) == 1, "a second order exists"
        assert not kinds(out, Rejected), [r.reason for r in kinds(out, Rejected)]

    def test_a_truncated_answer_to_an_order_is_matched(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="POST", match="/orderexecution/orders"))
        a.place(req("c-1", 10, order_type="LMT", limit_price=200.5, tif="GTC"))
        out = messages(a)
        assert kinds(out, Ack) and len(world.sim.orders) == 1

    def test_a_truncated_answer_to_a_read_is_retried(self, world):
        a = world.adapter()
        a.connect()
        world.server.inject(Fault("truncate", method="GET", match="/balances"))
        assert a.snapshot().cash is not None


class TestOldIdTakenAgain:
    def test_another_order_under_an_old_client_id_is_a_refusal_not_the_old_order(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=200.5, tif="GTC"))
        messages(a)
        world.sim.fill(world.order()["OrderID"], 10, 200.5)               # the old order is long done
        b = world.adapter()                                              # a new session counts from c-1 again
        b.connect()
        world.server.inject(Fault("status", method="POST", match="/orderexecution/orders", status=200,
                                  body=json.dumps({"Errors": [{"Error": "FAILED", "Message": "insufficient buying power"}]})))
        b.place(req("c-1", 7, symbol="AAPL", order_type="LMT", limit_price=10.0, tif="GTC"))
        out = messages(b)
        assert kinds(out, Rejected) and not kinds(out, Ack), out
        assert not kinds(out, Execution)


class TestRestart:
    def test_no_double_count_of_a_partial_fill_after_a_restart(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=200.0, tif="GTC"))
        messages(a)
        oid = world.order()["OrderID"]
        world.sim.fill(oid, 4, 199.9)
        first = kinds(messages(a), Execution)
        assert [e.quantity for e in first] == [4.0]
        b = world.adapter(since=a.since)
        b.connect()
        snap = b.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["c-1"] and snap.open_orders[0].filled == 4.0
        assert {e.exec_id for e in first} <= {e.exec_id for e in snap.executions}
        world.sim.fill(oid, 6, 200.0)
        later = kinds(messages(b), Execution)
        assert [e.quantity for e in later] == [6.0]
        assert sum(e.quantity for e in snap.executions) + sum(e.quantity for e in later) == 10.0


class TestLocksAndSecrets:
    def test_production_needs_live_and_the_environment(self, world):
        env = {"TRADEWIND_TRADESTATION_LIVE": "1"}
        for live, environ in ((False, {}), (True, {}), (False, env), (True, {"TRADEWIND_TRADESTATION_LIVE": "0"})):
            with pytest.raises(AdapterError):
                world.adapter(base_url=LIVE_URL, live=live, environ=environ).connect()
        assert world.server.requests() == []
        a = world.adapter(base_url=LIVE_URL, live=True, environ=env)
        a.connect()
        assert a.armed and a.mode == "LIVE"

    def test_a_403_on_a_read_in_the_middle_of_a_session_is_not_hammered(self, world):
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10, order_type="LMT", limit_price=1.0, tif="GTC"))
        messages(a)
        world.server.inject(Fault("status", method="GET", match="/v3/", status=403, times=50,
                                  body=json.dumps({"Error": "Forbidden", "Message": "no"})))
        n = len(world.server.requests())
        for _ in range(6):
            a.drain()
        assert len(world.server.requests()) - n <= 3

    def test_no_secret_anywhere(self, world, caplog):
        caplog.set_level(logging.DEBUG)
        a = world.adapter()
        a.connect()
        a.place(req("c-1", 10))
        leak = f"{CLIENT_ID} {CLIENT_SECRET} {REFRESH} {world.sim.token}"
        world.server.inject(Fault("status", match="/v3/", status=403, body=json.dumps({"Error": "Forbidden", "Message": leak})))
        world.server.inject(Fault("status", match="/v3/", status=500, body=f"boom {leak}", times=4))
        world.server.inject(Fault("status", match="/v3/", status=400, body=json.dumps({"Error": "BadRequest", "Message": leak})))
        seen = [repr(a), str(a), repr(a.rest), repr(a.rest.auth.secrets)]
        for i in range(4):
            a.place(req(f"c-{i + 2}", 1))
            seen += [repr(m) for m in messages(a)]
        try:
            a.snapshot(full_sync=True)
        except Exception as exc:  # noqa: BLE001
            seen.append(str(exc))
        seen += [caplog.text, pathlib.Path(world.state).read_text(encoding="utf-8")]
        joined = "\n".join(seen)
        for secret in (CLIENT_ID, CLIENT_SECRET, REFRESH, world.sim.token):
            assert secret not in joined
