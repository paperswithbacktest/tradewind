"""The generic FIX adapter (tradewind.live.fix), without a network and without a counterparty.

``Acceptor`` stands where a broker's FIX gateway and your transport would: it answers Logon,
NewOrderSingle, OrderCancelRequest, TestRequest, ResendRequest and Logout with messages written by
hand from the specification pages read on 2026-12-15 (``wire`` builds them independently of the
library's encoder), keeps its own sequence numbers and the log of what it sent, and loses what
was in flight when the link drops, as a real gateway would.
"""

from __future__ import annotations

import pickle

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue
from test_fixwire import wire

from tradewind.live.adapter import AdapterError
from tradewind.live.fix import FixAdapter
from tradewind.live.fixwire import Framer, decode
from tradewind.live.messages import (
    Canceled,
    Connection,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
)
from tradewind.live.rest import client_token

PASSWORD, USERNAME = "s3cret-pw", "the-user"
CLOCK = 1_797_330_000.0


class Venue(BaseVenue):
    """The counterparty's side: what it holds and what it will do next."""

    def __init__(self, begin="FIX.4.4"):
        super().__init__()
        self.begin = begin
        self.orders: dict[str, dict] = {}
        self.seq_out = 1
        self.expected = 1
        self.lost_from = 1
        self.log: dict[int, tuple[str, list]] = {}
        self.outbox: list[bytes] = []
        self.framer = Framer()
        self.received: list = []
        self.logon_refused = False
        self.fail_to_deliver = False          # an order is processed, the link breaks before the answer
        self.exec_n = 0

    # -- building (by hand, from the pages) --------------------------------------------------
    def emit(self, msg_type, body, *, app=True, seq=None, poss=False, orig=None):
        n = self.seq_out if seq is None else seq
        head = [(35, msg_type), (49, "BRK"), (56, "TW"), (34, n)]
        if poss:
            head.append((43, "Y"))
        head.append((52, "20261215-10:20:00"))
        if orig:
            head.append((122, orig))
        if seq is None:
            self.log[n] = (msg_type, list(body) if app else None)
            self.seq_out += 1
        self.outbox.append(wire(self.begin, head + list(body)))

    def er(self, o, exec_type, status, extra=(), text=None, trans=0):
        self.exec_n += 1
        cum = o["cum"]
        body = [(37, o["oid"]), (11, o["cl"]), (17, f"E{self.exec_n}")]
        if self.begin == "FIX.4.2":
            body.append((20, trans))
        body += [(150, exec_type), (39, status), (55, o["symbol"]), (54, o["side"]), (38, f"{o['qty']:g}"),
                 (14, f"{cum:g}"), (151, f"{o['qty'] - cum:g}"), (6, f"{o['avg']:g}"),
                 (60, "20261215-10:20:01")]
        if text:
            body.append((58, text))
        self.emit("8", body + list(extra))

    # -- receiving ---------------------------------------------------------------------------
    def inbound(self, raw: bytes) -> None:
        for frame in self.framer.feed(raw):
            m = decode(frame)
            self.received.append(m)
            t = m.msg_type
            gap = m.seq > self.expected
            self.lost_from = self.expected
            self.expected = int(m.get(36)) if t == "4" else m.seq + 1
            if t == "A":
                if self.logon_refused:
                    self.emit("5", [(58, "Logon refused for the test")], app=False)
                    continue
                body = [(98, 0), (108, m.get(108))]
                if m.get(141) == "Y":
                    self.seq_out = 1
                    self.log.clear()
                    body.append((141, "Y"))
                if self.begin == "FIXT.1.1":
                    body.append((1137, 9))
                self.emit("A", body, app=False)
                self.log[self.seq_out - 1] = ("A", None)
                if gap and m.get(141) != "Y":                    # a hole before the Logon: ask for it
                    self.emit("2", [(7, self.lost_from), (16, 0)], app=False)
                    self.log[self.seq_out - 1] = ("2", None)
            elif t == "1":
                self.emit("0", [(112, m.get(112))], app=False)
                self.log[self.seq_out - 1] = ("0", None)
            elif t == "2":
                self.resend(int(m.get(7)), int(m.get(16)))
            elif t == "5":
                self.emit("5", [], app=False)
            elif t == "D":
                self.new_order(m)
            elif t == "F":
                self.cancel(m)

    def resend(self, begin, end):
        last = self.seq_out - 1
        end = last if end == 0 else min(end, last)
        run = None
        for n in range(begin, end + 1):
            kind, body = self.log.get(n, ("?", None))
            if body is None:
                run = n if run is None else run
                continue
            if run is not None:
                self.emit("4", [(123, "Y"), (36, n)], seq=run, poss=True, orig="20261215-10:20:00")
                run = None
            self.emit(kind, body, seq=n, poss=True, orig="20261215-10:20:00")
        if run is not None:
            self.emit("4", [(123, "Y"), (36, end + 1)], seq=run, poss=True, orig="20261215-10:20:00")

    def new_order(self, m):
        self.posted.append(f"{m.get(11)} {m.get(55)} {m.get(54)} {m.get(38)}")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            o = {"cl": m.get(11), "oid": "NONE", "symbol": m.get(55), "side": m.get(54), "qty": float(m.get(38)),
                 "cum": 0.0, "avg": 0.0}
            self.er(o, "8", "8", [(103, 99)], text=f"refused: {msg}")
            return
        if self._echo:
            o = {"cl": m.get(11), "oid": "NONE", "symbol": m.get(55), "side": m.get(54), "qty": float(m.get(38)),
                 "cum": 0.0, "avg": 0.0}
            self.er(o, "8", "8", text=f"bad login {PASSWORD} for {USERNAME}")
            return
        o = {"cl": m.get(11), "oid": f"OID{len(self.orders) + 1}", "symbol": m.get(55), "side": m.get(54),
             "qty": float(m.get(38)), "cum": 0.0, "avg": 0.0, "msg": m, "cancel": None}
        self.orders[m.get(11)] = o
        self.er(o, "0", "0")

    def cancel(self, m):
        o = self.orders.get(m.get(41))
        if o is None:
            self.emit("9", [(37, "NONE"), (11, m.get(11)), (41, m.get(41)), (39, 8), (434, 1), (102, 1),
                            (58, "unknown order")])
            return
        o["cancel"] = m.get(11)
        self.er({**o, "cl": m.get(11)}, "6", "6", [(41, m.get(41))])

    def fill(self, cl, fraction, price):
        o = self.orders[cl]
        total = o["qty"] * fraction
        last = total - o["cum"]
        if last <= 0:
            return
        o["avg"] = (o["avg"] * o["cum"] + price * last) / total
        o["cum"] = total
        done = total >= o["qty"]
        if self.begin == "FIX.4.2":
            et = "2" if done else "1"
            qty_tag = 32
        else:
            et = "F"
            qty_tag = 32
        self.er(o, et, "2" if done else "1", [(qty_tag, f"{last:g}"), (31, f"{price:g}")])

    def cancel_done(self, cl):
        o = self.orders[cl]
        if o["cancel"]:
            self.er({**o, "cl": o["cancel"]}, "4", "4", [(41, cl)])
        else:
            self.er(o, "4", "4")

    # -- the transport the adapter is given ----------------------------------------------------
    def transport(self, environment):
        return Wire(self, environment)


class Wire:
    def __init__(self, venue: Venue, environment: str):
        self.venue, self.environment = venue, environment
        self.connected = False
        self.opens = 0

    def open(self):
        self.connected = True
        self.opens += 1
        self.venue.framer = Framer()

    def close(self):
        if self.connected:
            self.connected = False
            self.venue.outbox.clear()                   # what was in flight is lost

    def send(self, data):
        if not self.connected:
            raise ConnectionError("closed")
        v = self.venue
        v.requests.append(("FIX", f"fix://{self.environment}/{decode(data).msg_type}"))
        order = decode(data).msg_type == "D"
        if order and v._net is False:
            m = decode(data)
            v.posted.append(f"{m.get(11)} {m.get(55)} {m.get(54)} {m.get(38)}")
            v._net = None
            self.connected = False
            raise ConnectionError("link down")
        v.inbound(data)
        if order and v._net is True:
            v._net = None
            v.outbox.clear()
            self.connected = False
            raise ConnectionError("link down after the order was taken")

    def receive(self, timeout):
        if not self.connected:
            raise ConnectionError("closed")
        out, self.venue.outbox = b"".join(self.venue.outbox), []
        return out


class FixHarness(BaseHarness):
    secrets = (PASSWORD, USERNAME)
    real_hosts = ("fix://live",)
    paper_url, live_url, host = "paper", "live", "fix://"
    symbol = "AAPL"
    begin = "FIX.4.4"

    def make_venue(self):
        return Venue(self.begin)

    def make_adapter(self, base_url):
        env = dict(self.environ)
        if self.begin != "FIX.4.2":
            env.update(FIX_PASSWORD=PASSWORD, FIX_USERNAME=USERNAME)
        self.wire = self.venue.transport(base_url)
        return FixAdapter(self.wire, begin_string=self.begin, sender="TW", target="BRK", live=self.live,
                          limits=self.limits, environ=env, sleep=self.slept.append,
                          clock_ns=lambda: int(CLOCK * 1e9),
                          account=lambda: (10_000.0, 12_000.0, [("AAPL", 3.0, 100.0)]), **self.kw)

    def orders_sent(self):
        names = {client_token(c, "tw", 20): c for c in ("c-1", "c-2", "c-3")}
        return [" ".join(names.get(w, w) for w in s.split()) for s in self.venue.posted]

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_token(client_id, "tw", 20), fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.cancel_done(client_token(client_id, "tw", 20))


class FixHarness42(FixHarness):
    begin = "FIX.4.2"
    secrets = ()


class FixHarnessT(FixHarness):
    begin = "FIXT.1.1"


class Contract(BrokerContract):
    def test_secrets_are_not_serialisable(self, h):
        with pytest.raises(TypeError):
            pickle.dumps(h.adapter.secrets)

    def test_throttled_read_is_waited_out(self, h):
        pytest.skip("FIX has no request throttling in the pages read: nothing to wait out")


class TestFix44Contract(Contract):
    @pytest.fixture
    def factory(self):
        return FixHarness


class TestFix42Contract(Contract):
    @pytest.fixture
    def factory(self):
        return FixHarness42


class TestFixT11Contract(Contract):
    @pytest.fixture
    def factory(self):
        return FixHarnessT


# ------------------------------------------------------------------------------------------- #
# What is sent                                                                                #
# ------------------------------------------------------------------------------------------- #
def connected(cls=FixHarness, **kw):
    h = cls(**kw)
    h.adapter.connect()
    return h


def first(h, msg_type):
    return next(m for m in h.venue.received if m.msg_type == msg_type)


def tags(m, *wanted):
    return [(t, v) for t, v in m.fields if t in wanted]


class TestOrders:
    def test_new_order_single_fields_4_4(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "LMT", limit_price=190.5, tif="GTC"))
        m = first(h, "D")
        assert tags(m, 11, 55, 54, 38, 40, 44, 59) == [
            (11, client_token("c-1", "tw", 20)), (55, "AAPL"), (54, "1"), (38, "10"), (40, "2"), (44, "190.5"),
            (59, "1")]
        assert m.get(21) is None and m.get(60) == "20261215-10:20:00" and m.get(34) == "2"

    def test_the_4_2_order_carries_the_required_handlinst(self):
        h = connected(FixHarness42)
        h.adapter.place(OrderRequest("c-1", "AAPL", -5, "MKT"))
        m = first(h, "D")
        assert m.get(21) == "1" and m.get(54) == "2" and m.get(40) == "1" and m.get(59) == "0" and m.get(44) is None

    def test_order_types_and_times_in_force(self):
        h = connected()
        for i, (typ, tif, expect) in enumerate([("STP", "DAY", ("3", "0")), ("STP LMT", "OPG", ("4", "2")),
                                                 ("MKT", "GTD", ("1", "6"))]):
            h.adapter.place(OrderRequest(f"x{i}", "AAPL", 1, typ, limit_price=10.0 if typ == "STP LMT" else None,
                                         stop_price=9.0 if "STP" in typ else None, tif=tif,
                                         good_till=int((CLOCK + 3600) * 1e9) if tif == "GTD" else None))
            m = [x for x in h.venue.received if x.msg_type == "D"][-1]
            assert (m.get(40), m.get(59)) == expect
            if typ.startswith("STP"):
                assert m.get(99) == "9"
            if tif == "GTD":
                assert m.get(126) == "20261215-11:20:00"
        assert of_type(drain_all(h.adapter), Rejected) == []

    def test_what_cannot_be_expressed_is_refused_before_sending(self):
        h = connected()
        for req in (OrderRequest("a", "AAPL", 1, "MOC"), OrderRequest("b", "AAPL", 1, "LMT"),
                    OrderRequest("c", "AAPL", 1, "MKT", tif="GTD"), OrderRequest("d", "A|B", 1),
                    OrderRequest("e", "AAPL", 1, "STP")):
            h.adapter.place(req)
        assert len(of_type(drain_all(h.adapter), Rejected)) == 5 and h.venue.posted == []

    def test_a_fractional_quantity_is_written_plainly(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 0.25))
        assert first(h, "D").get(38) == "0.25"

    def test_cancel_request_fields(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", -7, "LMT", limit_price=10.0))
        drain_all(h.adapter)
        h.adapter.cancel("c-1")
        m = first(h, "F")
        assert m.get(41) == client_token("c-1", "tw", 20) and m.get(11) != m.get(41) and m.get(37) == "OID1"
        assert (m.get(55), m.get(54), m.get(38)) == ("AAPL", "2", "7") and m.get(60)
        h.cancel_at_venue("c-1")
        assert [c.client_id for c in of_type(drain_all(h.adapter), Canceled)] == ["c-1"]

    def test_a_cancel_the_counterparty_refuses_is_a_notice(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 1, "LMT", limit_price=1.0))
        drain_all(h.adapter)
        h.venue.orders.clear()                                  # the counterparty no longer knows it
        h.adapter.cancel("c-1")
        notes = [n.message for n in of_type(drain_all(h.adapter), Notice)]
        assert any("refused" in n and "unknown order" in n for n in notes)

    def test_cancel_of_an_order_from_another_session_says_so(self):
        h = connected()
        h.adapter._working["z"] = __import__("tradewind.live.rest", fromlist=["_Working"])._Working("z", "B1", "AAPL", 1)
        h.adapter.cancel("z")
        assert any("not placed in this session" in n.message for n in of_type(drain_all(h.adapter), Notice))


# ------------------------------------------------------------------------------------------- #
# What is received                                                                            #
# ------------------------------------------------------------------------------------------- #
class TestExecutionReports:
    @pytest.mark.parametrize("cls", [FixHarness, FixHarness42, FixHarnessT])
    def test_partial_then_full_fill_in_every_version(self, cls):
        h = connected(cls)
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.fill("c-1", 0.3, 100.0)
        h.fill("c-1", 1.0, 101.0)
        ex = of_type(drain_all(h.adapter), Execution)
        assert [(e.quantity, e.price) for e in ex] == [(3.0, 100.0), (7.0, 101.0)]
        assert ex[0].exec_id != ex[1].exec_id and ex[0].symbol == "AAPL"

    def test_a_sell_is_negative(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", -4, "MKT"))
        drain_all(h.adapter)
        h.fill("c-1", 1.0, 50.0)
        assert [e.quantity for e in of_type(drain_all(h.adapter), Execution)] == [-4.0]

    def test_a_resent_report_is_not_counted_twice(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.fill("c-1", 0.5, 100.0)
        frame = h.venue.outbox[-1]
        assert len(of_type(drain_all(h.adapter), Execution)) == 1
        # the same ExecID again, as a resend would bring it (a new sequence number here)
        h.venue.log.pop(h.venue.seq_out - 1)
        h.venue.seq_out -= 1
        h.venue.outbox.append(frame)
        assert of_type(drain_all(h.adapter), Execution) == [] and h.adapter.session.next_in >= 3

    def test_trade_cancel_and_correct_change_no_execution(self):
        h = connected(FixHarness42)
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        o = h.venue.orders[client_token("c-1", "tw", 20)]
        h.venue.er(o, "1", "1", [(32, "5"), (31, "9")], trans=1)
        notes = [n.message for n in of_type(drain_all(h.adapter), Notice)]
        assert any("trade cancel" in n for n in notes)
        h2 = connected()
        h2.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h2.adapter)
        h2.venue.er(h2.venue.orders[client_token("c-1", "tw", 20)], "G", "1", [(32, "5"), (31, "9")])
        out = drain_all(h2.adapter)
        assert of_type(out, Execution) == [] and any("trade correct" in n.message for n in of_type(out, Notice))

    def test_an_unmapped_status_is_a_notice_and_the_order_stays(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.venue.er(h.venue.orders[client_token("c-1", "tw", 20)], "9", "9")           # suspended
        out = drain_all(h.adapter)
        assert any("not mapped" in n.message for n in of_type(out, Notice))
        assert "c-1" in h.adapter._working

    def test_a_done_for_day_and_an_expiry_are_expiries(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.venue.er(h.venue.orders[client_token("c-1", "tw", 20)], "C", "C")
        (c,) = of_type(drain_all(h.adapter), Canceled)
        assert c.client_id == "c-1" and c.expired

    def test_a_report_for_another_order_is_ignored_with_a_notice(self):
        h = connected()
        h.venue.er({"cl": "stranger", "oid": "O9", "symbol": "AAPL", "side": "1", "qty": 1.0, "cum": 0.0, "avg": 0.0},
                   "0", "0")
        assert any("not one of our orders" in n.message for n in of_type(drain_all(h.adapter), Notice))

    def test_a_session_reject_of_the_order_is_a_refusal(self):
        h = connected()
        # the counterparty rejects message 2 (our order) at session level instead of answering it
        orig = h.venue.new_order

        def reject_at_session(m):
            h.venue.posted.append(m.get(11))
            h.venue.emit("3", [(45, m.seq), (373, 5), (58, "Value is incorrect (out of range) for this tag")])

        h.venue.new_order = reject_at_session
        h.adapter.place(OrderRequest("c-1", "AAPL", 1))
        (r,) = of_type(drain_all(h.adapter), Rejected)
        assert "Value is incorrect" in r.reason
        h.venue.new_order = orig

    def test_the_same_exec_id_on_two_orders_gives_two_executions(self):
        h = connected()
        for c in ("c-1", "c-2"):
            h.adapter.place(OrderRequest(c, "AAPL", 5, "MKT"))
        drain_all(h.adapter)
        for c in ("c-1", "c-2"):
            o = h.venue.orders[client_token(c, "tw", 20)]
            h.venue.er(o, "F", "2", [(32, "5"), (31, "9")])
            h.venue.exec_n -= 1                                 # both reports carry the same ExecID
        assert len(of_type(drain_all(h.adapter), Execution)) == 2

    def test_a_fill_arriving_with_an_answer_that_cannot_be_sent_is_not_lost(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.venue.emit("1", [(112, "ping")])
        h.fill("c-1", 1.0, 100.0)
        h.wire.send = lambda data: (_ for _ in ()).throw(ConnectionError("down"))
        out = drain_all(h.adapter)
        assert [e.quantity for e in of_type(out, Execution)] == [10.0]

    def test_a_restart_follows_the_orders_of_the_state_file(self, tmp_path):
        path, st = str(tmp_path / "w.json"), str(tmp_path / "fix.json")
        h = FixHarness(state_path=path, store_path=st)
        h.adapter.connect()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        h.adapter.disconnect()
        h.fill("c-1", 1.0, 100.0)
        again = FixAdapter(h.venue.transport("paper"), sender="TW", target="BRK", state_path=path, store_path=st,
                           environ={}, sleep=lambda s: None)
        again.connect()
        assert [e.quantity for e in of_type(again.drain(), Execution)] == [10.0]

    def test_a_malformed_report_is_an_error_not_a_guess(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        o = h.venue.orders[client_token("c-1", "tw", 20)]
        h.venue.er(o, "F", "1", [(32, "five"), (31, "9")])
        out = drain_all(h.adapter)
        assert of_type(out, Execution) == []


# ------------------------------------------------------------------------------------------- #
# The session through the adapter                                                             #
# ------------------------------------------------------------------------------------------- #
class TestSession:
    def test_the_logon_goes_out_with_the_credentials_from_the_environment(self):
        h = connected()
        lg = first(h, "A")
        assert (lg.get(553), lg.get(554), lg.get(108), lg.get(98)) == (USERNAME, PASSWORD, "30", "0")

    def test_fix_4_2_with_credentials_in_the_environment_is_refused(self):
        h = FixHarness42()
        h.adapter = FixAdapter(h.venue.transport("paper"), begin_string="FIX.4.2", sender="TW", target="BRK",
                               environ={"FIX_PASSWORD": "x"})
        with pytest.raises(AdapterError, match="4.2 Logon has no field"):
            h.adapter.connect()

    def test_a_refused_logon_is_an_error_and_the_link_is_closed(self):
        h = FixHarness()
        h.venue.logon_refused = True
        with pytest.raises(AdapterError):
            h.adapter.connect()
        assert not h.wire.connected

    def test_a_silent_counterparty_is_an_error_after_the_timeout(self):
        h = FixHarness(logon_timeout=0.5)
        h.venue.inbound = lambda raw: None
        with pytest.raises(AdapterError, match="no FIX Logon answer"):
            h.adapter.connect()

    def test_disconnect_logs_out_and_closes(self):
        h = connected()
        h.adapter.disconnect()
        assert first(h, "5") and not h.wire.connected and not h.adapter.is_connected()

    def test_the_link_drops_and_the_session_logs_on_again_and_gets_what_it_missed(self):
        h = connected(reconnect_every=0.0)
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        drain_all(h.adapter)
        h.wire.close()                                      # the link drops...
        h.fill("c-1", 1.0, 100.0)                           # ...while the fill is sent (lost in flight)
        h.venue.outbox.clear()
        out = drain_all(h.adapter, rounds=4)
        assert [c.connected for c in of_type(out, Connection)] == [False, True]
        assert h.wire.opens == 2
        assert [e.quantity for e in of_type(out, Execution)] == [10.0]       # recovered by ResendRequest
        assert any(m.msg_type == "2" for m in h.venue.received)

    def test_an_order_lost_with_the_link_is_gap_filled_not_resent(self):
        h = connected()
        h.break_network_on_next_order(still_accepted=False)
        h.adapter.place(OrderRequest("c-1", "AAPL", 10, "MKT"))
        out = drain_all(h.adapter, rounds=4)
        assert [r.client_id for r in of_type(out, Rejected)] == ["c-1"] and "UNCONFIRMED" in of_type(out, Rejected)[0].reason
        assert len(h.venue.posted) == 1 and not any(m.msg_type == "D" and m.get(43) == "Y" for m in h.venue.received)
        assert any(m.msg_type == "4" and m.get(123) == "Y" for m in h.venue.received)

    def test_sequence_numbers_survive_a_restart(self, tmp_path):
        path = str(tmp_path / "fix.json")
        h = FixHarness(store_path=path)
        h.adapter.connect()
        h.adapter.place(OrderRequest("c-1", "AAPL", 1))
        h.adapter.disconnect()
        again = FixAdapter(h.venue.transport("paper"), sender="TW", target="BRK", store_path=path, environ={})
        again.connect()
        assert [m.seq for m in h.venue.received if m.msg_type == "A"] == [1, 4]

    def test_idle_keeps_the_heartbeat_going(self):
        t = [CLOCK]
        h = FixHarness()
        h.adapter._clock_ns = lambda: int(t[0] * 1e9)
        h.adapter.session.clock = lambda: t[0]
        h.adapter.connect()
        t[0] += 31
        h.adapter.idle(0.0)
        assert any(m.msg_type == "0" for m in h.venue.received)

    def test_a_too_low_number_ends_the_session_for_good(self):
        h = connected()
        h.venue.seq_out = 1                                  # the counterparty repeats a number without PossDup
        h.venue.emit("0", [])
        out = drain_all(h.adapter)
        assert any(c.connected is False for c in of_type(out, Connection))
        assert h.adapter.session.state == "closed" and h.wire.opens == 1

    def test_repr_and_notices_never_hold_the_password(self):
        h = connected()
        h.adapter.place(OrderRequest("c-1", "AAPL", 1))
        assert PASSWORD not in repr(h.adapter) and USERNAME not in repr(h.adapter)
        assert PASSWORD not in repr(h.adapter.secrets) and PASSWORD not in repr(h.venue.received[0])
        sent = [m for m in h.venue.received if m.msg_type != "A"]
        assert all(PASSWORD not in repr(m) and PASSWORD.encode() not in m.raw for m in sent)


class TestPaperByDefault:
    def test_the_live_transport_needs_both_keys(self):
        for live, env in ((False, {}), (True, {}), (False, {"TRADEWIND_FIX_LIVE": "1"})):
            h = FixHarness(live=live, environ=env)
            a = h.production(live, env)
            with pytest.raises(AdapterError, match="TRADEWIND_FIX_LIVE"):
                a.connect()
            assert h.venue.requests == [] and h.wire.opens == 0         # nothing was even opened
        h = FixHarness()
        a = h.production(True, {"TRADEWIND_FIX_LIVE": "1"})
        a.connect()
        assert a.mode == "LIVE" and a.armed

    def test_an_unknown_environment_is_refused_unless_armed(self):
        h = FixHarness()
        h.adapter.transport.environment = "staging"
        with pytest.raises(AdapterError):
            h.adapter.connect()
