"""The FIX encoding and the session layer (tradewind.live.fixwire), without a network.

The exchanges below are written by hand from the specification pages read on 2026-12-15
(``CLEANROOM.md``): the header and trailer, the session messages, the FIXT 1.1 "Session
Protocol" section (sequence numbers, resend, gap fill, logout) and Appendix B (the checksum).
``wire`` builds a message **independently** of ``encode`` (plain string arithmetic), so the
two check each other.
"""

from __future__ import annotations

import pytest

from tradewind.live.fixwire import (
    SOH,
    FileStore,
    FixFormatError,
    FixSession,
    Framer,
    MemoryStore,
    Output,
    SessionConfig,
    checksum,
    decode,
    encode,
    parse_utc_timestamp,
    utc_timestamp,
)

T0 = 1_797_330_000.0                       # 2026-12-15 10:20:00 UTC


def wire(begin, pairs, tweak=None):
    """A message from ``tag=value`` pairs, the body length and checksum counted the plain way."""
    body = "".join(f"{t}={v}\x01" for t, v in pairs)
    head = f"8={begin}\x019={len(body)}\x01"
    s = head + body
    if tweak == "length":
        s = f"8={begin}\x019={len(body) + 1}\x01" + body
    cks = sum(s.encode()) % 256
    if tweak == "checksum":
        cks = (cks + 1) % 256
    return (s + f"10={cks:03d}\x01").encode()


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


# ------------------------------------------------------------------------------------------- #
# Encoding                                                                                    #
# ------------------------------------------------------------------------------------------- #
class TestEncoding:
    def test_checksum_is_the_byte_sum_modulo_256(self):
        assert checksum(b"") == 0
        assert checksum(bytes([200, 100])) == 44            # 300 mod 256
        assert checksum(b"8=FIX.4.4\x01") == sum(b"8=FIX.4.4\x01") % 256

    def test_a_frozen_heartbeat(self):
        raw = b"8=FIX.4.4\x019=41\x0135=0\x0149=A\x0156=B\x0134=1\x0152=20261215-10:00:00\x0110=122\x01"
        assert encode("FIX.4.4", [(35, "0"), (49, "A"), (56, "B"), (34, 1), (52, "20261215-10:00:00")]) == raw
        m = decode(raw)
        assert (m.msg_type, m.seq, m.get(49)) == ("0", 1, "A")

    @pytest.mark.parametrize("begin", ["FIX.4.2", "FIX.4.4", "FIXT.1.1"])
    def test_encode_agrees_with_the_independent_builder(self, begin):
        pairs = [(35, "D"), (49, "TW"), (56, "BRK"), (34, 7), (52, "20261215-10:20:00"), (11, "abc"), (55, "AAPL"),
                 (54, "1"), (38, "100"), (40, "2"), (44, "190.5")]
        assert encode(begin, pairs) == wire(begin, [(t, v) for t, v in pairs])

    def test_body_length_counts_from_after_field_9_to_the_end_of_the_last_body_field(self):
        raw = encode("FIX.4.4", [(35, "0"), (34, 1)])
        body = raw.split(SOH, 2)[2]                        # what follows "9=n|"
        assert int(raw.split(SOH)[1][2:]) == len(body) - len(b"10=000\x01")

    def test_decode_round_trip_keeps_order_and_repeated_tags(self):
        raw = encode("FIX.4.4", [(35, "A"), (384, 2), (372, "D"), (372, "8")])
        assert decode(raw).all(372) == ["D", "8"] and [t for t, _ in decode(raw).fields][:4] == [8, 9, 35, 384]

    @pytest.mark.parametrize("tweak, kind", [("length", "bodylength"), ("checksum", "checksum")])
    def test_a_wrong_length_or_checksum_is_refused(self, tweak, kind):
        with pytest.raises(FixFormatError) as e:
            decode(wire("FIX.4.4", [(35, "0"), (34, 1)], tweak))
        assert e.value.kind == kind

    def test_malformed_messages_are_refused(self):
        good = encode("FIX.4.4", [(35, "0"), (34, 1)])
        for bad in (good[:-1], good.replace(b"35=0", b"35"), b"9=5\x018=FIX.4.4\x0135=0\x0110=000\x01",
                    wire("FIX.4.4", [(34, 1), (35, "0")])):
            with pytest.raises(FixFormatError):
                decode(bad)

    def test_the_encoder_refuses_what_cannot_be_encoded(self):
        with pytest.raises(ValueError):
            encode("FIX.4.4", [(35, "0"), (58, "a\x01b")])
        with pytest.raises(ValueError):
            encode("FIX.4.4", [(35, "0"), (58, "café")])
        with pytest.raises(ValueError):
            encode("FIX.4.4", [(49, "A")])                  # MsgType first
        with pytest.raises(ValueError):
            encode("FIX.4.4", [(35, "0"), (10, "000")])

    def test_repr_hides_a_password(self):
        m = decode(encode("FIX.4.4", [(35, "A"), (553, "me"), (554, "hunter2")]))
        assert "hunter2" not in repr(m) and "553=me" in repr(m)

    def test_utc_timestamps(self):
        assert utc_timestamp(T0) == "20261215-10:20:00"
        assert utc_timestamp(T0 + 0.25, millis=True) == "20261215-10:20:00.250"
        assert parse_utc_timestamp("20261215-10:20:00") == T0
        assert parse_utc_timestamp("20261215-10:20:00.250") == T0 + 0.25
        assert parse_utc_timestamp("garbage") == 0.0


class TestSpecSamples:
    """The sample messages printed on the OnixS FIX 4.4 pages (read 2026-12-15), SOH shown as ^."""

    @pytest.mark.parametrize("sample, kind", [
        (("8=FIX.4.4^9=102^35=A^49=BuySide^56=SellSide^34=1^52=20190605-11:40:30.392^98=0^108=30^141=Y"
          "^553=Username^554=Password^10=104"), "A"),
        ("8=FIX.4.4^9=67^35=2^49=BuySide^56=SellSide^34=4^52=20190605-17:33:31.493^7=2^16=0^10=045", "2"),
        (("8=FIX.4.4^9=100^35=4^49=SellSide^56=BuySide^34=2^43=Y^52=20190605-17:33:31.494"
          "^122=20190605-17:33:31.494^123=Y^36=4^10=232"), "4"),
    ])
    def test_the_documented_samples_decode(self, sample, kind):
        m = decode(sample.replace("^", "\x01").encode() + b"\x01")
        assert m.msg_type == kind

    def test_a_price_has_no_exponent(self):
        from tradewind.live.fix import _qty
        assert _qty(0.00001) == "0.00001" and _qty(1e12) == "1000000000000" and _qty(190.50) == "190.5"
        with pytest.raises(ValueError):
            _qty(float("nan"))

    def test_the_config_repr_hides_the_password(self):
        assert "hunter2" not in repr(SessionConfig("FIX.4.4", "A", "B", password="hunter2", username="me"))


class TestFramer:
    def test_pieces_and_bundles(self):
        a = encode("FIX.4.4", [(35, "0"), (34, 1)])
        b = encode("FIX.4.4", [(35, "1"), (34, 2), (112, "T")])
        f, got = Framer(), []
        stream = a + b + a
        for i in range(0, len(stream), 5):
            got += f.feed(stream[i:i + 5])
        assert got == [a, b, a] and f.dropped == 0 and f.buffer == b""

    def test_garbage_between_messages_is_dropped_and_counted(self):
        a = encode("FIX.4.4", [(35, "0"), (34, 1)])
        f = Framer()
        got = f.feed(b"junk\x01" + a + b"\r\n" + a)
        assert got == [a, a] and f.dropped > 0

    def test_a_message_with_a_lying_length_does_not_stall_the_stream(self):
        bad = wire("FIX.4.4", [(35, "0"), (34, 1)], "length")
        a = encode("FIX.4.4", [(35, "0"), (34, 2)])
        got = Framer().feed(bad + a)
        assert a in got                                    # resynchronised on the next 8=


# ------------------------------------------------------------------------------------------- #
# The session                                                                                 #
# ------------------------------------------------------------------------------------------- #
def make(begin="FIX.4.4", clock=None, **cfg):
    clock = clock or Clock()
    s = FixSession(SessionConfig(begin, "TW", "BRK", cfg.pop("heart_bt_int", 30), **cfg), MemoryStore(), clock)
    return s, clock


def from_broker(session, begin, msg_type, seq, body=(), clock=None, **header):
    """A frame the counterparty would send (header written by hand)."""
    pairs = [(35, msg_type), (49, "BRK"), (56, "TW"), (34, seq)]
    if header.get("poss"):
        pairs.append((43, "Y"))
    pairs.append((52, utc_timestamp(clock() if clock else T0)))
    if header.get("orig"):
        pairs.append((122, header["orig"]))
    return wire(begin, pairs + list(body))


def decoded(out):
    return [decode(f) for f in out.send]


def logged_on(begin="FIX.4.4", **kw):
    s, clock = make(begin, **kw)
    s.start()
    s.receive(from_broker(s, begin, "A", 1, [(98, 0), (108, s.cfg.heart_bt_int)], clock))
    assert s.state == "active"
    return s, clock


class TestLogon:
    def test_logon_fields_4_4(self):
        s, _ = make(username="u", password="p", reset_on_logon=True)
        (m,) = decoded(s.start())
        assert [(t, v) for t, v in m.fields if t in (35, 49, 56, 34, 98, 108, 141, 553, 554)] == [
            (35, "A"), (49, "TW"), (56, "BRK"), (34, "1"), (98, "0"), (108, "30"), (141, "Y"), (553, "u"),
            (554, "p")]
        assert m.get(52) == "20261215-10:20:00" and s.state == "logon_sent"

    def test_fixt_logon_carries_the_default_application_version(self):
        s, _ = make("FIXT.1.1")
        (m,) = decoded(s.start())
        assert m.get(8) == "FIXT.1.1" and m.get(1137) == "9"
        assert decoded(s.start())[0].get(1137) == "9"

    def test_the_4_2_logon_has_no_credentials_and_no_default_version(self):
        s, _ = make("FIX.4.2")
        (m,) = decoded(s.start())
        assert m.get(553) is None and m.get(554) is None and m.get(1137) is None and m.get(98) == "0"
        with pytest.raises(ValueError):
            SessionConfig("FIX.4.2", "TW", "BRK", password="x")

    def test_config_is_checked(self):
        for kw in ({"begin_string": "FIX.5.0"}, {"sender": ""}, {"heart_bt_int": -1}):
            args = {"begin_string": "FIX.4.4", "sender": "A", "target": "B", **kw}
            with pytest.raises(ValueError):
                SessionConfig(**args)

    def test_the_answer_activates_the_session_and_advances_the_numbers(self):
        s, _ = logged_on()
        assert (s.state, s.next_in, s.next_out) == ("active", 2, 2)

    def test_a_logon_answer_with_a_gap_asks_for_a_resend_without_advancing(self):
        s, clock = make()
        s.start()
        out = s.receive(from_broker(s, "FIX.4.4", "A", 5, [(98, 0), (108, 30)], clock))
        (r,) = decoded(out)
        assert (r.msg_type, r.get(7), r.get(16)) == ("2", "1", "0") and s.state == "active" and s.next_in == 1

    def test_a_logout_instead_of_a_logon_ends_the_attempt(self):
        s, clock = make()
        s.start()
        out = s.receive(from_broker(s, "FIX.4.4", "5", 1, [(58, "bad password")], clock))
        assert out.close and s.state == "down" and "bad password" in out.notes[0]

    def test_an_unrequested_reset_flag_is_refused(self):
        s, clock = make()
        s.start()
        out = s.receive(from_broker(s, "FIX.4.4", "A", 1, [(98, 0), (108, 30), (141, "Y")], clock))
        assert out.close and decoded(out)[0].msg_type == "5"

    def test_reset_on_logon_restarts_the_numbers(self):
        s, clock = make(reset_on_logon=True)
        s.store.next_in, s.store.next_out = 40, 50
        (m,) = decoded(s.start())
        assert m.seq == 1
        s.receive(from_broker(s, "FIX.4.4", "A", 1, [(98, 0), (108, 30), (141, "Y")], clock))
        assert (s.state, s.next_in) == ("active", 2)

    def test_no_answer_to_the_logon_drops_the_connection(self):
        s, clock = make(logon_timeout=10.0)
        s.start()
        clock.t += 11
        out = s.tick()
        assert out.close and s.state == "down"

    def test_a_wrong_compid_is_rejected(self):
        s, _clock = logged_on()
        bad = wire("FIX.4.4", [(35, "0"), (49, "OTHER"), (56, "TW"), (34, 2), (52, "20261215-10:20:00")])
        out = s.receive(bad)
        (r,) = decoded(out)
        assert r.msg_type == "3" and r.get(373) == "9" and r.get(45) == "2" and s.next_in == 2


class TestHeartbeats:
    def test_a_heartbeat_after_heart_bt_int_of_silence_on_our_side(self):
        s, clock = logged_on(heart_bt_int=30)
        clock.t += 29
        assert s.tick().send == []
        clock.t += 1
        (h,) = decoded(s.tick())
        assert h.msg_type == "0" and h.get(112) is None and h.seq == 2

    def test_no_heartbeat_at_all_when_the_interval_is_zero(self):
        s, clock = logged_on(heart_bt_int=0)
        clock.t += 10_000
        assert s.tick().send == [] and s.state == "active"

    def test_a_test_request_after_the_interval_plus_the_slack_without_data(self):
        s, clock = logged_on(heart_bt_int=30, slack=2.0)
        clock.t += 31
        assert [m.msg_type for m in decoded(s.tick())] == ["0"]    # our heartbeat; nothing received for 31 s only
        clock.t += 1.5
        out = s.tick()
        (t,) = decoded(out)
        assert t.msg_type == "1" and t.get(112)

    def test_the_heartbeat_answers_a_test_request_with_its_id(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "1", 2, [(112, "ping-7")], clock))
        (h,) = decoded(out)
        assert h.msg_type == "0" and h.get(112) == "ping-7" and s.next_in == 3

    def test_an_unanswered_test_request_means_the_link_is_lost(self):
        s, clock = logged_on(heart_bt_int=30, slack=2.0)
        clock.t += 33
        s.tick()
        assert s._test_id is not None
        clock.t += 33
        out = s.tick()
        assert out.close and s.state == "down" and "lost" in out.notes[0]

    def test_any_data_clears_the_test_request(self):
        s, clock = logged_on(heart_bt_int=30, slack=2.0)
        clock.t += 33
        s.tick()
        s.receive(from_broker(s, "FIX.4.4", "0", 2, [(112, s._test_id)], clock))
        assert s._test_id is None
        clock.t += 33
        assert not s.tick().close


class TestSequenceNumbers:
    def test_a_gap_asks_for_everything_after_the_last_good_one_to_infinity(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "8", 5, [(11, "x")], clock))
        (r,) = decoded(out)
        assert (r.msg_type, r.get(7), r.get(16)) == ("2", "2", "0") and out.messages == [] and s.next_in == 2

    def test_the_resend_is_asked_once_while_it_is_pending(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "8", 5, clock=clock))
        out = s.receive(from_broker(s, "FIX.4.4", "8", 6, clock=clock))
        assert out.send == [] and s.next_in == 2

    def test_the_resent_messages_are_delivered_in_order_with_possdup(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "8", 4, [(11, "late")], clock))
        out = s.receive(from_broker(s, "FIX.4.4", "8", 2, [(11, "a")], clock, poss=True, orig="20261215-10:19:00")
                        + from_broker(s, "FIX.4.4", "8", 3, [(11, "b")], clock, poss=True, orig="20261215-10:19:00")
                        + from_broker(s, "FIX.4.4", "8", 4, [(11, "late")], clock, poss=True, orig="20261215-10:19:00"))
        assert [m.get(11) for m in out.messages] == ["a", "b", "late"] and s.next_in == 5

    def test_too_low_without_possdup_ends_the_session_after_a_logout(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "0", 2, clock=clock))
        out = s.receive(from_broker(s, "FIX.4.4", "8", 2, [(11, "again")], clock))
        (lo,) = decoded(out)
        assert lo.msg_type == "5" and "too low" in lo.get(58) and out.close and s.state == "closed"
        assert out.messages == []

    def test_too_low_with_possdup_is_a_duplicate_and_ignored(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "0", 2, clock=clock))
        out = s.receive(from_broker(s, "FIX.4.4", "8", 2, [(11, "again")], clock, poss=True))
        assert out.messages == [] and not out.close and s.state == "active" and s.next_in == 3

    def test_a_gap_fill_moves_the_expected_number(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "4", 2, [(123, "Y"), (36, 9)], clock, poss=True))
        assert out.send == [] and s.next_in == 9

    def test_a_gap_fill_out_of_sequence_asks_for_a_resend(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "4", 6, [(123, "Y"), (36, 9)], clock, poss=True))
        assert [m.msg_type for m in decoded(out)] == ["2"] and s.next_in == 2

    def test_a_gap_fill_that_would_lower_the_number_is_rejected(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "0", 2, clock=clock))
        out = s.receive(from_broker(s, "FIX.4.4", "4", 3, [(123, "Y"), (36, 3)], clock, poss=True))
        (r,) = decoded(out)
        assert r.msg_type == "3" and r.get(371) == "36" and r.get(373) == "5" and s.next_in == 3

    def test_a_duplicate_gap_fill_below_the_expected_number_is_discarded(self):
        s, clock = logged_on()
        s.receive(from_broker(s, "FIX.4.4", "4", 2, [(123, "Y"), (36, 9)], clock, poss=True))
        out = s.receive(from_broker(s, "FIX.4.4", "4", 2, [(123, "Y"), (36, 5)], clock, poss=True))
        assert out.send == [] and s.next_in == 9

    def test_a_reset_ignores_the_header_number_and_can_only_raise(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "4", 99, [(36, 20)], clock))
        assert out.send == [] and s.next_in == 20
        out = s.receive(from_broker(s, "FIX.4.4", "4", 1, [(36, 10)], clock))
        assert decoded(out)[0].msg_type == "3" and s.next_in == 20

    def test_a_message_without_a_sequence_number_is_rejected(self):
        s, _clock = logged_on()
        raw = wire("FIX.4.4", [(35, "0"), (49, "BRK"), (56, "TW"), (52, "20261215-10:20:00")])
        out = s.receive(raw)
        assert decoded(out)[0].msg_type == "3" and decoded(out)[0].get(371) == "34"

    def test_a_session_reject_is_handed_up(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "3", 2, [(45, 4), (373, 5), (58, "bad value")], clock))
        assert [m.get(58) for m in out.rejected] == ["bad value"] and s.next_in == 3

    def test_a_damaged_message_is_discarded_and_the_next_one_reveals_the_gap(self):
        s, clock = logged_on()
        damaged = from_broker(s, "FIX.4.4", "8", 2, [(11, "x")], clock).replace(b"11=x", b"11=y")
        out = s.receive(damaged)
        assert out.messages == [] and "checksum" in out.notes[0] and s.next_in == 2
        out = s.receive(from_broker(s, "FIX.4.4", "0", 3, clock=clock))
        assert decoded(out)[0].msg_type == "2" and decoded(out)[0].get(7) == "2"

    def test_another_begin_string_is_discarded(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.2", "8", 2, [(11, "x")], clock))
        assert out.messages == [] and "BeginString" in out.notes[0] and s.next_in == 2


class TestResend:
    def test_application_messages_are_resent_with_possdup_and_the_original_time(self):
        s, clock = logged_on()
        s.send_application("D", [(11, "o1"), (55, "AAPL")])       # seq 2
        clock.t += 10
        s.send_application("D", [(11, "o2"), (55, "AAPL")])       # seq 3
        clock.t += 5
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 2), (16, 0)], clock))
        r = decoded(out)
        assert [(m.msg_type, m.seq, m.get(43), m.get(11)) for m in r] == [("D", 2, "Y", "o1"), ("D", 3, "Y", "o2")]
        assert r[0].get(122) == "20261215-10:20:00" and r[1].get(122) == "20261215-10:20:10"
        assert r[0].get(52) == "20261215-10:20:15" and s.next_out == 4

    def test_gap_fill_replaces_administrative_runs(self):
        s, clock = logged_on()                                      # seq 1 Logon
        for _ in range(3):                                          # 2, 3, 4: heartbeats
            clock.t += 31
            s.tick()
        s.send_application("D", [(11, "o1"), (55, "AAPL")])         # 5: application
        clock.t += 1
        s.send_application("D", [(11, "o2"), (55, "AAPL")])         # 6
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 1), (16, 6)], clock))
        r = decoded(out)
        assert [(m.msg_type, m.seq) for m in r] == [("4", 1), ("D", 5), ("D", 6)]
        gf = r[0]
        assert (gf.seq, gf.get(36), gf.get(123), gf.get(43)) == (1, "5", "Y", "Y")

    def test_seven_consecutive_administrative_messages_become_one_gap_fill_from_the_first_to_last_plus_one(self):
        s, clock = logged_on()
        s.store.next_out = 9
        for _ in range(7):                                          # seq 9..15 are Heartbeats
            s._admin(Output(), "0")
        assert s.next_out == 16
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 9), (16, 15)], clock))
        (g,) = decoded(out)
        assert (g.msg_type, g.seq, g.get(36), g.get(123), g.get(43)) == ("4", 9, "16", "Y", "Y")

    def test_a_single_message_range(self):
        s, clock = logged_on()
        s.send_application("D", [(11, "o1"), (55, "AAPL")])        # 2
        s.send_application("D", [(11, "o2"), (55, "AAPL")])        # 3
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 3), (16, 3)], clock))
        assert [(m.seq, m.get(11)) for m in decoded(out)] == [(3, "o2")]

    def test_an_aged_application_message_is_gap_filled_not_resent(self):
        s, clock = logged_on(resend_max_age=60.0)
        s.send_application("D", [(11, "old"), (55, "AAPL")])       # 2
        clock.t += 61
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 2), (16, 0)], clock))
        (g,) = decoded(out)
        assert (g.msg_type, g.seq, g.get(36)) == ("4", 2, "3")

    def test_message_types_listed_in_no_resend_are_gap_filled(self):
        s, clock = logged_on(no_resend=frozenset({"D"}))
        s.send_application("D", [(11, "o1"), (55, "AAPL")])        # 2
        s.send_application("F", [(41, "o1"), (11, "x1")])          # 3
        out = s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 2), (16, 0)], clock))
        r = decoded(out)
        assert [(m.msg_type, m.seq, m.get(36)) for m in r] == [("4", 2, "3"), ("F", 3, None)]

    def test_a_resend_request_in_a_gap_is_served_before_our_own_request(self):
        s, clock = logged_on()
        s.send_application("D", [(11, "o1"), (55, "AAPL")])        # 2
        out = s.receive(from_broker(s, "FIX.4.4", "2", 5, [(7, 2), (16, 0)], clock))
        assert [m.msg_type for m in decoded(out)] == ["D", "2"]

    def test_resend_does_not_consume_sequence_numbers(self):
        s, clock = logged_on()
        s.send_application("D", [(11, "o1"), (55, "AAPL")])
        before = s.next_out
        s.receive(from_broker(s, "FIX.4.4", "2", 2, [(7, 1), (16, 0)], clock))
        assert s.next_out == before


class TestLogout:
    def test_our_logout_waits_for_the_confirmation_then_closes(self):
        s, clock = logged_on()
        (lo,) = decoded(s.logout("bye"))
        assert lo.msg_type == "5" and lo.get(58) == "bye" and s.state == "logout_sent"
        out = s.receive(from_broker(s, "FIX.4.4", "5", 2, clock=clock))
        assert out.close and s.state == "closed"

    def test_no_confirmation_closes_after_the_wait(self):
        s, clock = logged_on(logout_wait=5.0)
        s.logout()
        clock.t += 6
        assert s.tick().close and s.state == "closed"

    def test_their_logout_is_confirmed_and_we_do_not_hang_up_ourselves(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "5", 2, [(58, "end of day")], clock))
        assert [m.msg_type for m in decoded(out)] == ["5"] and not out.close and s.state == "logout_sent"

    def test_their_logout_with_a_gap_asks_for_a_resend_first_and_still_confirms(self):
        s, clock = logged_on()
        out = s.receive(from_broker(s, "FIX.4.4", "5", 6, clock=clock))
        assert [m.msg_type for m in decoded(out)] == ["2", "5"] and not out.close

    def test_nothing_is_sent_when_not_active(self):
        s, _ = make()
        with pytest.raises(RuntimeError):
            s.send_application("D", [(11, "x")])


class TestStore:
    def test_numbers_and_sent_messages_survive_a_restart_and_hold_no_password(self, tmp_path):
        path = str(tmp_path / "fix.json")
        s, clock = make(username="u", password="hunter2")
        s.store = FileStore(path)
        s.start()
        s.receive(from_broker(s, "FIX.4.4", "A", 1, [(98, 0), (108, 30)], clock))
        s.send_application("D", [(11, "o1"), (55, "AAPL")])
        with open(path, encoding="utf-8") as fh:
            assert "hunter2" not in fh.read()
        again = FileStore(path)
        assert (again.next_in, again.next_out) == (2, 3)
        assert again.sent[2][0] == "D" and (11, "o1") in again.sent[2][1]
