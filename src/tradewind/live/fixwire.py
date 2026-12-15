"""FIX tag=value encoding and the FIX session layer, with no network and no FIX engine.

Written from the public specification of the FIX Trading Community as mirrored by OnixS's
FIX dictionary (www.onixs.biz/fix-dictionary, read on 2026-12-15: the FIX 4.2, 4.4 and
5.0 SP2 message pages, the standard header and trailer, the FIXT 1.1 "Session Protocol"
section, Appendix B "CheckSum Calculation"; the URLs are in ``CLEANROOM.md``). Nothing here was
run against a counterparty: it is tested on exchanges written by hand from those pages.

**Encoding.** ``8=BeginString|9=BodyLength|35=MsgType|...|10=CheckSum|`` with ``|`` the SOH
byte (0x01). ``BodyLength`` is "message length, in bytes, forward to the CheckSum field":
here, the bytes from the one after the SOH that ends field 9 up to and including the SOH that
ends the field before ``10=``. (The pages read do not say where the count starts; this is the
reading of "forward to"; confirm it against your counterparty.) ``CheckSum`` is the sum of every
byte of the message up to but not including the checksum field, modulo 256, as three digits.

**Session** (``FixSession``, the *initiator* side only): Logon, Heartbeat, TestRequest,
ResendRequest, SequenceReset (gap fill and reset), Reject and Logout, with the sequence number
rules of the FIXT 1.1 section: a number too high asks for a resend, a number too low without
``PossDupFlag`` ends the session, administrative messages are never resent (a gap fill takes
their place), a resend carries ``PossDupFlag=Y`` and ``OrigSendingTime``. The session does no
I/O: it takes bytes and a clock and returns the bytes to send and the messages received.
``FixTransport`` is what *you* supply to move the bytes (a TCP or TLS socket, a VPN link): this
package opens no socket.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

SOH = b"\x01"
_START = re.compile(rb"(?<![0-9])8=FIX")
SESSION_TYPES = frozenset({"0", "1", "2", "3", "4", "5", "A"})
#: DefaultApplVerID (1137) for FIX 5.0 SP2: "9", the value list of ApplVerID (1128)
APPL_VER_FIX50SP2 = "9"
VERSIONS = ("FIX.4.2", "FIX.4.4", "FIXT.1.1")


class FixFormatError(ValueError):
    """Bytes that are not a valid FIX message. ``kind``: ``format``, ``bodylength``, ``checksum``."""

    def __init__(self, message: str, kind: str = "format"):
        super().__init__(message)
        self.kind = kind


# --------------------------------------------------------------------------------------------- #
# Encoding                                                                                      #
# --------------------------------------------------------------------------------------------- #
def checksum(data: bytes) -> int:
    """Sum of the bytes, modulo 256 (Appendix B)."""
    return sum(data) % 256


def utc_timestamp(epoch: float, millis: bool = False) -> str:
    """``YYYYMMDD-HH:MM:SS`` (or ``.sss``): the UTCTimestamp form."""
    d = _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc)
    s = d.strftime("%Y%m%d-%H:%M:%S")
    return s + f".{d.microsecond // 1000:03d}" if millis else s


def parse_utc_timestamp(text: str) -> float:
    """Epoch seconds of a UTCTimestamp, or 0.0 when it is not one."""
    for fmt in ("%Y%m%d-%H:%M:%S.%f", "%Y%m%d-%H:%M:%S"):
        try:
            return _dt.datetime.strptime(text, fmt).replace(tzinfo=_dt.timezone.utc).timestamp()
        except ValueError:
            continue
    return 0.0


def _value(v) -> str:
    s = v if isinstance(v, str) else str(v)
    if "\x01" in s:
        raise ValueError("a FIX value cannot contain the SOH character")
    try:
        s.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("a FIX value is ASCII here (the Encoded* fields are not offered)") from None
    return s


def encode(begin_string: str, fields: Sequence[tuple[int, object]]) -> bytes:
    """A complete message from its fields **after** ``8`` and ``9`` (the first must be
    ``35``). ``BodyLength`` and ``CheckSum`` are computed."""
    if not fields or int(fields[0][0]) != 35:
        raise ValueError("the first field after BeginString and BodyLength is MsgType (35)")
    body = b"".join(f"{int(t)}={_value(v)}".encode("ascii") + SOH for t, v in fields)
    if any(int(t) in (8, 9, 10) for t, _ in fields):
        raise ValueError("tags 8, 9 and 10 are computed, not given")
    head = f"8={_value(begin_string)}".encode("ascii") + SOH + f"9={len(body)}".encode("ascii") + SOH
    msg = head + body
    return msg + f"10={checksum(msg):03d}".encode("ascii") + SOH


class FixMessage:
    """A decoded message: its fields in order (a tag may repeat, in a repeating group)."""

    __slots__ = ("fields", "raw")

    def __init__(self, fields: Sequence[tuple[int, str]], raw: bytes = b""):
        self.fields = tuple(fields)
        self.raw = raw

    def get(self, tag: int, default: str | None = None) -> str | None:
        for t, v in self.fields:
            if t == tag:
                return v
        return default

    def all(self, tag: int) -> list[str]:
        return [v for t, v in self.fields if t == tag]

    @property
    def msg_type(self) -> str:
        return self.get(35) or ""

    @property
    def seq(self) -> int:
        try:
            return int(self.get(34) or "")
        except ValueError:
            return 0

    def __repr__(self) -> str:                      # a password is never in a repr (554 is hidden)
        return "FixMessage(" + "|".join(f"{t}={'***' if t in (554, 925, 96) else v}" for t, v in self.fields) + ")"


def decode(raw: bytes) -> FixMessage:
    """One message, checked: BeginString, BodyLength and MsgType in the first three places,
    CheckSum last, both numbers correct."""
    if not raw.endswith(SOH):
        raise FixFormatError("a message ends with SOH")
    parts = raw[:-1].split(SOH)
    pairs: list[tuple[int, str]] = []
    for p in parts:
        tag, eq, val = p.partition(b"=")
        if not eq or not tag.isdigit():
            raise FixFormatError(f"not a tag=value field: {p[:20]!r}")
        pairs.append((int(tag), val.decode("ascii", "replace")))
    if len(pairs) < 4 or pairs[0][0] != 8 or pairs[1][0] != 9 or pairs[2][0] != 35 or pairs[-1][0] != 10:
        raise FixFormatError("a message starts 8, 9, 35 and ends with 10")
    cut = raw.rfind(SOH + b"10=") + 1
    first = raw.index(SOH)
    start = raw.index(SOH, first + 1) + 1                           # the byte after the SOH ending field 9
    try:
        declared = int(pairs[1][1])
    except ValueError:
        raise FixFormatError("BodyLength is not a number", "bodylength") from None
    if declared != cut - start:
        raise FixFormatError(f"BodyLength {declared} but the message has {cut - start} bytes", "bodylength")
    given = pairs[-1][1]
    if len(given) != 3 or not given.isdigit() or int(given) != checksum(raw[:cut]):
        raise FixFormatError(f"CheckSum {given} should be {checksum(raw[:cut]):03d}", "checksum")
    return FixMessage(pairs, raw)


class Framer:
    """Cuts a byte stream into messages (a message may arrive in pieces or several at once).
    ``feed(data)`` returns the complete raw messages; what cannot start a message is dropped
    and counted in ``dropped``."""

    def __init__(self):
        self.buffer = b""
        self.dropped = 0

    def feed(self, data: bytes) -> list[bytes]:
        self.buffer += data
        out: list[bytes] = []
        while self.buffer:
            if not self.buffer.startswith(b"8="):
                m = _START.search(self.buffer)
                if m is None:                                  # keep a tail: a BeginString may be cut in two
                    keep = 4
                    self.dropped += max(0, len(self.buffer) - keep)
                    self.buffer = self.buffer[-keep:]
                    break
                self.dropped += m.start()
                self.buffer = self.buffer[m.start():]
                continue
            e1 = self.buffer.find(SOH)
            if e1 < 0:
                break
            e2 = self.buffer.find(SOH, e1 + 1)
            if e2 < 0:
                break
            f9 = self.buffer[e1 + 1:e2]
            if not f9.startswith(b"9=") or not f9[2:].isdigit() or len(f9) > 8:
                self.dropped += 1
                self.buffer = self.buffer[1:]
                continue
            end = e2 + 1 + int(f9[2:]) + 7                          # body, then "10=" + 3 digits + SOH
            if len(self.buffer) < end:
                break
            if self.buffer[end - 7:end - 4] != b"10=" or self.buffer[end - 1:end] != SOH:
                self.dropped += 1
                self.buffer = self.buffer[1:]
                continue
            out.append(self.buffer[:end])
            self.buffer = self.buffer[end:]
        return out


# --------------------------------------------------------------------------------------------- #
# What you supply: the transport and the store                                                  #
# --------------------------------------------------------------------------------------------- #
class FixTransport(Protocol):
    """Your link to the counterparty (a socket, TLS, a VPN): bytes in, bytes out.

    ``environment`` is ``"paper"`` (a test or certification session) or ``"live"``: the adapter
    refuses ``"live"`` without its two keys. ``receive`` returns what arrived, ``b""`` when
    nothing did within ``timeout`` seconds, and raises ``ConnectionError`` when the link is
    closed. ``open`` may be called again after a ``close`` (a new connection)."""

    environment: str

    def open(self) -> None: ...
    def send(self, data: bytes) -> None: ...
    def receive(self, timeout: float) -> bytes: ...
    def close(self) -> None: ...


class MemoryStore:
    """Sequence numbers and the application messages sent (what a resend needs), in memory."""

    def __init__(self):
        self.next_in = 1
        self.next_out = 1
        self.sent: dict[int, tuple[str, list[tuple[int, str]], float]] = {}

    def save(self) -> None:
        pass

    def reset(self) -> None:
        self.next_in = self.next_out = 1
        self.sent.clear()


class FileStore(MemoryStore):
    """The same, kept in a JSON file (written atomically). It holds no password: only
    application messages are kept, administrative ones are not resent."""

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            self.next_in, self.next_out = int(d["next_in"]), int(d["next_out"])
            self.sent = {int(k): (v[0], [(int(t), s) for t, s in v[1]], float(v[2])) for k, v in d["sent"].items()}

    def save(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"next_in": self.next_in, "next_out": self.next_out,
                       "sent": {str(k): [v[0], v[1], v[2]] for k, v in self.sent.items()}}, fh)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------------------------- #
# The session                                                                                   #
# --------------------------------------------------------------------------------------------- #
@dataclass
class SessionConfig:
    begin_string: str = "FIX.4.4"
    sender: str = ""
    target: str = ""
    heart_bt_int: int = 30
    reset_on_logon: bool = False        # ResetSeqNumFlag(141)=Y on the Logon
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    logon_timeout: float = 10.0
    slack: float | None = None          # "some reasonable transmission time" after HeartBtInt; None: max(1, 20 %)
    resend_max_age: float = 300.0       # an application message older than this is gap-filled, not resent
    no_resend: frozenset = frozenset()  # MsgTypes always gap-filled, never resent (the spec lets a sender skip them)
    logout_wait: float = 5.0
    millis: bool = False

    def __post_init__(self):
        if self.begin_string not in VERSIONS:
            raise ValueError(f"begin_string is one of {VERSIONS} (FIXT.1.1 carries FIX 5.0 SP2)")
        if not self.sender or not self.target:
            raise ValueError("SenderCompID and TargetCompID are required")
        if self.heart_bt_int < 0:
            raise ValueError("HeartBtInt is zero (no heartbeats) or positive")
        if (self.username or self.password) and self.begin_string == "FIX.4.2":
            raise ValueError("the FIX 4.2 Logon has no Username or Password field (a counterparty may agree "
                             "RawData: not offered)")


@dataclass
class Output:
    """What one call to the session produced."""

    send: list[bytes] = field(default_factory=list)          # frames to write, in order
    messages: list[FixMessage] = field(default_factory=list)  # application messages received in sequence
    notes: list[str] = field(default_factory=list)           # worth journalling
    close: bool = False                                      # close the transport now
    rejected: list[FixMessage] = field(default_factory=list) # session Reject (3) messages received

    def extend(self, other: Output) -> None:
        self.send += other.send
        self.messages += other.messages
        self.notes += other.notes
        self.rejected += other.rejected
        self.close = self.close or other.close


class FixSession:
    """The initiator's side of a FIX session. States: ``down``, ``logon_sent``, ``active``,
    ``logout_sent``, ``closed``."""

    def __init__(self, config: SessionConfig, store: MemoryStore | None = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = config
        self.store = store or MemoryStore()
        self.clock = clock
        self.state = "down"
        self.framer = Framer()
        self._last_sent = self._last_recv = 0.0
        self._test_id: str | None = None
        self._test_at = 0.0
        self._test_n = 0
        self._logon_at = 0.0
        self._logout_at = 0.0
        self._asked_from: int | None = None         # the ResendRequest in flight

    # -- numbers ---------------------------------------------------------------------------
    @property
    def next_in(self) -> int:
        return self.store.next_in

    @property
    def next_out(self) -> int:
        return self.store.next_out

    @property
    def slack(self) -> float:
        s = self.cfg.slack
        return max(1.0, 0.2 * self.cfg.heart_bt_int) if s is None else float(s)

    # -- building --------------------------------------------------------------------------
    def _frame(self, msg_type: str, body: Sequence[tuple[int, object]], *, seq: int | None = None,
               poss_dup: bool = False, orig_time: float | None = None, now: float | None = None) -> bytes:
        now = self.clock() if now is None else now
        head: list[tuple[int, object]] = [(35, msg_type), (49, self.cfg.sender), (56, self.cfg.target),
                                          (34, self.store.next_out if seq is None else seq)]
        if poss_dup:
            head.append((43, "Y"))
        head.append((52, utc_timestamp(now, self.cfg.millis)))
        if orig_time is not None:
            head.append((122, utc_timestamp(orig_time, self.cfg.millis)))
        return encode(self.cfg.begin_string, head + list(body))

    def _admin(self, out: Output, msg_type: str, body: Sequence[tuple[int, object]] = ()) -> None:
        out.send.append(self._frame(msg_type, body))
        self.store.next_out += 1
        self._last_sent = self.clock()
        self.store.save()

    # -- connection ------------------------------------------------------------------------
    def start(self) -> Output:
        """The Logon to send once the transport is open."""
        out = Output()
        self.framer = Framer()
        self._asked_from = None
        self._test_id = None
        if self.cfg.reset_on_logon:
            self.store.reset()
        body: list[tuple[int, object]] = [(98, 0), (108, self.cfg.heart_bt_int)]
        if self.cfg.reset_on_logon:
            body.append((141, "Y"))
        if self.cfg.username:
            body.append((553, self.cfg.username))
        if self.cfg.password:
            body.append((554, self.cfg.password))
        if self.cfg.begin_string == "FIXT.1.1":
            body.append((1137, APPL_VER_FIX50SP2))
        self._admin(out, "A", body)
        self.state = "logon_sent"
        self._logon_at = self.clock()
        self._last_recv = self.clock()
        return out

    def logout(self, text: str = "") -> Output:
        out = Output()
        if self.state in ("active", "logon_sent"):
            self._admin(out, "5", [(58, text)] if text else [])
            self.state = "logout_sent"
            self._logout_at = self.clock()
        return out

    def link_lost(self) -> None:
        """The transport is gone (a ``closed`` session, ended on purpose, stays closed)."""
        if self.state != "closed":
            self.state = "down"

    def send_application(self, msg_type: str, body: Sequence[tuple[int, object]]) -> tuple[bytes, int]:
        """One application message: ``(frame, MsgSeqNum)``. It is kept for a resend."""
        if self.state != "active":
            raise RuntimeError(f"the session is {self.state}: nothing is sent")
        now = self.clock()
        seq = self.store.next_out
        frame = self._frame(msg_type, body, now=now)
        self.store.sent[seq] = (msg_type, [(int(t), str(v)) for t, v in body], now)
        self.store.next_out += 1
        self._last_sent = now
        self.store.save()
        return frame, seq

    # -- timers ----------------------------------------------------------------------------
    def tick(self) -> Output:
        out = Output()
        now = self.clock()
        hb = self.cfg.heart_bt_int
        if self.state == "logon_sent" and now - self._logon_at > self.cfg.logon_timeout:
            out.notes.append(f"no Logon answer within {self.cfg.logon_timeout:g}s: connection dropped")
            self.state, out.close = "down", True
        elif self.state == "logout_sent" and now - self._logout_at > self.cfg.logout_wait:
            out.notes.append("no Logout confirmation: connection closed")
            self.state, out.close = "closed", True
        elif self.state == "active" and hb > 0:
            if self._test_id is not None:
                if now - self._test_at > hb + self.slack:
                    out.notes.append("no Heartbeat after the TestRequest: connection considered lost")
                    self.state, out.close = "down", True
            elif now - self._last_recv >= hb + self.slack:
                self._test_n += 1
                self._test_id = f"TEST{self._test_n}"
                self._test_at = now
                self._admin(out, "1", [(112, self._test_id)])
            if self.state == "active" and now - self._last_sent >= hb:
                self._admin(out, "0")
        return out

    # -- receiving -------------------------------------------------------------------------
    def receive(self, data: bytes) -> Output:
        out = Output()
        for raw in self.framer.feed(data):
            try:
                msg = decode(raw)
            except FixFormatError as exc:
                out.notes.append(f"message discarded ({exc.kind}): {exc}")      # a gap will ask for it again
                continue
            self._last_recv = self.clock()
            self._test_id = None
            out.extend(self._process(msg))
            if out.close or self.state in ("down", "closed"):
                break
        return out

    def _reject(self, out: Output, msg: FixMessage, reason: int, text: str, ref_tag: int | None = None) -> None:
        body: list[tuple[int, object]] = [(45, msg.seq)]
        if ref_tag is not None:
            body.append((371, ref_tag))
        body += [(372, msg.msg_type), (373, reason), (58, text)]
        self._admin(out, "3", body)

    def _ask_resend(self, out: Output) -> None:
        if self._asked_from == self.next_in:
            return
        self._asked_from = self.next_in
        self._admin(out, "2", [(7, self.next_in), (16, 0)])             # 0 stands for infinity

    def _process(self, msg: FixMessage) -> Output:
        out = Output()
        t = msg.msg_type
        if msg.get(8) != self.cfg.begin_string:
            out.notes.append(f"BeginString {msg.get(8)!r} is not {self.cfg.begin_string}: message discarded")
            return out
        if msg.get(49) != self.cfg.target or msg.get(56) != self.cfg.sender:
            self._reject(out, msg, 9, "CompID problem")
            if self.state == "logon_sent":
                out.close, self.state = True, "down"
            return out
        if self.state == "logon_sent":
            if t == "5":
                out.notes.append(f"Logon refused: Logout {msg.get(58) or ''}".strip())
                out.close, self.state = True, "down"
                return out
            if t != "A":
                out.notes.append(f"{t} received before the Logon answer: discarded")
                return out
            return self._on_logon(msg, out)
        if self.state in ("down", "closed"):
            return out
        seq = msg.seq
        if not seq:
            self._reject(out, msg, 1, "Required tag missing", 34)
            return out
        poss = msg.get(43) == "Y"
        reset = t == "4" and msg.get(123) != "Y"
        if reset:
            return self._on_reset(msg, out)
        if seq < self.next_in:
            if poss:
                out.notes.append(f"duplicate {t} {seq} ignored (expecting {self.next_in})")
                return out
            self._admin(out, "5", [(58, f"MsgSeqNum too low, expecting {self.next_in} but received {seq}")])
            out.notes.append(f"MsgSeqNum too low ({seq} < {self.next_in}) without PossDupFlag: session ended")
            out.close, self.state = True, "closed"
            return out
        if seq > self.next_in:
            return self._on_gap(msg, out)
        # in sequence
        self._asked_from = None if self._asked_from not in (None, seq) else self._asked_from
        if t == "A":
            out.notes.append("a second Logon in an active session: ignored")
            self.store.next_in += 1
        elif t == "0":
            self.store.next_in += 1
        elif t == "1":
            self.store.next_in += 1
            self._admin(out, "0", [(112, msg.get(112) or "")])
        elif t == "2":
            self.store.next_in += 1
            self._on_resend_request(msg, out)
        elif t == "3":
            self.store.next_in += 1
            out.rejected.append(msg)
        elif t == "4":
            self._on_gap_fill(msg, out)
        elif t == "5":
            self.store.next_in += 1
            self._on_logout(msg, out)
        else:
            self.store.next_in += 1
            out.messages.append(msg)
        self.store.save()
        return out

    # -- the cases -------------------------------------------------------------------------
    def _on_logon(self, msg: FixMessage, out: Output) -> Output:
        if msg.get(141) == "Y" and not self.cfg.reset_on_logon:
            self._admin(out, "5", [(58, "ResetSeqNumFlag was not asked for")])
            out.notes.append("the Logon answer resets the sequence numbers, which was not asked: refused")
            out.close, self.state = True, "closed"
            return out
        if msg.get(108) not in (None, str(self.cfg.heart_bt_int)):
            out.notes.append(f"the Logon answer says HeartBtInt {msg.get(108)}, not {self.cfg.heart_bt_int}: ours kept")
        self.state = "active"
        seq = msg.seq
        if seq == self.next_in:
            self.store.next_in += 1
        elif seq > self.next_in:
            out.notes.append(f"gap at Logon: expecting {self.next_in}, received {seq}")
            self._ask_resend(out)                    # the gap is filled by the counterparty; no advance
        else:
            if msg.get(43) != "Y":
                self._admin(out, "5", [(58, f"MsgSeqNum too low, expecting {self.next_in} but received {seq}")])
                out.notes.append("Logon with a MsgSeqNum too low: session ended")
                out.close, self.state = True, "closed"
        self.store.save()
        return out

    def _on_gap(self, msg: FixMessage, out: Output) -> Output:
        t = msg.msg_type
        if t == "5":                                  # ask for what is missing, then confirm; do not hang up
            self._ask_resend(out)
            self._admin(out, "5", [])
            self.state, self._logout_at = "logout_sent", self.clock()
        elif t == "2":                                # resend first, then ask for our own gap
            self._on_resend_request(msg, out)
            self._ask_resend(out)
        else:                                         # 4 (gap fill), 0, 1, 3 and every application message
            out.notes.append(f"gap: expecting {self.next_in}, received {msg.seq} ({t}): resend requested")
            self._ask_resend(out)
        return out

    def _on_reset(self, msg: FixMessage, out: Output) -> Output:
        try:
            new = int(msg.get(36) or "")
        except ValueError:
            self._reject(out, msg, 1, "Required tag missing", 36)
            return out
        if new <= self.next_in:
            self._reject(out, msg, 5, "Value is incorrect (out of range) for this tag", 36)
            out.notes.append(f"SequenceReset to {new} would not raise {self.next_in}: rejected")
            return out
        out.notes.append(f"SequenceReset (reset): next expected {self.next_in} -> {new}")
        self.store.next_in = new
        self._asked_from = None
        self.store.save()
        return out

    def _on_gap_fill(self, msg: FixMessage, out: Output) -> None:
        try:
            new = int(msg.get(36) or "")
        except ValueError:
            self._reject(out, msg, 1, "Required tag missing", 36)
            return
        if new <= msg.seq:
            self._reject(out, msg, 5, "Value is incorrect (out of range) for this tag", 36)
            out.notes.append(f"GapFill to {new} from {msg.seq}: rejected")
            return
        self.store.next_in = new
        self._asked_from = None

    def _on_logout(self, msg: FixMessage, out: Output) -> None:
        if self.state == "logout_sent":
            out.close, self.state = True, "closed"
            return
        self._admin(out, "5", [])                    # the confirmation; the initiator hangs up
        self.state, self._logout_at = "logout_sent", self.clock()
        out.notes.append(f"Logout received{': ' + msg.get(58) if msg.get(58) else ''}")

    def _on_resend_request(self, msg: FixMessage, out: Output) -> None:
        try:
            begin, end = int(msg.get(7) or ""), int(msg.get(16) or "")
        except ValueError:
            self._reject(out, msg, 1, "Required tag missing", 7)
            return
        last = self.next_out - 1
        end = last if end == 0 or end > last else end
        if begin < 1 or begin > end:
            out.notes.append(f"ResendRequest {begin}-{end}: nothing to resend")
            return
        now = self.clock()
        gap_from: int | None = None
        for seq in range(begin, end + 1):
            kept = self.store.sent.get(seq)
            if kept is not None and (now - kept[2] > self.cfg.resend_max_age or kept[0] in self.cfg.no_resend):
                kept = None
            if kept is None:
                gap_from = seq if gap_from is None else gap_from      # administrative or aged: skipped
                continue
            if gap_from is not None:
                out.send.append(self._gap_fill(gap_from, seq, now))
                gap_from = None
            out.send.append(self._frame(kept[0], kept[1], seq=seq, poss_dup=True, orig_time=kept[2], now=now))
        if gap_from is not None:
            out.send.append(self._gap_fill(gap_from, end + 1, now))
        self._last_sent = now

    def _gap_fill(self, frm: int, to: int, now: float) -> bytes:
        return self._frame("4", [(123, "Y"), (36, to)], seq=frm, poss_dup=True, orig_time=now, now=now)


__all__ = [
    "APPL_VER_FIX50SP2",
    "VERSIONS",
    "FileStore",
    "FixFormatError",
    "FixMessage",
    "FixSession",
    "FixTransport",
    "Framer",
    "MemoryStore",
    "Output",
    "SessionConfig",
    "checksum",
    "decode",
    "encode",
    "parse_utc_timestamp",
    "utc_timestamp",
]
