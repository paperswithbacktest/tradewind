"""Tradier adapter: ``TradierAdapter`` on the Brokerage API (US stocks and ETFs), **experimental**.

Written from Tradier's public documentation (docs.tradier.com: endpoints, rate limits, error
responses, "Get User Profile", "Get Account Balance", "Get Account Positions", "Get Account
Orders", "Place Equity Order", "Cancel Order"; re-read on 2026-12-13). Never run against the real broker or its sandbox: its answers in the tests are
hand-written from those pages (``tests/fixtures/tradier``). Treat it as unvalidated until you
have run it on **your own sandbox account** (see ``docs/brokers/tradier.md`` for the points
that must be confirmed there).

**Paper by default.** The base URL is ``https://sandbox.tradier.com/v1``. The production URL
(``https://api.tradier.com/v1``) is refused unless the adapter is built with ``live=True``
**and** the environment holds ``TRADEWIND_TRADIER_LIVE=1``. A token of one environment gets a
401 on the other: that is a second guard, and the adapter says so in its error.

**Secrets.** The access token is read only from ``TRADIER_ACCESS_TOKEN`` (header
``Authorization: Bearer``), redacted in ``repr``, scrubbed from errors and logs. The account
number is read from ``TRADIER_ACCOUNT_ID`` or, when the login has exactly one account, from the
profile.

**Executions.** Tradier reports an order's cumulative executed quantity and average price, not
a list of executions: an execution is the change since the last poll, named ``<order
id>@<cumulative quantity>``, priced from the change in the average price. Two partial fills
between two polls are therefore one execution at their average price.

**Rate limit.** Tradier answers an excess with HTTP **400** and a plain-text body "Quota
Violation: Expires <epoch milliseconds>", not 429. For a read, the transport rewrites that answer to a 429 so the shared client waits it
out; for an order it does not (an order is never retried): it is a refusal, reported as such.
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence

from .adapter import AdapterError
from .alpaca import parse_time
from .guards import RateLimiter, RiskLimits
from .messages import OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    HmacAuth,
    HttpResponse,
    ModeGuard,
    RestBrokerAdapter,
    RestClient,
    RestError,
    SecretSet,
    VenueFill,
    VenueOrder,
    _as_response,
    _detail,
    _Working,
    client_token,
    urllib_transport,
)

PAPER_URL = "https://sandbox.tradier.com/v1"
LIVE_URL = "https://api.tradier.com/v1"
TOKEN_ENV = "TRADIER_ACCESS_TOKEN"
ACCOUNT_ENV = "TRADIER_ACCOUNT_ID"
LIVE_ENV = "TRADEWIND_TRADIER_LIVE"
GUARD = ModeGuard("tradier", (PAPER_URL,), (LIVE_URL,))

#: calls a minute: the sandbox figure of the rate-limit page (60), the lower of the two
DEFAULT_RATE = (60, 60.0)
_TAG = re.compile(r"[A-Za-z0-9-]{1,255}")
_HASHED = re.compile(r"tw[0-9a-f]{24}")

#: Tradier order status -> the reduced status ("Get Account Orders": the response lists ``canceled``
#: and ``pending_cancel``, the filter ``cancelled``; both spellings are read); an unknown one is an error
STATUS = {
    "open": WORKING, "pending": WORKING, "pending_cancel": WORKING, "partially_filled": PARTIAL,
    "filled": FILLED, "canceled": CANCELED, "cancelled": CANCELED, "expired": EXPIRED, "rejected": REJECTED,
    "error": REJECTED,
}
ORDER_TYPE = {"MKT": "market", "LMT": "limit", "STP": "stop", "STP LMT": "stop_limit"}
DURATION = {"DAY": "day", "GTC": "gtc"}


class TradierFormatError(RestError):
    """Tradier answered with something that is not what its documentation describes. The status
    is the HTTP one (2xx): for an order that is **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"token": TOKEN_ENV}, environ, "Tradier credentials")


def _bearer(request, secrets: SecretSet, now: float) -> dict:
    return {"Authorization": f"Bearer {secrets.get('token')}"}


_EXPIRES = re.compile(r"expires\s+(\d+)", re.IGNORECASE)


def _quota_wait(headers: Mapping[str, str], clock: Callable[[], float], text: str = "") -> float:
    """Seconds to wait: ``X-Ratelimit-Expiry`` (epoch milliseconds), else the "Expires <ms>" of
    the plain-text body, else 60."""
    h = {k.lower(): v for k, v in headers.items()}
    try:
        expiry = float(h["x-ratelimit-expiry"])
    except (KeyError, ValueError):
        m = _EXPIRES.search(text or "")
        if m is None:
            return 60.0
        expiry = float(m.group(1))
    expiry = expiry / 1000.0 if expiry > 1e11 else expiry            # epoch milliseconds, or seconds
    return max(1.0, min(60.0, expiry - clock()))


def quota_transport(inner: Callable | None = None, clock: Callable[[], float] = time.time) -> Callable:
    """A transport that turns a read's "Quota Violation" (HTTP 400) into a 429 with
    ``Retry-After``. An order (POST) is left as it came: a refusal, never retried."""
    inner = inner or urllib_transport

    def transport(method, url, headers, body, timeout):
        resp = _as_response(inner(method, url, headers, body, timeout))
        if method.upper() != "POST" and resp.status == 400 and "quota violation" in resp.text.lower():
            return HttpResponse(429, resp.text, {**dict(resp.headers), "Retry-After": f"{_quota_wait(resp.headers, clock, resp.text):g}"})
        return resp

    return transport


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Tradier: bearer token, the rate limiter on, quota answers understood."""
    return RestClient(base_url, HmacAuth(secrets, _bearer), transport=quota_transport(transport, kw.get("clock", time.time)),
                      limiter=RateLimiter(*rate_limit), **kw)


def _num(x, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def exec_id(order_id: str, cum_qty: float) -> str:
    return f"{order_id}@{cum_qty:.10g}"


def rows(payload, outer: str, inner: str) -> list[Mapping]:
    """``{"orders": {"order": [...]}}`` as a list. Tradier's JSON has three shapes for the
    same thing: the string ``"null"`` (nothing), one object, or a list. Anything else is a
    ``TradierFormatError``, never an empty list."""
    if not isinstance(payload, Mapping):
        raise TradierFormatError(f"Tradier answered {type(payload).__name__}, not an object, for {outer}", 200)
    if "fault" in payload or "errors" in payload:
        raise TradierFormatError("Tradier answered an error inside a success status", 200)
    box = payload.get(outer)
    if box is None or box == "null":
        return []
    if not isinstance(box, Mapping):
        raise TradierFormatError(f"Tradier's {outer} is not an object", 200)
    items = box.get(inner)
    if items is None or items == "null":
        return []
    if isinstance(items, Mapping):
        return [items]
    if isinstance(items, list) and all(isinstance(i, Mapping) for i in items):
        return list(items)
    raise TradierFormatError(f"Tradier's {outer}.{inner} is neither an object nor a list of objects", 200)


def parse_order(o: Mapping, client: str) -> VenueOrder:
    """A Tradier order object as a ``VenueOrder`` of ``client``."""
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise TradierFormatError(f"unknown Tradier order status {o.get('status')!r}", 200)
    if o.get("id") in (None, ""):
        raise TradierFormatError("a Tradier order without an id", 200)
    sign = -1.0 if str(o.get("side", "")).startswith("sell") else 1.0
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("reason_description") or o.get("status") or "")
    return VenueOrder(client, str(o["id"]), str(o.get("symbol", "")), sign * _num(o.get("quantity")), status,
                      _num(o.get("exec_quantity")), reason,
                      parse_time(o.get("transaction_date") or o.get("create_date")))


class TradierAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Tradier brokerage account (US stocks and ETFs), sandbox by default.

    ``rest``: a ``RestClient`` (tests give one on a fake transport); default: built from the
    environment's token on the sandbox URL. ``account_id``: the account number (default:
    ``TRADIER_ACCOUNT_ID``, else the profile's only account). ``live``: with
    ``TRADEWIND_TRADIER_LIVE=1`` the production URL is accepted and orders trade for real."""

    broker = "tradier"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 account_id: str | None = None, own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.account_id = account_id
        self.own_prefixes = tuple(own_prefixes)
        self._positions: dict[str, float] | None = None       # read once, dropped when an order goes out
        self._ledger: dict[str, list[VenueFill]] = {}      # order id -> the executions reported so far

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        self.account_id = self.account_id or env.get(ACCOUNT_ENV) or None
        try:
            profile = self.rest.get("/user/profile")
        except RestError as exc:
            if exc.status == 401:
                raise RestError("Tradier refused the access token (401): wrong token, or the token of the other "
                                "environment (sandbox and production tokens are not interchangeable)", 401,
                                exc.body, exc.code) from None
            raise
        accounts = rows(profile, "profile", "account")
        numbers = [str(a.get("account_number", "")) for a in accounts if a.get("account_number")]
        if self.account_id:
            if numbers and self.account_id not in numbers:
                raise AdapterError("the account number given is not one of this login's accounts")
        elif len(numbers) == 1:
            self.account_id = numbers[0]
        else:
            raise AdapterError(f"this Tradier login has {len(numbers)} accounts: set {ACCOUNT_ENV} to the one to use")
        mine = next(a for a in accounts if str(a.get("account_number")) == self.account_id)
        if mine.get("status") not in (None, "active"):
            from .messages import Notice

            self._queue.append(Notice(f"the Tradier account is {mine.get('status')!r}, not active", 0, "", self.now()))

    def _path(self, tail: str) -> str:
        return f"/accounts/{self.account_id}/{tail}"

    # -- naming ------------------------------------------------------------------------------
    def client_of(self, tag) -> str | None:
        """Our client id of an order's ``tag``: from the state file, else by the shape of the
        ids this package sends (``own_prefixes``, the hashed ``tw<hex>``)."""
        tag = str(tag or "")
        known = self._client.get(tag)
        if known is not None:
            return known
        if tag.startswith(self.own_prefixes) or _HASHED.fullmatch(tag):
            return tag
        return None

    def token_of(self, client_id: str) -> str:
        """The ``tag`` sent: the engine's id when Tradier accepts it (letters, digits, hyphens),
        else a deterministic hash of it."""
        return client_id if _TAG.fullmatch(client_id) else client_token(client_id)

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        if self._positions is None:
            try:
                self._positions = {s: q for s, q, _a in self.fetch_positions()}
            except RestError:
                return None
        return self._positions.get(symbol.upper(), 0.0)

    def translate(self, request: OrderRequest) -> dict:
        if request.order_type not in ORDER_TYPE:
            raise ValueError(f"{request.order_type} orders have no Tradier counterpart")
        duration = DURATION.get(request.tif)
        if duration is None:
            raise ValueError(f"time in force {request.tif} is not offered for stock orders at Tradier (day, gtc)")
        qty = abs(float(request.quantity))
        if qty != int(qty):
            raise ValueError("Tradier stock orders are in whole shares")
        position = self.current_position(request.symbol)
        if position is None:
            raise ValueError("the positions could not be read: cannot tell sell from sell_short")
        if request.quantity > 0:
            if position < 0 and qty > -position:
                raise ValueError("this buy would cover the short and go long: send two orders")
            side = "buy_to_cover" if position < 0 else "buy"
        else:
            if 0 < position < qty:
                raise ValueError("this sale would close the long and go short: send two orders")
            side = "sell" if position > 0 else "sell_short"
        otype = ORDER_TYPE[request.order_type]
        payload = {"class": "equity", "symbol": request.symbol.upper(), "side": side, "quantity": f"{int(qty)}",
                   "type": otype, "duration": duration, "tag": self.token_of(request.client_id)}
        if otype in ("limit", "stop_limit"):
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            payload["price"] = f"{float(request.limit_price):.10g}"
        if otype in ("stop", "stop_limit"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            payload["stop"] = f"{float(request.stop_price):.10g}"
        return payload

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["tag"], request.client_id)
        self._positions = None                                  # stale once an order is out
        answer = self.rest.post(self._path("orders"), form=payload)       # type: ignore[union-attr]
        if isinstance(answer, Mapping) and "errors" in answer and "order" not in answer:
            # "the place order API also returns 200 for errors from downstream systems" (error
            # responses page): a refusal, but the orders are searched for our tag first
            found = self.recover(request)
            if found is not None:
                return found
            return VenueOrder(request.client_id, "", request.symbol, float(request.quantity), REJECTED,
                              reason=self.rest.scrub(_detail(answer) or "refused by Tradier"))   # type: ignore[union-attr]
        if not isinstance(answer, Mapping) or "fault" in answer or "errors" in answer:
            raise TradierFormatError("Tradier's answer to an order is not the documented one", 200)
        order = answer.get("order")
        if not isinstance(order, Mapping) or order.get("id") in (None, ""):
            raise TradierFormatError("Tradier's answer to an order has no order id", 200)
        return VenueOrder(request.client_id, str(order["id"]), request.symbol, float(request.quantity), WORKING)

    #: orders asked per page ("Get Account Orders": ``limit`` defaults to 25) and pages read at most
    PAGE, MAX_PAGES = 1000, 10

    def _listing(self) -> list[Mapping]:
        out: list[Mapping] = []
        for page in range(1, self.MAX_PAGES + 1):
            got = rows(self.rest.get(self._path("orders"), {"includeTags": True, "limit": self.PAGE,   # type: ignore[union-attr]
                                                             "page": page}), "orders", "order")
            out.extend(got)
            if len(got) < self.PAGE:
                break
        return out

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: the account's orders searched for our ``tag``. If Tradier
        does not echo tags the order is not found, and the caller says UNCONFIRMED."""
        tag = self.token_of(request.client_id)
        for o in self._listing():
            if o.get("tag") == tag:
                same = (str(o.get("symbol", "")).upper() == request.symbol.upper()
                        and (str(o.get("side", "")).startswith("sell") == (request.quantity < 0))
                        and abs(_num(o.get("quantity")) - abs(float(request.quantity))) < 1e-9)
                return parse_order(o, request.client_id) if same else None
        return None

    def cancel_order(self, working: _Working) -> None:
        self.rest.delete(self._path(f"orders/{working.broker_id}"))      # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        by_id = {w.broker_id: w for w in working}
        return [parse_order(o, by_id[str(o["id"])].client_id) for o in self._listing() if str(o.get("id")) in by_id]

    def _fills_of(self, o: Mapping, client: str) -> list[VenueFill]:
        """The executions of one order so far: what was reported before, plus the change in the
        cumulative quantity since (priced from the change in the average price)."""
        oid = str(o["id"])
        cum = _num(o.get("exec_quantity"))
        led = self._ledger.setdefault(oid, [])
        done = sum(abs(f.quantity) for f in led)
        if cum > done + 1e-9:
            notional = _num(o.get("avg_fill_price")) * cum - sum(abs(f.quantity) * f.price for f in led)
            price = notional / (cum - done)
            if not price > 0:
                price = _num(o.get("last_fill_price")) or _num(o.get("avg_fill_price"))
            if not price > 0:
                raise TradierFormatError(f"order {oid}: {cum:g} executed but no fill price", 200)
            sign = -1.0 if str(o.get("side", "")).startswith("sell") else 1.0
            led.append(VenueFill(client, exec_id(oid, cum), str(o.get("symbol", "")), sign * (cum - done), price, 0.0,
                                 parse_time(o.get("transaction_date"))))
        return list(led)

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        by_id = {w.broker_id: w for w in working}
        out: list[VenueFill] = []
        for o in self._listing():
            if str(o.get("id")) in by_id:
                out.extend(self._fills_of(o, by_id[str(o["id"])].client_id))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        out: list[VenueFill] = []
        for o in self._listing():
            client = self.client_of(o.get("tag"))
            if client is None or parse_time(o.get("transaction_date") or o.get("create_date")) < since_ns:
                continue
            out.extend(self._fills_of(o, client))
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        b = self.rest.get(self._path("balances"))                # type: ignore[union-attr]
        box = b.get("balances") if isinstance(b, Mapping) else None
        if not isinstance(box, Mapping) or "total_cash" not in box or "total_equity" not in box:
            raise TradierFormatError("Tradier's balances lack total_cash or total_equity", 200)
        return _num(box["total_cash"]), _num(box["total_equity"])

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        out = []
        for p in rows(self.rest.get(self._path("positions")), "positions", "position"):   # type: ignore[union-attr]
            q = _num(p.get("quantity"))
            avg = abs(_num(p.get("cost_basis")) / q) if q else 0.0
            out.append((str(p.get("symbol", "")).upper(), q, avg))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._listing():
            client = self.client_of(o.get("tag"))
            if client is not None and STATUS.get(str(o.get("status"))) in (WORKING, PARTIAL):
                out.append(parse_order(o, client))
        return out


__all__ = ["ACCOUNT_ENV", "DEFAULT_RATE", "GUARD", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "STATUS", "TOKEN_ENV",
           "TradierAdapter", "TradierFormatError", "credentials", "exec_id", "make_client", "parse_order",
           "quota_transport", "rows"]
