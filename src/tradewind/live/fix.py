"""Generic FIX adapter: ``FixAdapter``, orders over a FIX session you transport, **experimental**.

Written from the public FIX specification as mirrored by OnixS's FIX dictionary (read on
2026-12-15: the NewOrderSingle, OrderCancelRequest, ExecutionReport and OrderCancelReject pages
of FIX 4.2, 4.4 and 5.0 SP2, the field pages Side, OrdType, TimeInForce, OrdStatus, ExecType,
ExecTransType, HandlInst, ApplVerID; the URLs are in ``CLEANROOM.md``). The encoding and the
session layer are in ``fixwire``. Never run against a counterparty: the exchanges in the tests
are written by hand from those pages.

**No FIX engine, no socket.** You give the adapter a ``FixTransport`` (``open``, ``send``,
``receive``, ``close``, ``environment``): the bytes' road is yours (TCP, TLS, a VPN, a vendor
gateway), so is the certification the counterparty demands. The adapter owns the session
(sequence numbers, heartbeats, resend) and the orders.

**Paper by default.** ``transport.environment`` is ``"paper"`` (a test or certification
session) or ``"live"``; ``"live"`` is refused unless the adapter is built with ``live=True``
**and** ``TRADEWIND_FIX_LIVE=1`` is in the environment. The adapter cannot know that a session
you call ``"paper"`` is one: that is your word.

**Secrets.** ``FIX_PASSWORD`` and ``FIX_USERNAME`` (optional; the Logon of FIX 4.4 and FIXT 1.1
has ``Username`` and ``Password``; the 4.2 Logon has none, so none is sent). They come from the
environment, are never in a ``repr``, a log or a stored file, and are scrubbed from what the
counterparty echoes.

**A lost order is never resent.** When the counterparty asks for a resend that covers a
``NewOrderSingle`` it is *skipped* with a gap fill (the specification lets a sender skip
application messages it does not want to retransmit), unless ``resend_orders=True``: an order
the adapter has already reported ``UNCONFIRMED`` must not appear later.

**Orders.** ``NewOrderSingle`` (market, limit, stop and stop-limit; time in force day, GTC,
at the opening, good till date), ``OrderCancelRequest``. An order is acknowledged by the first
``ExecutionReport`` for its ``ClOrdID``; with none within ``ack_timeout`` it is *ambiguous*,
looked up after reconnecting, never sent again, and reported ``UNCONFIRMED`` when not found.
Account, positions and cash are not FIX messages here: give ``account=`` a function of yours.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from .adapter import AdapterError
from .fixwire import (
    FileStore,
    FixMessage,
    FixSession,
    FixTransport,
    MemoryStore,
    SessionConfig,
    parse_utc_timestamp,
    utc_timestamp,
)
from .guards import RiskLimits
from .messages import Connection, Notice, OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    ModeGuard,
    RestBrokerAdapter,
    RestError,
    SecretSet,
    VenueFill,
    VenueOrder,
    _Working,
    client_token,
)

PASSWORD_ENV = "FIX_PASSWORD"
USERNAME_ENV = "FIX_USERNAME"
LIVE_ENV = "TRADEWIND_FIX_LIVE"
GUARD = ModeGuard("fix", ("paper",), ("live",))

#: OrdType (40): market, limit, stop, stop limit
ORD_TYPE = {"MKT": "1", "LMT": "2", "STP": "3", "STP LMT": "4"}
#: TimeInForce (59): day, good till cancel, at the opening, good till date
TIF = {"DAY": "0", "GTC": "1", "OPG": "2", "GTD": "6"}
#: OrdStatus (39) -> the reduced status; absent: a Notice and the order stays as it was
STATUS = {"0": WORKING, "A": WORKING, "1": PARTIAL, "2": FILLED, "3": EXPIRED, "4": CANCELED, "6": WORKING,
          "8": REJECTED, "C": EXPIRED, "E": WORKING}


class FixFormatError(RestError):
    """The counterparty sent an ExecutionReport the specification does not describe."""


@dataclass
class _Order:
    client_id: str
    cl_ord_id: str
    symbol: str
    quantity: float                     # signed
    seq: int = 0
    order_id: str = ""
    status: str = WORKING
    filled: float = 0.0
    cancel_ids: list[str] = field(default_factory=list)
    reason: str = ""
    time: int = 0
    answered: bool = False


def _num(x: str | None, what: str) -> float:
    try:
        v = float(x)                    # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise FixFormatError(f"the ExecutionReport's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise FixFormatError(f"the ExecutionReport's {what} is not finite", 200)
    return v


def _qty(q: float) -> str:
    """A FIX float: plain decimal, no exponent."""
    if not math.isfinite(q):
        raise ValueError("a quantity or price must be finite")
    s = format(abs(q), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class FixAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` over one FIX session you transport. Paper by default."""

    broker = "fix"
    currency = "USD"
    order_types = tuple(ORD_TYPE)

    def __init__(self, transport: FixTransport, *, begin_string: str = "FIX.4.4", sender: str, target: str,
                 heart_bt_int: int = 30, reset_on_logon: bool = False, account_id: str | None = None,
                 hand_inst: str | None = None, account: Callable[[], tuple] | None = None,
                 live: bool = False, limits: RiskLimits | None = None, store_path: str | None = None,
                 ack_timeout: float = 10.0, logon_timeout: float = 10.0, reconnect_every: float = 5.0,
                 resend_max_age: float = 300.0, resend_orders: bool = False, environ: Mapping[str, str] | None = None, **kw):
        super().__init__(None, guard=GUARD, live=live, limits=limits, environ=environ, **kw)
        self.transport = transport
        env = os.environ if environ is None else environ
        self.secrets = SecretSet(password=env.get(PASSWORD_ENV, ""), username=env.get(USERNAME_ENV, ""))
        cfg = SessionConfig(begin_string, sender, target, heart_bt_int, reset_on_logon,
                            self.secrets.get("username") if begin_string != "FIX.4.2" else "",
                            self.secrets.get("password") if begin_string != "FIX.4.2" else "",
                            logon_timeout, resend_max_age=resend_max_age,
                            no_resend=frozenset() if resend_orders else frozenset({"D"}))
        self.session = FixSession(cfg, FileStore(store_path) if store_path else MemoryStore(),
                                  clock=lambda: self._clock_ns() / 1e9)
        self.account_id = account_id
        self.hand_inst = hand_inst if hand_inst is not None else ("1" if begin_string == "FIX.4.2" else None)
        self.account_source = account
        self.ack_timeout = float(ack_timeout)
        self.reconnect_every = float(reconnect_every)
        self._orders: dict[str, _Order] = {}          # ClOrdID -> order (ours)
        self._by_cancel: dict[str, str] = {}          # a cancel's ClOrdID -> the order's
        self._events: list = []
        self._latest: dict[str, VenueOrder] = {}
        self._fills: list[VenueFill] = []
        self._last_attempt = float("-inf")
        self._down = False

    def __repr__(self) -> str:
        return (f"FixAdapter({self.session.cfg.begin_string}, {self.session.cfg.sender}->{self.session.cfg.target}, "
                f"{self.transport.environment}, {self.session.state})")

    __str__ = __repr__

    # -- mode ------------------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return "LIVE" if self.armed and self.transport.environment != "paper" else "paper"

    def _check_guard(self) -> None:
        self.guard.check(str(self.transport.environment), self.live_requested, self.environ)

    # -- the session's I/O -----------------------------------------------------------------
    def _scrub(self, text: str) -> str:
        return self.secrets.scrub(text)

    def _apply(self, out) -> None:
        """What the session produced: what was received is handled first (the session has already
        consumed and saved the numbers: nothing would bring it again), then the answers are written."""
        for note in out.notes:
            self._events.append(Notice(self._scrub(note), 0, "", self.now()))
        for rej in out.rejected:
            self._guarded(self._on_session_reject, rej)
        for msg in out.messages:
            self._guarded(self._on_message, msg)
        try:
            for frame in out.send:
                self.transport.send(frame)
        except (OSError, ConnectionError) as exc:
            self._drop(self._scrub(f"sending failed: {type(exc).__name__}: {exc}"))
            return
        if out.close:
            self._drop("the session was ended: " + (out.notes[-1] if out.notes else ""))

    def _guarded(self, handler, msg) -> None:
        try:
            handler(msg)
        except Exception as exc:                             # noqa: BLE001 - one bad report must not lose the batch
            self._note(f"message {msg.msg_type} could not be read ({type(exc).__name__}: {exc}): "
                       "check the account")

    def _drop(self, why: str) -> None:
        self._close_transport()
        self.session.link_lost()
        if not self._down:
            self._down = True
            self._events.append(Connection(False, self._scrub(why.strip()), 0, self.now()))

    def _close_transport(self) -> None:
        try:
            self.transport.close()
        except Exception as exc:                             # noqa: BLE001 - a link that will not close is closed enough
            self._events.append(Notice(self._scrub(f"closing the transport: {type(exc).__name__}: {exc}"), 0, "",
                                       self.now()))

    def pump(self, timeout: float = 0.0) -> bool:
        """Read what the transport has, run the session's timers; True when bytes came."""
        got = False
        if self.session.state in ("down", "closed"):
            self._reconnect()
            return False
        try:
            data = self.transport.receive(timeout)
        except (OSError, ConnectionError):
            self._drop("the link was closed")
            return False
        if data:
            got = True
            self._apply(self.session.receive(data))
        if self.session.state not in ("down", "closed"):
            self._apply(self.session.tick())
        return got

    def _wait(self, done: Callable[[], bool], timeout: float) -> bool:
        end = self._monotonic() + timeout
        for _ in range(int(timeout / 0.05) + 2):
            got = self.pump(0.0)
            if done():
                return True
            if self._monotonic() >= end:
                return False
            if not got:
                self._sleep(0.05)
        return done()

    def _reconnect(self, force: bool = False) -> None:
        """Open the transport again and send a Logon (the sequence numbers go on, the
        counterparty resends what we missed)."""
        if self.session.state == "closed" and not force:
            return
        now = self._monotonic()
        if not force and now - self._last_attempt < self.reconnect_every:
            return
        self._last_attempt = now
        try:
            self._check_guard()
            self.transport.open()
            self.session.state = "down"
            self._apply(self.session.start())
        except AdapterError as exc:
            self._last_attempt = self._monotonic()
            self._events.append(Notice(f"reconnect refused: {exc}", 0, "", self.now()))
            return
        except (OSError, ConnectionError, RestError) as exc:
            self._last_attempt = self._monotonic()
            self._events.append(Notice(self._scrub(f"reconnect failed: {type(exc).__name__}: {exc}"), 0, "", self.now()))
            return
        up = self._wait(lambda: self.session.state == "active", self.session.cfg.logon_timeout)
        self._last_attempt = self._monotonic()                 # the delay runs from the end of the attempt
        if up and self._down:
            self._down = False
            self._events.append(Connection(True, "FIX session logged on again", 0, self.now()))

    # -- the adapter's hooks ---------------------------------------------------------------
    def open_session(self) -> None:
        self._check_guard()                                   # before anything is opened
        if self.session.cfg.begin_string == "FIX.4.2" and (self.secrets.get("password") or self.secrets.get("username")):
            raise AdapterError("FIX_USERNAME / FIX_PASSWORD are set but the FIX 4.2 Logon has no field for them")
        try:
            self.transport.open()
        except (OSError, ConnectionError) as exc:
            raise AdapterError(self._scrub(f"the transport could not be opened: {exc}")) from None
        self._down = False
        self._apply(self.session.start())
        if not self._wait(lambda: self.session.state == "active", self.session.cfg.logon_timeout):
            self._close_transport()
            raise AdapterError(f"no FIX Logon answer within {self.session.cfg.logon_timeout:g}s "
                               f"(session {self.session.state})")

    def stop(self) -> None:
        if self.session.state == "active":
            try:
                self._apply(self.session.logout())
                self._wait(lambda: self.session.state != "logout_sent", self.session.cfg.logout_wait)
            except RestError:
                pass
        self._close_transport()
        self.session.link_lost()

    def idle(self, seconds: float) -> None:
        end = self._monotonic() + max(0.0, float(seconds))
        while True:
            got = self.pump(min(0.2, max(0.0, end - self._monotonic())))
            if self._monotonic() >= end:
                break
            if not got:
                self._sleep(0.05)

    def translate(self, request: OrderRequest) -> dict:
        try:
            self._check_guard()
        except AdapterError as exc:
            raise ValueError(str(exc)) from None
        if request.order_type not in ORD_TYPE:
            raise ValueError(f"{request.order_type} orders have no FIX counterpart here (market, limit, stop, stop limit)")
        if request.tif not in TIF:
            raise ValueError(f"time in force {request.tif} is not offered (DAY, GTC, OPG, GTD)")
        if request.order_type in ("LMT", "STP LMT") and request.limit_price is None:
            raise ValueError("a limit order needs a limit price")
        if request.order_type in ("STP", "STP LMT") and request.stop_price is None:
            raise ValueError("a stop order needs a stop price")
        if request.tif == "GTD" and not request.good_till:
            raise ValueError("a GTD order needs good_till")
        if not request.symbol or any(c in request.symbol for c in "|\x01= "):
            raise ValueError(f"symbol {request.symbol!r} cannot be a FIX Symbol")
        cl = client_token(request.client_id, "tw", 20)
        now = self.now() / 1e9
        body: list[tuple[int, object]] = [(11, cl)]
        if self.hand_inst:
            body.append((21, self.hand_inst))
        if self.account_id:
            body.append((1, self.account_id))
        body += [(55, request.symbol), (54, "1" if request.quantity > 0 else "2"),
                 (60, utc_timestamp(now, self.session.cfg.millis)), (38, _qty(request.quantity)),
                 (40, ORD_TYPE[request.order_type])]
        if request.limit_price is not None and request.order_type in ("LMT", "STP LMT"):
            body.append((44, _qty(float(request.limit_price))))
        if request.stop_price is not None and request.order_type in ("STP", "STP LMT"):
            body.append((99, _qty(float(request.stop_price))))
        body.append((59, TIF[request.tif]))
        if request.tif == "GTD":
            body.append((126, utc_timestamp(int(request.good_till or 0) / 1e9, self.session.cfg.millis)))
        return {"cl": cl, "body": body}

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        cl = payload["cl"]
        self.remember(cl, request.client_id)
        order = _Order(request.client_id, cl, request.symbol, float(request.quantity), time=self.now())
        self._orders[cl] = order
        if self.session.state != "active":
            self.pump(0.0)
        if self.session.state != "active":
            raise RestError("the FIX session is not logged on: the order was not sent", 400)   # a definite refusal
        frame, seq = self.session.send_application("D", payload["body"])
        order.seq = seq
        try:
            self.transport.send(frame)
        except (OSError, ConnectionError) as exc:
            self._drop("the link broke while sending an order")
            raise RestError(self._scrub(f"network: {type(exc).__name__}: {exc}"), 0) from None
        if not self._wait(lambda: order.answered, self.ack_timeout):
            raise RestError(f"no ExecutionReport for {cl} within {self.ack_timeout:g}s", 0)
        return self._venue(order)

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        cl = client_token(request.client_id, "tw", 20)
        order = self._orders.get(cl)
        if order is None:
            return None
        if not order.answered:
            if self.session.state != "active":
                self._reconnect(force=True)
            self._wait(lambda: order.answered, self.ack_timeout)
        return self._venue(order) if order.answered else None

    def cancel_order(self, working: _Working) -> None:
        cl = next((c for c, o in self._orders.items() if o.client_id == working.client_id), None)
        if cl is None:
            raise RestError("this order was not placed in this session: cancel it with your own client", 0)
        order = self._orders[cl]
        cancel_id = client_token(f"{order.client_id}:cancel:{len(order.cancel_ids) + 1}", "tx", 20)
        order.cancel_ids.append(cancel_id)
        self._by_cancel[cancel_id] = cl
        body: list[tuple[int, object]] = [(41, cl)]
        if order.order_id:
            body.append((37, order.order_id))
        body += [(11, cancel_id)]
        if self.account_id:
            body.append((1, self.account_id))
        body += [(55, order.symbol), (54, "1" if order.quantity > 0 else "2"),
                 (60, utc_timestamp(self.now() / 1e9, self.session.cfg.millis)), (38, _qty(order.quantity))]
        if self.session.state != "active":
            raise RestError("the FIX session is not logged on: the cancel was not sent", 400)
        frame, _seq = self.session.send_application("F", body)
        try:
            self.transport.send(frame)
        except (OSError, ConnectionError) as exc:
            self._drop("the link broke while sending a cancel")
            raise RestError(self._scrub(f"network: {type(exc).__name__}: {exc}"), 0) from None

    # -- what the counterparty says ------------------------------------------------------------
    def _venue(self, o: _Order) -> VenueOrder:
        return VenueOrder(o.client_id, o.order_id or o.cl_ord_id, o.symbol, o.quantity, o.status, o.filled,
                          o.reason, o.time)

    def _note(self, text: str, client: str = "") -> None:
        self._events.append(Notice(self._scrub(text), 0, client, self.now()))

    def _on_session_reject(self, msg: FixMessage) -> None:
        text = self._scrub(msg.get(58) or "")
        ref = int(msg.get(45) or 0) if (msg.get(45) or "0").isdigit() else 0
        for o in self._orders.values():
            if o.seq and o.seq == ref and not o.answered:
                o.status, o.reason, o.answered = REJECTED, f"session Reject: {text}", True
                self._latest[o.client_id] = self._venue(o)
                self._events.append(self._latest[o.client_id])
                return
        self._note(f"Reject of message {ref}: {text} (reason {msg.get(373)})")

    def _on_message(self, msg: FixMessage) -> None:
        t = msg.msg_type
        if t == "8":
            self._on_exec_report(msg)
        elif t == "9":
            cl = self._by_cancel.get(msg.get(11) or "") or msg.get(41) or ""
            o = self._orders.get(cl)
            self._note(f"cancel of {o.client_id if o else cl} refused (CxlRejReason {msg.get(102)}): "
                       f"{msg.get(58) or ''}", o.client_id if o else "")
        else:
            self._note(f"message {t} is not handled here and was ignored")

    def _on_exec_report(self, msg: FixMessage) -> None:
        cl = msg.get(11) or ""
        o = self._orders.get(cl) or self._orders.get(self._by_cancel.get(cl, "")) or self._orders.get(msg.get(41) or "")
        if o is None and cl in self._client:                    # placed by an earlier run (state file)
            sign = -1.0 if (msg.get(54) or "1") in ("2", "5", "6") else 1.0
            o = _Order(self._client[cl], cl, msg.get(55) or "", sign * _num(msg.get(38) or "0", "OrderQty"),
                       answered=True)
            self._orders[cl] = o
            self._working.setdefault(o.client_id, _Working(o.client_id, msg.get(37) or cl, o.symbol, o.quantity))
        if o is None:
            self._note(f"ExecutionReport for {cl or msg.get(37)}: not one of our orders, ignored")
            return
        exec_type = msg.get(150) or msg.get(39) or ""
        status = msg.get(39) or ""
        trans = msg.get(20)                                    # FIX 4.2 ExecTransType
        text = self._scrub(msg.get(58) or "")
        if msg.get(37):
            o.order_id = msg.get(37) or ""
        if trans in ("1", "2") or exec_type in ("G", "H"):
            self._note(f"trade {'cancel' if trans == '1' or exec_type == 'H' else 'correct'} for "
                       f"{o.client_id} (ExecID {msg.get(17)}): reconcile with the broker, no execution is changed",
                       o.client_id)
            return
        sign = -1.0 if o.quantity < 0 else 1.0                 # from the order we sent, not the echoed Side
        o.time = int(parse_utc_timestamp(msg.get(60) or "") * 1e9) or self.now()
        cum = msg.get(14)
        if cum is not None:
            o.filled = _num(cum, "CumQty")
        last_qty = msg.get(32)
        if exec_type in ("F", "1", "2") and last_qty is not None and trans != "3":
            qty = _num(last_qty, "LastQty/LastShares")
            if qty > 0:
                if not msg.get(17):
                    raise FixFormatError("an execution without an ExecID", 200)
                fill = VenueFill(o.client_id, f"{o.cl_ord_id}:{msg.get(17)}", o.symbol, sign * qty, _num(msg.get(31), "LastPx"),
                                 0.0, o.time)
                self._fills.append(fill)
                self._events.append(fill)
        new = STATUS.get(status)
        if new is None:
            self._note(f"{o.client_id}: OrdStatus {status!r} is not mapped (suspended, stopped, restated...): "
                       "the order is left as it was, check the account", o.client_id)
        else:
            if o.status not in (FILLED, CANCELED, EXPIRED, REJECTED) or new not in (WORKING, PARTIAL):
                o.status = new                                 # a late, older report never reopens an order
            if new == REJECTED:
                code = msg.get(103)
                o.reason = f"{text} (OrdRejReason {code})".strip() if code else (text or "rejected by the counterparty")
            elif new in (CANCELED, EXPIRED):
                o.reason = text or ("expired" if new == EXPIRED else "canceled")
        o.answered = True
        self._latest[o.client_id] = self._venue(o)
        self._events.append(self._latest[o.client_id])

    # -- the base's reading hooks ------------------------------------------------------------------
    def receive(self) -> list:
        self.pump(0.0)
        out, self._events = self._events, []
        batch = {id(x) for x in out}
        seen = {x.client_id for x in out if isinstance(x, VenueOrder)}
        for cid, v in list(self._latest.items()):              # a final status the base held back waits for its fills
            if cid in self._working and v.status in (FILLED, CANCELED, EXPIRED, REJECTED) and cid not in seen \
                    and id(v) not in batch:
                out.append(v)
        return out

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        return []                                              # pushed: see receive()

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        return []

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        return [f for f in self._fills if f.time >= since_ns]

    def fetch_open_orders(self) -> list[VenueOrder]:
        return [self._venue(o) for o in self._orders.values() if o.answered and o.status in (WORKING, PARTIAL)]

    def fetch_account(self) -> tuple[float | None, float | None]:
        if self.account_source is None:
            return None, None
        got = self.account_source()
        return float(got[0]), float(got[1])

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        if self.account_source is None:
            return []
        got = self.account_source()
        return [(str(s), float(q), float(c)) for s, q, c in (got[2] if len(got) > 2 else ())]


__all__ = ["GUARD", "LIVE_ENV", "ORD_TYPE", "PASSWORD_ENV", "STATUS", "TIF", "USERNAME_ENV", "FixAdapter",
           "FixFormatError"]
