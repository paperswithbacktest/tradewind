"""The contract every broker adapter must pass (docs/brokers.md, "Contract tests").

A new adapter writes one *harness*: an in-memory venue that answers the broker's REST shapes
from hand-written fixtures, and a thin class around it. Then one subclass is enough::

    class TestMyBrokerContract(BrokerContract):
        @pytest.fixture
        def factory(self):
            return MyBrokerHarness            # called as factory(live=..., environ=..., limits=...)

and every test below runs against the new adapter, **without the network** (``urlopen`` is
replaced by a function that fails) and without a key.

The harness (``Harness`` below) is the only thing an adapter's author writes; it must give:

* ``adapter``: the ``BrokerAdapter`` under test, on the harness's fake transport, polling at
  every ``drain`` (``poll_every=0``);
* ``secrets``: the strings that must appear nowhere (key, secret, tokens);
* ``real_hosts``: substrings of the broker's production URLs;
* ``requests``: ``[(method, url)]`` of every request the adapter sent;
* ``request(client_id, quantity, **fields) -> OrderRequest`` a request the venue accepts;
* ``fill(client_id, fraction, price)``, ``cancel_at_venue(client_id)``,
  ``reject_next(text)``, ``break_network_on_next_order(still_accepted)``,
  ``throttle_next_read(retry_after)``, ``orders_sent()``;
* ``production(live, environ)``: an adapter pointed at the production URL (fake transport).
"""

from __future__ import annotations

import logging
import pickle
import urllib.request

import pytest

from tradewind.live import BrokerAdapter, RiskLimits, rest
from tradewind.live.adapter import AdapterError
from tradewind.live.messages import (
    AccountSnapshot,
    Ack,
    Canceled,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
    decode,
    encode,
)


def drain_all(adapter, rounds: int = 3) -> list:
    out: list = []
    for _ in range(rounds):
        out.extend(adapter.drain())
    return out


def of_type(messages, cls):
    return [m for m in messages if isinstance(m, cls)]


class BrokerContract:
    """Subclass and provide the ``factory`` fixture; every ``test_*`` below then runs."""

    @pytest.fixture
    def factory(self):                                   # pragma: no cover - overridden
        raise NotImplementedError

    @pytest.fixture(autouse=True)
    def no_network(self, monkeypatch):
        def refuse(*a, **k):
            raise AssertionError("a contract test reached the network")

        monkeypatch.setattr(urllib.request, "urlopen", refuse)
        monkeypatch.setattr(rest._OPENER, "open", refuse)                    # the transport's own opener

    @pytest.fixture
    def h(self, factory):
        harness = factory()
        harness.adapter.connect()
        return harness

    # -- identity and honesty --------------------------------------------------------------
    def test_is_a_broker_adapter(self, h):
        assert isinstance(h.adapter, BrokerAdapter)

    def test_says_it_is_experimental(self, h):
        assert h.adapter.status == "experimental"
        notes = [m.message for m in of_type(h.adapter.drain(), Notice)]
        assert any("not validated against the real broker" in n for n in notes), notes

    # -- paper by default ------------------------------------------------------------------
    def test_default_mode_never_touches_production(self, h):
        h.adapter.place(h.request("c-1", 1))
        drain_all(h.adapter)
        h.adapter.snapshot(full_sync=True)
        assert not h.adapter.armed and h.adapter.mode == "paper"
        assert h.requests, "nothing was sent"
        for _method, url in h.requests:
            assert not any(host in url for host in h.real_hosts), url

    def test_live_flag_alone_stays_paper(self, factory):
        harness = factory(live=True, environ={})
        harness.adapter.connect()
        assert not harness.adapter.armed
        assert any("paper mode" in m.message for m in of_type(harness.adapter.drain(), Notice))

    def test_environment_alone_stays_paper(self, factory):
        env = {factory().adapter.guard.env_name: "1"}
        harness = factory(live=False, environ=env)
        harness.adapter.connect()
        assert not harness.adapter.armed

    def test_production_endpoint_needs_both_keys(self, factory):
        env_name = factory().adapter.guard.env_name
        for live, env in ((False, {}), (True, {}), (False, {env_name: "1"}), (True, {env_name: "0"})):
            adapter = factory().production(live, env)
            with pytest.raises(AdapterError):
                adapter.connect()
        adapter = factory().production(True, {env_name: "1"})
        adapter.connect()
        assert adapter.armed and adapter.mode == "LIVE"

    # -- connection and account ------------------------------------------------------------
    def test_snapshot_shape(self, h):
        snap = h.adapter.snapshot(full_sync=True)
        assert isinstance(snap, AccountSnapshot)
        assert snap.cash is not None and snap.net_liquidation is not None
        assert snap.currency and snap.full_sync
        for sym, qty, avg in snap.positions:
            assert isinstance(sym, str) and isinstance(qty, float) and isinstance(avg, float)

    def test_not_connected_reports_nothing(self, factory):
        adapter = factory().adapter
        assert not adapter.is_connected()
        snap = adapter.snapshot()
        assert snap.cash is None
        adapter.place(OrderRequest("c-x", "AAPL", 1))
        rej = of_type(adapter.drain(), Rejected)
        assert rej and "not connected" in rej[0].reason

    def test_disconnect(self, h):
        h.adapter.disconnect()
        assert not h.adapter.is_connected()

    # -- orders ----------------------------------------------------------------------------
    def test_order_is_acknowledged_with_a_broker_id(self, h):
        h.adapter.place(h.request("c-1", 10))
        acks = of_type(drain_all(h.adapter), Ack)
        assert [a.client_id for a in acks] == ["c-1"] and acks[0].broker_id

    def test_client_id_reaches_the_broker(self, h):
        h.adapter.place(h.request("c-1", 10))
        assert any("c-1" in s for s in h.orders_sent())

    def test_fill_becomes_one_signed_execution(self, h):
        h.adapter.place(h.request("c-1", -10))
        drain_all(h.adapter)
        h.fill("c-1", 1.0, 101.5)
        execs = of_type(h.adapter.drain(), Execution)
        assert len(execs) == 1
        e = execs[0]
        assert e.client_id == "c-1" and e.quantity == -10 and e.price == pytest.approx(101.5)
        assert e.exec_id
        assert of_type(drain_all(h.adapter), Execution) == [], "an execution is reported once"

    def test_partial_then_full_fill(self, h):
        h.adapter.place(h.request("c-1", 10))
        drain_all(h.adapter)
        h.fill("c-1", 0.4, 100.0)
        first = of_type(h.adapter.drain(), Execution)
        h.fill("c-1", 1.0, 101.0)
        second = of_type(h.adapter.drain(), Execution)
        assert [e.quantity for e in first] == [4.0] and [e.quantity for e in second] == [6.0]
        assert len({e.exec_id for e in first + second}) == 2

    def test_cancel(self, h):
        h.adapter.place(h.request("c-1", 10))
        drain_all(h.adapter)
        h.adapter.cancel("c-1")
        h.cancel_at_venue("c-1")
        out = of_type(drain_all(h.adapter), Canceled)
        assert [c.client_id for c in out] == ["c-1"]

    def test_cancel_of_an_unknown_order_is_quiet(self, h):
        h.adapter.cancel("never-sent")
        assert of_type(h.adapter.drain(), Rejected) == []

    def test_business_refusal_is_a_rejected_message_not_an_exception(self, h):
        h.reject_next("refused for the test")
        h.adapter.place(h.request("c-1", 10))
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and rej[0].client_id == "c-1" and rej[0].reason

    def test_unsupported_order_type_sends_nothing(self, h):
        before = h.orders_sent()
        h.adapter.place(OrderRequest("c-1", h.request("c-1", 1).symbol, 1, order_type="NO SUCH TYPE"))
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and h.orders_sent() == before

    def test_risk_limits_refuse_before_sending(self, factory):
        harness = factory(limits=RiskLimits(max_order_quantity=5))
        harness.adapter.connect()
        harness.adapter.place(harness.request("c-1", 10))
        rej = of_type(drain_all(harness.adapter), Rejected)
        assert len(rej) == 1 and "max_order_quantity" in rej[0].reason
        assert harness.orders_sent() == []

    def test_a_refusal_is_reported_once(self, h):
        h.reject_next("once")
        h.adapter.place(h.request("c-1", 10))
        drain_all(h.adapter)
        assert of_type(drain_all(h.adapter), Rejected) == []

    # -- ambiguity: an order is never sent twice -------------------------------------------
    def test_a_network_failure_on_an_order_is_not_retried(self, h):
        h.break_network_on_next_order(still_accepted=False)
        h.adapter.place(h.request("c-1", 10))
        out = drain_all(h.adapter)
        assert len(h.orders_sent()) == 1, "the order was sent again"
        assert of_type(out, Rejected), "the order is neither acknowledged nor refused"

    def test_a_lost_answer_is_found_again_not_resent(self, h):
        h.break_network_on_next_order(still_accepted=True)
        h.adapter.place(h.request("c-1", 10))
        out = drain_all(h.adapter)
        assert len(h.orders_sent()) == 1
        assert [a.client_id for a in of_type(out, Ack)] == ["c-1"]

    def test_throttled_read_is_waited_out(self, h):
        h.throttle_next_read(retry_after=2)
        snap = h.adapter.snapshot()
        assert snap.cash is not None
        assert h.slept and h.slept[0] == pytest.approx(2.0)

    # -- messages and journal --------------------------------------------------------------
    def test_messages_round_trip_through_the_journal(self, h):
        h.adapter.place(h.request("c-1", 10))
        h.fill("c-1", 1.0, 100.0)
        for m in drain_all(h.adapter) + [h.adapter.snapshot(full_sync=True)]:
            assert decode(encode(m)) == m

    # -- secrets ---------------------------------------------------------------------------
    def test_secrets_appear_nowhere(self, h, caplog):
        caplog.set_level(logging.DEBUG)
        h.reject_next("a refusal")
        h.adapter.place(h.request("c-1", 10))
        h.adapter.place(h.request("c-2", 10))
        h.adapter.snapshot(full_sync=True)
        h.make_failures_echo_secrets()
        h.adapter.snapshot()
        h.adapter.place(h.request("c-3", 10))
        texts = [repr(h.adapter), str(h.adapter), caplog.text]
        texts += [repr(m) for m in drain_all(h.adapter)]
        texts += [repr(m) for m in h.adapter.drain()]
        for text in texts:
            for secret in h.secrets:
                assert secret not in text

    def test_secrets_are_not_serialisable(self, h):
        with pytest.raises(TypeError):
            pickle.dumps(h.adapter.rest.auth.secrets)
