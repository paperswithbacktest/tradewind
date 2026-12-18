"""What the REST broker adapters share (docs/brokers.md): an HTTP client, authentication,
rate limits and retries, the paper-by-default guard, and ``RestBrokerAdapter``, the base of
an adapter.

Written from the public documentation of the brokers it serves (their REST reference pages)
and from this package's own Kraken adapter; no third-party trading library was read. The
standard library only: nothing is installed for it.

**The pieces**

* ``SecretSet`` -- the strings that must never be shown: redacted ``repr``, ``scrub`` for any
  text, never pickled. Every error message and log line goes through it.
* ``HttpResponse`` / ``urllib_transport`` -- the transport is a plain callable
  ``(method, url, headers, body, timeout) -> HttpResponse`` (a ``(status, text)`` pair is
  accepted too), so a test answers from a fixture and the network is never reached.
* ``Authenticator`` -- pluggable: ``HeaderAuth`` (key and secret as headers), ``HmacAuth``
  (a signature computed from the request), ``OAuth2Auth`` (a bearer token that refreshes).
* ``RestClient`` -- one place for the rate limit (``RateLimiter``), the retries (a 429 is
  waited out, honouring ``Retry-After``; a read is also retried on a 5xx or a network error;
  an order is **never** retried on an ambiguous failure: a duplicate would be a second order)
  and the logging (method, path, status; never a header or a body).
* ``ModeGuard`` -- the paper/sandbox endpoint is the default. A production endpoint needs
  ``live=True`` **and** the broker's environment variable (``TRADEWIND_<BROKER>_LIVE=1``).
* ``RestBrokerAdapter`` -- the ``BrokerAdapter`` plumbing (queue, acknowledgements,
  executions deduplicated, cancellations, snapshot, risk limits, state file); a broker
  supplies the hooks that speak its API (``VenueOrder`` and ``VenueFill`` are the shapes
  they return). ``tests/broker_contract.py`` is the suite every subclass must pass.

Every adapter is **experimental** until a user has run it against the real broker:
``RestBrokerAdapter.status`` says so, and ``connect`` journals it in a ``Notice``.
"""

from __future__ import annotations

import collections
import hashlib
import http.client
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from .adapter import AdapterError
from .guards import RateLimiter, RiskLimits
from .messages import (
    AccountSnapshot,
    Ack,
    BrokerOrder,
    Canceled,
    Connection,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
)

log = logging.getLogger("tradewind.live.rest")

DAY_NS = 86_400 * 1_000_000_000
#: the statuses a broker's order is reduced to
WORKING, PARTIAL, FILLED, CANCELED, EXPIRED, REJECTED = ("working", "partial", "filled", "canceled",
                                                         "expired", "rejected")
FINAL = frozenset({FILLED, CANCELED, EXPIRED, REJECTED})


# --------------------------------------------------------------------------------------------- #
# Secrets                                                                                       #
# --------------------------------------------------------------------------------------------- #
class SecretSet:
    """Named secrets (an API key, its secret, a refresh token). ``repr`` shows only the
    names; ``scrub(text)`` replaces every value by ``***``; pickling is refused."""

    __slots__ = ("_values",)
    _values: dict[str, str]

    def __init__(self, **values: str):
        object.__setattr__(self, "_values", {k: str(v) for k, v in values.items() if v})

    @classmethod
    def from_env(cls, names: Mapping[str, str], environ: Mapping[str, str] | None = None,
                 what: str = "credentials") -> SecretSet:
        """``names``: ``{field: environment variable}``. Missing variables are one error that
        names them (never their values)."""
        env = os.environ if environ is None else environ
        values = {field_: env.get(var, "") for field_, var in names.items()}
        missing = [var for field_, var in names.items() if not values[field_]]
        if missing:
            raise AdapterError(f"{what} missing: set {', '.join(missing)} in the environment")
        return cls(**values)

    def get(self, name: str) -> str:
        return self._values.get(name, "")

    def update(self, name: str, value: str) -> None:
        self._values[name] = str(value)

    def values(self) -> tuple[str, ...]:
        return tuple(v for v in self._values.values() if v)

    def scrub(self, text: str) -> str:
        for v in sorted(self.values(), key=len, reverse=True):
            text = text.replace(v, "***")
        return text

    def __repr__(self) -> str:
        return "SecretSet(" + ", ".join(f"{k}=***" for k in self._values) + ")"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("secrets are not serialisable")

    def __setattr__(self, name, value):
        raise AttributeError("SecretSet is immutable (use update)")


# --------------------------------------------------------------------------------------------- #
# Transport                                                                                     #
# --------------------------------------------------------------------------------------------- #
class HttpResponse(NamedTuple):
    status: int
    text: str
    headers: Mapping[str, str] = {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: ``urllib`` would send the key and secret headers to
    wherever ``Location`` points (another host, the production endpoint, plain HTTP)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
                     timeout: float) -> HttpResponse:
    """The default transport: one HTTPS request, redirects not followed (a 3xx comes back as
    the answer, and the client reports it). Never used by the tests."""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        # the opener, not a bare urlopen: only it can refuse redirects. (Tests replace
        # ``urllib.request.urlopen`` and would not see this; they never reach the default transport.)
        with _OPENER.open(req, timeout=timeout) as resp:
            return HttpResponse(resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers.items()))
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers.items()))


def _as_response(raw) -> HttpResponse:
    if isinstance(raw, HttpResponse):
        return raw
    if len(raw) == 2:
        return HttpResponse(int(raw[0]), raw[1], {})
    return HttpResponse(int(raw[0]), raw[1], raw[2])


class RestError(AdapterError):
    """The broker answered with an error (``status`` the HTTP status, 0 for the network;
    ``body`` the scrubbed text; ``code`` the broker's own code when it gives one)."""

    def __init__(self, message: str, status: int = 0, body: str = "", code: int = 0):
        super().__init__(message)
        self.status, self.body, self.code = status, body, code


# --------------------------------------------------------------------------------------------- #
# Authentication                                                                                #
# --------------------------------------------------------------------------------------------- #
@dataclass
class PreparedRequest:
    """A request as an authenticator sees it, before it is sent."""

    method: str
    url: str
    path: str                                   # without the query
    query: str = ""                             # encoded
    body: bytes | None = None
    headers: dict = field(default_factory=dict, repr=False)       # the keys: never in a repr


class Authenticator(Protocol):
    secrets: SecretSet

    def apply(self, request: PreparedRequest, now: float) -> None: ...
    def refresh(self, client: RestClient) -> bool:
        """Called once after a 401: renew the credential; ``True`` when the request may be
        sent again."""
        ...


class HeaderAuth:
    """Key and secret sent as fixed headers (``{header: secret name}``)."""

    def __init__(self, secrets: SecretSet, headers: Mapping[str, str]):
        self.secrets = secrets
        self._headers = dict(headers)

    def apply(self, request: PreparedRequest, now: float) -> None:
        for header, name in self._headers.items():
            request.headers[header] = self.secrets.get(name)

    def refresh(self, client: RestClient) -> bool:
        return False


class HmacAuth:
    """A signature computed from the request: ``signer(request, secrets, now) -> headers``."""

    def __init__(self, secrets: SecretSet, signer: Callable[[PreparedRequest, SecretSet, float], Mapping[str, str]]):
        self.secrets = secrets
        self._signer = signer

    def apply(self, request: PreparedRequest, now: float) -> None:
        request.headers.update(self._signer(request, self.secrets, now))

    def refresh(self, client: RestClient) -> bool:
        return False


class OAuth2Auth:
    """OAuth2 with a refreshable access token (``refresh_token`` grant).

    ``secrets`` holds ``client_id``, ``client_secret``, ``refresh_token`` and, once known,
    ``access_token``. The token is renewed ``margin`` seconds before it expires and once
    after a 401; a refresh token the broker rotates is kept in ``secrets`` and handed to
    ``on_rotate`` (to be saved by the caller: nothing is written here)."""

    def __init__(self, secrets: SecretSet, token_url: str, *, margin: float = 60.0,
                 on_rotate: Callable[[str], None] | None = None, json_body: bool = False,
                 default_expires: float = 1800.0):
        self.secrets = secrets
        self.token_url = token_url
        self.margin = float(margin)
        self.on_rotate = on_rotate
        self.json_body = bool(json_body)            # the token request as JSON (Tastytrade) or a form
        self.default_expires = float(default_expires)   # when the answer has no expires_in
        self._expires = -math.inf

    def apply(self, request: PreparedRequest, now: float) -> None:
        if not self.secrets.get("access_token") or now >= self._expires - self.margin:
            raise _NeedsRefresh()
        request.headers["Authorization"] = f"Bearer {self.secrets.get('access_token')}"

    def refresh(self, client: RestClient) -> bool:
        fields = {"grant_type": "refresh_token", "refresh_token": self.secrets.get("refresh_token"),
                  "client_id": self.secrets.get("client_id"), "client_secret": self.secrets.get("client_secret")}
        fields = {k: v for k, v in fields.items() if v}
        if self.json_body:
            body = json.dumps(fields, separators=(",", ":")).encode()
            ctype = "application/json"
        else:
            body = urllib.parse.urlencode(fields).encode()
            ctype = "application/x-www-form-urlencoded"
        # the client's own headers too (a broker may require its User-Agent on the token call)
        resp = client.send_raw("POST", self.token_url, {**client.headers, "Content-Type": ctype,
                                                          "Accept": "application/json"}, body)
        if resp.status >= 400:
            raise RestError(f"token refresh refused (HTTP {resp.status})", resp.status,
                            client.scrub(resp.text)[:200])
        try:
            data = json.loads(resp.text)
            token = str(data["access_token"])
        except (ValueError, KeyError, TypeError):
            raise RestError("token refresh: no access_token in the answer", resp.status) from None
        self.secrets.update("access_token", token)
        if data.get("refresh_token") and data["refresh_token"] != self.secrets.get("refresh_token"):
            self.secrets.update("refresh_token", str(data["refresh_token"]))
            if self.on_rotate is not None:
                self.on_rotate(str(data["refresh_token"]))
        self._expires = client.clock() + float(data.get("expires_in") or self.default_expires)
        return True


class _NeedsRefresh(Exception):
    """Raised by ``OAuth2Auth.apply`` when the access token is missing or about to expire."""


# --------------------------------------------------------------------------------------------- #
# The client                                                                                    #
# --------------------------------------------------------------------------------------------- #
class RestClient:
    """JSON over HTTP for one broker.

    ``limiter``: a ``RateLimiter`` (the broker's documented limit); ``retries`` and
    ``backoff`` (seconds) apply to a 429 always (the broker took nothing), and to a 5xx or a
    network error only for a read (``idempotent=True``). A ``Retry-After`` (seconds) or
    ``X-Ratelimit-Reset`` (epoch seconds) header sets the wait, capped at ``max_wait``.
    """

    def __init__(self, base_url: str, auth: Authenticator | None, *, transport: Callable | None = None,
                 limiter: RateLimiter | None = None, timeout: float = 30.0, retries: int = 3,
                 backoff: Sequence[float] = (1.0, 3.0, 10.0), max_wait: float = 60.0,
                 headers: Mapping[str, str] | None = None, sleep=time.sleep, clock=time.time):
        self.base_url = base_url.rstrip("/")
        self.auth = auth
        self.transport = transport or urllib_transport
        self.limiter = limiter
        self.sleep, self.clock = sleep, clock
        self.timeout, self.retries, self.max_wait = float(timeout), int(retries), float(max_wait)
        self.backoff = tuple(backoff)
        self.headers = {"User-Agent": "tradewind", "Accept": "application/json", **(headers or {})}
        self.calls: collections.Counter = collections.Counter()

    def scrub(self, text: str) -> str:
        return self.auth.secrets.scrub(text) if self.auth is not None else text

    # -- one attempt -----------------------------------------------------------------------
    def send_raw(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if self.limiter is not None:
            self.limiter.acquire()
        self.calls[method] += 1
        try:
            resp = _as_response(self.transport(method, url, dict(headers), body, self.timeout))
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
            raise RestError(self.scrub(f"network: {type(exc).__name__}: {exc}"), 0) from None
        log.debug("%s %s -> %s", method, self.scrub(urllib.parse.urlsplit(url).path), resp.status)
        return resp

    def _wait_for(self, resp: HttpResponse | None, attempt: int) -> float:
        wait = self.backoff[min(attempt, len(self.backoff) - 1)] if self.backoff else 0.0
        if resp is not None:
            h = {k.lower(): v for k, v in resp.headers.items()}
            try:
                if "retry-after" in h:
                    wait = float(h["retry-after"])
                elif "x-ratelimit-reset" in h:
                    wait = max(0.0, float(h["x-ratelimit-reset"]) - self.clock())
            except ValueError:
                pass
        return min(wait, self.max_wait)

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                json_body: Any = None, form: Mapping[str, Any] | None = None, idempotent: bool | None = None,
                url: str | None = None):
        """Send one request and return the decoded JSON (``None`` for an empty body). A
        non-2xx answer raises ``RestError``. ``idempotent`` defaults to ``method`` in
        GET/HEAD/DELETE. ``form``: a body sent as ``application/x-www-form-urlencoded`` (instead
        of ``json_body``). An authenticator may rewrite ``url`` and ``body`` of the prepared
        request (a signature appended to the query): what it leaves there is what is sent."""
        method = method.upper()
        idem = method in ("GET", "HEAD", "DELETE") if idempotent is None else idempotent
        query = urllib.parse.urlencode({k: _form(v) for k, v in (params or {}).items() if v is not None})
        target = url or self.base_url + path
        full = target + (f"?{query}" if query else "")
        if form is not None:
            body = urllib.parse.urlencode({k: _form(v) for k, v in form.items() if v is not None}).encode()
        else:
            body = None if json_body is None else json.dumps(json_body, separators=(",", ":")).encode()
        ctype = "application/x-www-form-urlencoded" if form is not None else "application/json"
        attempt, refreshed, after_401 = 0, False, False
        while True:
            req = PreparedRequest(method, full, path, query, body, dict(self.headers))
            if body is not None:
                req.headers["Content-Type"] = ctype
            try:
                if self.auth is not None:
                    self.auth.apply(req, self.clock())
            except _NeedsRefresh:
                if refreshed:
                    raise RestError("the access token is expired as soon as it is issued") from None
                self.auth.refresh(self)                 # type: ignore[union-attr]
                refreshed = True
                continue
            resp: HttpResponse | None = None
            error: RestError | None = None
            try:
                resp = self.send_raw(method, req.url, req.headers, req.body)
            except RestError as exc:
                error = exc
            if resp is not None:
                if resp.status == 401 and self.auth is not None and not after_401:
                    after_401 = True
                    if self.auth.refresh(self):
                        continue
                if resp.status < 400:
                    return self._json(resp)
                retry = resp.status == 429 or (idem and resp.status >= 500)
                error = RestError(self._message(resp), resp.status, self.scrub(resp.text)[:500],
                                  self._code(resp))
            else:
                retry = idem
            if not retry or attempt >= self.retries:
                raise error                              # type: ignore[misc]
            self.sleep(self._wait_for(resp, attempt))
            attempt += 1

    def get(self, path: str, params: Mapping[str, Any] | None = None):
        return self.request("GET", path, params)

    def post(self, path: str, body: Any = None, *, idempotent: bool = False, form: Mapping[str, Any] | None = None,
             params: Mapping[str, Any] | None = None):
        return self.request("POST", path, params, json_body=body, form=form, idempotent=idempotent)

    def delete(self, path: str, params: Mapping[str, Any] | None = None):
        return self.request("DELETE", path, params)

    # -- decoding --------------------------------------------------------------------------
    def _json(self, resp: HttpResponse):
        if not resp.text.strip():
            return None
        try:
            return json.loads(resp.text)
        except ValueError:
            raise RestError(f"HTTP {resp.status}: not JSON: {self.scrub(resp.text)[:200]}", resp.status) from None

    def _code(self, resp: HttpResponse) -> int:
        try:
            return int(json.loads(resp.text).get("code", 0))
        except (ValueError, AttributeError, TypeError):
            return 0

    def _message(self, resp: HttpResponse) -> str:
        detail = ""
        try:
            data = json.loads(resp.text)
            detail = _detail(data) if isinstance(data, dict) else ""
        except ValueError:
            detail = resp.text
        return self.scrub(f"HTTP {resp.status}" + (f": {detail}" if detail else ""))[:300]


def _detail(data: Mapping) -> str:
    """The human text of an error body, whichever way the broker words it: ``message``,
    ``msg``, ``errorMessage`` (OANDA), ``error``, ``fault.faultstring`` or ``errors.error`` (a string or a list)."""
    for key in ("message", "msg", "errorMessage", "error"):
        if isinstance(data.get(key), str) and data[key]:
            return data[key]
    nested = data.get("error")
    if isinstance(nested, Mapping):                      # {"error": {"code", "message", "errors": [...]}}
        parts = [str(nested.get("message") or nested.get("code") or "")]
        for e in nested.get("errors") or []:
            if isinstance(e, Mapping):
                parts.append(str(e.get("message") or e.get("code") or ""))
        return "; ".join(p for p in parts if p)
    fault = data.get("fault")
    if isinstance(fault, Mapping) and fault.get("faultstring"):
        return str(fault["faultstring"])
    errors = data.get("errors")
    if isinstance(errors, Mapping):
        errors = errors.get("error")
    if isinstance(errors, str):
        return errors
    if isinstance(errors, list):
        return "; ".join(str(e) for e in errors)
    return ""


def _form(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# --------------------------------------------------------------------------------------------- #
# Paper by default                                                                              #
# --------------------------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ModeGuard:
    """A production endpoint is never the default.

    ``paper_urls`` / ``live_urls``: the base URLs of the broker's paper (sandbox) and
    production environments. ``armed`` is true only with ``live=True`` **and**
    ``TRADEWIND_<BROKER>_LIVE=1``; ``check`` refuses a production (or unknown) base URL
    otherwise, and an adapter calls it before its first request."""

    broker: str
    paper_urls: tuple[str, ...]
    live_urls: tuple[str, ...]

    @property
    def env_name(self) -> str:
        return f"TRADEWIND_{self.broker.upper()}_LIVE"

    def armed(self, live: bool, environ: Mapping[str, str] | None = None) -> bool:
        env = os.environ if environ is None else environ
        return bool(live) and env.get(self.env_name, "") == "1"

    def check(self, base_url: str, live: bool, environ: Mapping[str, str] | None = None) -> bool:
        """Whether orders trade for real; raises ``AdapterError`` when ``base_url`` is not
        allowed in this mode."""
        url = base_url.rstrip("/")
        armed = self.armed(live, environ)
        if url in self.paper_urls:
            return False
        if url in self.live_urls:
            if not armed:
                raise AdapterError(
                    f"{url} is {self.broker}'s production endpoint: it needs live=True and "
                    f"{self.env_name}=1 in the environment (paper is the default)")
            return True
        if armed:
            return True
        raise AdapterError(f"{url} is not a known {self.broker} paper endpoint: refused (paper is the default)")


# --------------------------------------------------------------------------------------------- #
# What an adapter hands the base                                                                #
# --------------------------------------------------------------------------------------------- #
@dataclass
class VenueOrder:
    """An order as the broker reports it, reduced to what the engine needs."""

    client_id: str                  # the engine's id (the base maps the broker's back to it)
    broker_id: str
    symbol: str
    quantity: float                 # signed, the whole order
    status: str                     # WORKING, PARTIAL, FILLED, CANCELED, EXPIRED, REJECTED
    filled: float = 0.0             # unsigned, cumulative
    reason: str = ""
    time: int = 0


@dataclass
class VenueFill:
    client_id: str
    exec_id: str
    symbol: str
    quantity: float                 # signed
    price: float
    commission: float = 0.0
    time: int = 0


@dataclass
class _Working:
    client_id: str
    broker_id: str
    symbol: str
    quantity: float                 # signed, as asked
    cancel_asked: bool = False


def client_token(client_id: str, prefix: str = "tw", length: int = 24) -> str:
    """A deterministic broker-side id for a Tradewind ``client_id``: a replay sends the same."""
    return prefix + hashlib.sha256(client_id.encode()).hexdigest()[:length]


def _is_definite_refusal(exc: RestError) -> bool:
    """Whether the broker certainly did not take the order: an answer in the 4xx range. A
    network failure (0), a 5xx, a 2xx or 3xx that could not be used and a 408 (time-out) are
    **ambiguous**: the order may be held. (A 429 that outlasted the retries is a refusal: the
    broker took nothing.)"""
    return 400 <= exc.status < 500 and exc.status != 408


class RestBrokerAdapter:
    """A ``BrokerAdapter`` on a REST broker. Subclass, set the class attributes and write the
    hooks; everything the engine sees is here.

    **Class attributes**: ``broker`` (``"alpaca"``), ``currency``, ``order_types`` (the
    generic types it can send), ``status`` (``"experimental"``).

    **Hooks** (a subclass raises ``RestError`` for a transport or API failure; ``ValueError``
    from ``translate`` means the order cannot be expressed at this broker):

    * ``open_session()`` -- called by ``connect`` (check the key, load reference data).
    * ``translate(request) -> payload`` -- the generic order as the broker's order.
    * ``send(request, payload) -> VenueOrder`` -- send it; **never retried**: on a failure the
      base calls ``recover(request)`` to ask whether the broker has it.
    * ``recover(request) -> VenueOrder | None`` -- look the order up by its client id.
    * ``cancel_order(working)``; ``fetch_orders(working) -> list[VenueOrder]``;
      ``fetch_fills(working) -> list[VenueFill]`` (the executions of the working orders);
    * ``fetch_account() -> (cash, equity)``; ``fetch_positions() -> [(symbol, qty, avg cost)]``;
      ``fetch_open_orders() -> list[VenueOrder]`` (ours only: ``client_id`` known); ``fetch_fills_since(ns) -> list[VenueFill]``.
    * ``receive() -> list`` -- optional: ``VenueOrder`` / ``VenueFill`` / ``Connection`` / ``Notice`` the
      adapter's own stream thread queued; read on the engine's thread by ``drain``.
    """

    broker = "broker"
    currency = "USD"
    status = "experimental"
    order_types: tuple[str, ...] = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, guard: ModeGuard, live: bool = False,
                 limits: RiskLimits | None = None, poll_every: float = 5.0, state_path: str | None = None,
                 since: int | None = None, environ: Mapping[str, str] | None = None,
                 clock_ns: Callable[[], int] = time.time_ns, monotonic=time.monotonic, sleep=time.sleep):
        self.rest = rest
        self.guard = guard
        self.live_requested = bool(live)
        self.environ = environ
        self.limits = limits or RiskLimits()
        self.poll_every = float(poll_every)
        self.state_path = state_path
        self.since = since
        self._clock_ns, self._monotonic, self._sleep = clock_ns, monotonic, sleep
        self._queue: collections.deque = collections.deque()
        self._connected = False
        self._working: dict[str, _Working] = {}
        self._client: dict[str, str] = {}              # broker-side id -> client_id
        self._reported: set[str] = set()
        self._seen: set[str] = set()                   # exec ids already queued
        self._filled: dict[str, float] = {}            # client_id -> |quantity| of the executions queued
        self._deferred: dict[str, int] = {}            # client_id -> polls a final status waited for its fills
        self._last_poll = -math.inf
        self._load_state()

    # -- mode --------------------------------------------------------------------------------
    @property
    def armed(self) -> bool:
        """True only with ``live=True`` and the broker's environment variable at 1."""
        return self.guard.armed(self.live_requested, self.environ)

    @property
    def mode(self) -> str:
        """``LIVE`` only when armed **and** the client points at a production URL."""
        if self.armed and not (self.rest is not None and self.rest.base_url in self.guard.paper_urls):
            return "LIVE"
        return "paper"

    def now(self) -> int:
        return int(self._clock_ns())

    # -- state file (no secret) --------------------------------------------------------------
    def _load_state(self) -> None:
        if self.state_path and os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as fh:
                self._client.update(json.load(fh).get("client", {}))

    def _save_state(self) -> None:
        if not self.state_path:
            return
        directory = os.path.dirname(os.path.abspath(self.state_path))
        os.makedirs(directory, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"client": self._client}, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)

    # -- hooks -------------------------------------------------------------------------------
    def open_session(self) -> None:
        raise NotImplementedError

    def translate(self, request: OrderRequest) -> dict:
        raise NotImplementedError

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        raise NotImplementedError

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        return None

    def cancel_order(self, working: _Working) -> None:
        raise NotImplementedError

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        raise NotImplementedError

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        raise NotImplementedError

    def fetch_account(self) -> tuple[float | None, float | None]:
        raise NotImplementedError

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        raise NotImplementedError

    def fetch_open_orders(self) -> list[VenueOrder]:
        raise NotImplementedError

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        raise NotImplementedError

    def receive(self) -> list:
        return []

    def stop(self) -> None:
        """Called by ``disconnect`` (stop a stream thread)."""

    # -- connection --------------------------------------------------------------------------
    def connect(self) -> None:
        self.open_session()
        if self.since is None:
            self.since = self.now() - 7 * DAY_NS
        self._connected = True
        t = self.now()
        if self.live_requested and not self.armed:
            self._queue.append(Notice(f"live=True but {self.guard.env_name} is not 1: paper mode, nothing trades "
                                      "for real", 0, "", t))
        self._queue.append(Notice(f"{self.broker} {self.currency}, mode {self.mode}, adapter {self.status}: "
                                  "not validated against the real broker", 0, "", t))

    def disconnect(self) -> None:
        self._connected = False
        self.stop()

    def _halt_on_refusal(self, exc: RestError) -> bool:
        """A read that the broker refuses for the credentials (401, 403: a key revoked or expired
        mid-session) is not worth another request every poll: the session stops (one ``Connection``
        message, then every order is refused as "not connected") until ``connect`` succeeds again.
        (A 403 on an *order* is the broker's business refusal and does not come here.)"""
        if exc.status not in (401, 403) or not self._connected:
            return False
        self._connected = False
        self.stop()
        self._queue.append(Connection(False, f"{self.broker} refused the credentials (HTTP {exc.status}); the session "
                                             "is stopped: check the key, then reconnect", exc.status, self.now()))
        return True

    def is_connected(self) -> bool:
        return self._connected

    def idle(self, seconds: float) -> None:
        self._sleep(max(0.0, float(seconds)))

    # -- orders ------------------------------------------------------------------------------
    def _final(self, message) -> None:
        if message.client_id in self._reported:
            return
        self._reported.add(message.client_id)
        self._queue.append(message)

    def refusal(self, request: OrderRequest, position: float | None = None) -> str:
        """The local guards, before anything is sent: the order type, the limits."""
        if request.order_type not in self.order_types:
            return f"{request.order_type} orders have no {self.broker} counterpart"
        if not request.quantity or not math.isfinite(request.quantity):
            return "an order of no quantity"
        price = request.limit_price if request.limit_price is not None else request.stop_price
        return self.limits.check(request.symbol, request.quantity, price,
                                 0.0 if position is None else position, 0)

    def current_position(self, symbol: str) -> float | None:      # a subclass may override
        return None

    def submit(self, request: OrderRequest) -> dict:
        """Check and send one order. ``{status, reason, broker_id}``: ``sent`` (the broker took
        it), ``rejected`` (the broker refused it), ``refused`` (a local guard: nothing was
        sent). Never raises for a refusal."""
        out = {"status": "refused", "reason": "", "broker_id": ""}
        if not self._connected:
            out["reason"] = f"not connected to {self.broker}"
            return out
        try:
            reason = self.refusal(request, self.current_position(request.symbol))
            if not reason:
                payload = self.translate(request)
        except ValueError as exc:
            reason = str(exc)
        except RestError as exc:
            reason = f"check failed: {exc}"
        if reason:
            out["reason"] = reason
            return out
        try:
            if self.rest is not None:                 # the guard again, at the last moment
                self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        except AdapterError as exc:
            out["reason"] = str(exc)
            return out
        try:
            venue = self.send(request, payload)
        except RestError as exc:
            if not _is_definite_refusal(exc):             # ambiguous: the broker may hold it
                found = self._recover(request)
                if found is None:
                    out.update(status="rejected", reason=f"UNCONFIRMED: sending failed ({exc}) and the order was "
                                                         f"not found at {self.broker}; it may still be there: "
                                                         "check the account, do not resend")
                    return out
                venue = found
            else:
                out.update(status="rejected", reason=str(exc))
                return out
        except Exception as exc:                          # noqa: BLE001 - an answer that cannot be read is ambiguous
            found = self._recover(request)
            if found is None:
                out.update(status="rejected", reason=f"UNCONFIRMED: the answer could not be read "
                                                     f"({type(exc).__name__}) and the order was not found at "
                                                     f"{self.broker}; it may still be there: check the account, "
                                                     "do not resend")
                return out
            venue = found
        if venue.status == REJECTED:
            out.update(status="rejected", reason=venue.reason or "rejected by the broker")
            return out
        self._working[request.client_id] = _Working(request.client_id, venue.broker_id, request.symbol,
                                                    float(request.quantity))
        out.update(status="sent", broker_id=venue.broker_id)
        return out

    def _recover(self, request: OrderRequest) -> VenueOrder | None:
        try:
            return self.recover(request)
        except Exception:                                  # noqa: BLE001 - recovery is best effort
            return None

    def place(self, request: OrderRequest) -> None:
        t = self.now()
        r = self.submit(request)
        if r["status"] == "sent":
            self._queue.append(Ack(request.client_id, r["broker_id"], t))
        else:
            self._final(Rejected(request.client_id, r["reason"], 0, t))

    def cancel(self, client_id: str) -> None:
        w = self._working.get(client_id)
        if w is None:
            return
        w.cancel_asked = True
        try:
            self.cancel_order(w)
        except RestError as exc:
            self._queue.append(Notice(f"cancel {client_id}: {exc}", 0, client_id, self.now()))

    # -- the broker's answers ----------------------------------------------------------------
    def _ingest_fill(self, f: VenueFill) -> None:
        if f.exec_id in self._seen:
            return
        self._seen.add(f.exec_id)
        self._filled[f.client_id] = self._filled.get(f.client_id, 0.0) + abs(f.quantity)
        self._queue.append(Execution(f.client_id, f.exec_id, f.symbol, f.quantity, f.price, f.commission,
                                     f.time or self.now()))

    #: polls a final status waits for the executions it counts (then it is reported with a Notice)
    MAX_DEFER = 5

    def _ingest_order(self, o: VenueOrder) -> None:
        w = self._working.get(o.client_id)
        if w is None or o.status in (WORKING, PARTIAL):
            return
        t = self.now()
        # an order cannot be closed while executions it reports are still missing: the
        # fills are read before the order, and a fill may land in between (or the stream's
        # order message may come first). Stay working: the next poll reads the fills again.
        missing = o.filled - self._filled.get(o.client_id, 0.0)
        if o.status in (FILLED, CANCELED, EXPIRED) and missing > 1e-9:
            n = self._deferred.get(o.client_id, 0) + 1
            if n <= self.MAX_DEFER:
                self._deferred[o.client_id] = n
                return
            self._queue.append(Notice(f"{o.client_id}: the broker reports {o.filled:g} filled, {missing:g} of it "
                                      "without an execution; closed anyway, reconcile with the account", 0,
                                      o.client_id, t))
        if o.status == REJECTED:
            del self._working[o.client_id]
            self._final(Rejected(o.client_id, o.reason or "rejected by the broker", 0, t))
        elif o.status in (CANCELED, EXPIRED):
            del self._working[o.client_id]
            self._final(Canceled(o.client_id, o.reason or o.status, o.status == EXPIRED, t))
        elif o.status == FILLED:
            del self._working[o.client_id]
            self._reported.add(o.client_id)

    def poll(self, force: bool = False) -> None:
        """Ask the broker about the orders still working and queue what changed: executions
        first, then cancellations, expiries and completions."""
        if not self._working or not self._connected:
            return
        if not force and self._monotonic() - self._last_poll < self.poll_every:
            return
        self._last_poll = self._monotonic()
        working = list(self._working.values())
        for f in sorted(self.fetch_fills(working), key=lambda f: f.time):
            self._ingest_fill(f)
        for o in self.fetch_orders(working):
            self._ingest_order(o)

    def drain(self) -> list:
        try:
            for item in self.receive():
                if isinstance(item, VenueFill):
                    self._ingest_fill(item)
                elif isinstance(item, VenueOrder):
                    self._ingest_order(item)
                elif isinstance(item, (Connection, Notice)):
                    self._queue.append(item)
            self.poll()
        except RestError as exc:
            if not self._halt_on_refusal(exc):
                self._queue.append(Notice(f"poll failed: {exc}", 0, "", self.now()))
        out = list(self._queue)
        self._queue.clear()
        return out

    # -- snapshot ----------------------------------------------------------------------------
    def snapshot(self, full_sync: bool = False) -> AccountSnapshot:
        t = self.now()
        if not self._connected:
            return AccountSnapshot(None, None, self.currency, time=t)
        try:
            cash, equity = self.fetch_account()
            positions = self.fetch_positions()
            open_orders = []
            for o in self.fetch_open_orders():
                if o.client_id not in self._working:           # after a restart: follow it again
                    self._working[o.client_id] = _Working(o.client_id, o.broker_id, o.symbol, o.quantity)
                open_orders.append(BrokerOrder(o.client_id, o.symbol, o.quantity, o.filled))
            executions: tuple[Execution, ...] = ()
            if full_sync:
                assert self.since is not None
                executions = tuple(Execution(f.client_id, f.exec_id, f.symbol, f.quantity, f.price, f.commission,
                                             f.time) for f in sorted(self.fetch_fills_since(self.since),
                                                                     key=lambda f: f.time))
                for e in executions:
                    if e.exec_id not in self._seen:
                        self._seen.add(e.exec_id)
                        self._filled[e.client_id] = self._filled.get(e.client_id, 0.0) + abs(e.quantity)
        except RestError as exc:
            if not self._halt_on_refusal(exc):
                self._queue.append(Connection(False, str(exc), 0, t))
            return AccountSnapshot(None, None, self.currency, time=t)
        return AccountSnapshot(cash, equity, self.currency, tuple(sorted(positions)), tuple(open_orders),
                               executions, full_sync, t)

    def remember(self, broker_id: str, client_id: str) -> None:
        """Keep the broker-side id of an order we are about to send (a restart reads it)."""
        self._client[broker_id] = client_id
        self._save_state()


__all__ = ["CANCELED", "EXPIRED", "FILLED", "FINAL", "PARTIAL", "REJECTED", "WORKING", "Authenticator",
           "HeaderAuth", "HmacAuth", "HttpResponse", "ModeGuard", "OAuth2Auth", "PreparedRequest",
           "RestBrokerAdapter", "RestClient", "RestError", "SecretSet", "VenueFill", "VenueOrder",
           "client_token", "urllib_transport"]
