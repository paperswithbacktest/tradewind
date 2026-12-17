"""The shared REST toolkit (tradewind.live.rest), on fake transports: secrets, the three
authentications, retries and rate limits, the paper-by-default guard."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import pickle

import pytest

from tradewind.live.adapter import AdapterError
from tradewind.live.guards import RateLimiter
from tradewind.live.rest import (
    HeaderAuth,
    HmacAuth,
    HttpResponse,
    ModeGuard,
    OAuth2Auth,
    RestClient,
    RestError,
    SecretSet,
)


class Script:
    """A transport that plays the answers it is given, in order, and records the requests."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.seen: list[tuple[str, str, dict, bytes | None]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.seen.append((method, url, dict(headers), body))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def client(script, auth=None, **kw):
    slept: list[float] = []
    c = RestClient("https://api.example.test", auth, transport=script, sleep=slept.append, **kw)
    c.slept = slept                                           # type: ignore[attr-defined]
    return c


def ok(data=None, status=200, headers=None):
    return HttpResponse(status, "" if data is None else json.dumps(data), headers or {})


class TestSecretSet:
    def test_redacted_scrubbed_and_not_pickled(self):
        s = SecretSet(key="KEY123", secret="SECRET456")
        assert "KEY123" not in repr(s) and "SECRET456" not in str(s)
        assert s.scrub("a KEY123 b SECRET456") == "a *** b ***"
        with pytest.raises(TypeError):
            pickle.dumps(s)
        with pytest.raises(AttributeError):
            s.x = 1

    def test_from_env_names_what_is_missing_not_values(self):
        with pytest.raises(AdapterError) as err:
            SecretSet.from_env({"k": "A_KEY", "s": "A_SECRET"}, {"A_KEY": "v"})
        assert "A_SECRET" in str(err.value) and "A_KEY" not in str(err.value)


class TestClient:
    def test_header_auth_and_json(self):
        s = Script(ok({"a": 1}))
        c = client(s, HeaderAuth(SecretSet(key="K", secret="S"), {"X-Key": "key", "X-Secret": "secret"}))
        assert c.get("/v1/x", {"q": True, "none": None}) == {"a": 1}
        _method, url, headers, _ = s.seen[0]
        assert url == "https://api.example.test/v1/x?q=true" and headers["X-Key"] == "K"

    def test_429_waits_retry_after_even_for_an_order(self):
        s = Script(ok(status=429, headers={"Retry-After": "7"}), ok({"id": 1}))
        c = client(s)
        assert c.post("/orders", {"a": 1}) == {"id": 1}
        assert c.slept == [7.0] and len(s.seen) == 2

    def test_wait_is_capped(self):
        s = Script(ok(status=429, headers={"Retry-After": "9999"}), ok({}))
        c = client(s, max_wait=30.0)
        c.get("/x")
        assert c.slept == [30.0]

    def test_a_read_survives_a_500_and_a_network_error(self):
        s = Script(ok(status=500), OSError("reset"), ok({"ok": True}))
        c = client(s, backoff=(1.0, 2.0))
        assert c.get("/x") == {"ok": True} and c.slept == [1.0, 2.0]

    def test_an_order_is_not_retried_on_500_or_network_error(self):
        for first in (ok(status=500), OSError("reset")):
            s = Script(first, ok({"id": 1}))
            c = client(s)
            with pytest.raises(RestError):
                c.post("/orders", {})
            assert len(s.seen) == 1

    def test_gives_up_after_the_retries(self):
        s = Script(*[ok(status=429)] * 4)
        with pytest.raises(RestError) as err:
            client(s, retries=3).get("/x")
        assert err.value.status == 429 and len(s.seen) == 4

    def test_error_carries_the_brokers_code_and_scrubbed_text(self):
        body = {"code": 42, "message": "bad key K1"}
        c = client(Script(ok(body, status=422)), HeaderAuth(SecretSet(key="K1"), {"X": "key"}))
        with pytest.raises(RestError) as err:
            c.post("/o", {})
        assert err.value.code == 42 and "K1" not in str(err.value) and "K1" not in err.value.body

    def test_logging_has_no_header_nor_body(self, caplog):
        caplog.set_level(logging.DEBUG, logger="tradewind.live.rest")
        c = client(Script(ok({"v": "BODY-SECRET"})), HeaderAuth(SecretSet(key="K1"), {"X": "key"}))
        c.post("/o", {"s": "BODY-SECRET"})
        assert "/o" in caplog.text and "K1" not in caplog.text and "BODY-SECRET" not in caplog.text

    def test_rate_limiter_is_used(self):
        clock = [0.0]
        waits: list[float] = []

        def sleep(w):
            waits.append(w)
            clock[0] += w

        lim = RateLimiter(2, 10.0, now=lambda: clock[0], sleep=sleep)
        c = RestClient("https://x.test", None, transport=Script(*[ok({})] * 3), limiter=lim)
        for _ in range(3):
            c.get("/x")
        assert waits == [10.0]

    def test_not_json_is_an_error(self):
        with pytest.raises(RestError):
            client(Script(HttpResponse(200, "<html>"))).get("/x")

    def test_tuple_transports_are_accepted(self):
        c = RestClient("https://x.test", None, transport=lambda *a: (200, '{"z": 1}'))
        assert c.get("/x") == {"z": 1}


class TestHmac:
    def test_signature_from_the_request(self):
        def signer(req, secrets, now):
            msg = f"{int(now)}{req.method}{req.path}{req.query}".encode() + (req.body or b"")
            return {"X-Time": str(int(now)), "X-Sign": hmac.new(secrets.get("secret").encode(), msg,
                                                                hashlib.sha256).hexdigest()}

        s = Script(ok({}))
        c = RestClient("https://x.test", HmacAuth(SecretSet(secret="sh"), signer), transport=s, clock=lambda: 1000.0)
        c.post("/o", {"a": 1})
        _, _, h, body = s.seen[0]
        expect = hmac.new(b"sh", b"1000POST/o" + body, hashlib.sha256).hexdigest()
        assert h["X-Sign"] == expect and h["X-Time"] == "1000"


class TestOAuth2:
    def make(self, *answers, **kw):
        secrets = SecretSet(client_id="cid", client_secret="csec", refresh_token="rt1")
        script = Script(*answers)
        now = [1000.0]
        auth = OAuth2Auth(secrets, "https://auth.example.test/token", **kw)
        c = RestClient("https://api.example.test", auth, transport=script, clock=lambda: now[0])
        return c, script, secrets, now

    def test_token_is_fetched_then_reused_then_renewed_before_expiry(self):
        tok = lambda n: ok({"access_token": f"AT{n}", "expires_in": 900})
        c, s, _secrets, now = self.make(tok(1), ok({"r": 1}), ok({"r": 2}), tok(2), ok({"r": 3}))
        c.get("/a")
        c.get("/b")
        assert len(s.seen) == 3 and s.seen[1][2]["Authorization"] == "Bearer AT1"
        now[0] += 900 - 30                                   # inside the 60 s margin
        c.get("/c")
        assert s.seen[3][1] == "https://auth.example.test/token" and s.seen[4][2]["Authorization"] == "Bearer AT2"
        form = s.seen[0][3].decode()
        assert "grant_type=refresh_token" in form and "refresh_token=rt1" in form

    def test_a_401_refreshes_once_then_retries_the_call(self):
        c, s, _secrets, _now = self.make(ok({"access_token": "AT1", "expires_in": 900}), ok(status=401),
                                       ok({"access_token": "AT2", "expires_in": 900}), ok({"done": 1}))
        assert c.get("/a") == {"done": 1}
        assert s.seen[-1][2]["Authorization"] == "Bearer AT2"

    def test_rotated_refresh_token_is_kept_and_handed_over(self):
        seen = []
        c, _s, secrets, _now = self.make(ok({"access_token": "AT", "expires_in": 900, "refresh_token": "rt2"}),
                                         ok({}), on_rotate=seen.append)
        c.get("/a")
        assert secrets.get("refresh_token") == "rt2" and seen == ["rt2"]

    def test_refused_refresh_is_an_error_without_tokens(self):
        c, _s, _secrets, _now = self.make(ok({"error": "invalid_grant rt1"}, status=400))
        with pytest.raises(RestError) as err:
            c.get("/a")
        assert "rt1" not in str(err.value) and "rt1" not in err.value.body

    def test_a_token_that_expires_at_once_does_not_loop(self):
        c, _s, _secrets, _now = self.make(ok({"access_token": "AT", "expires_in": 1}))
        with pytest.raises(RestError):
            c.get("/a")


class TestModeGuard:
    guard = ModeGuard("demo", ("https://paper.test",), ("https://real.test",))

    def test_env_name(self):
        assert self.guard.env_name == "TRADEWIND_DEMO_LIVE"

    def test_paper_is_always_allowed_and_never_armed(self):
        assert self.guard.check("https://paper.test/", False, {}) is False
        assert self.guard.check("https://paper.test", True, {"TRADEWIND_DEMO_LIVE": "1"}) is False

    @pytest.mark.parametrize("live,env", [(False, {}), (True, {}), (False, {"TRADEWIND_DEMO_LIVE": "1"}),
                                          (True, {"TRADEWIND_DEMO_LIVE": "true"})])
    def test_production_needs_both(self, live, env):
        with pytest.raises(AdapterError):
            self.guard.check("https://real.test", live, env)

    def test_production_with_both(self):
        assert self.guard.check("https://real.test", True, {"TRADEWIND_DEMO_LIVE": "1"}) is True

    def test_unknown_urls_are_refused_unless_armed(self):
        with pytest.raises(AdapterError):
            self.guard.check("https://elsewhere.test", False, {})
