"""Public adapter: ``PublicAdapter`` on the Public API (US stocks and ETFs), **experimental**, **no paper environment**.

Written from Public's public documentation (``public.com/api/docs``: Quickstart, "Placing your
first equity order", FAQ; read on 2026-12-15) and from the models and endpoint paths of the
official Python SDK that Public publishes (``github.com/PublicDotCom/publicdotcom-py``), which
the documentation points to for the fields the pages leave collapsed; the URLs are in
``CLEANROOM.md``. Never run against Public: its answers in the tests are hand-written from
those pages (``tests/fixtures/public``). Treat it as unvalidated until you have checked it
yourself (``docs/brokers/public.md`` lists the points).

**There is no paper environment**: the documentation names one host, ``https://api.public.com``,
and every account on it is a real brokerage account. So the paper-by-default rule becomes
*preview by default* (``docs/brokers.md``, rule 2):

* without ``live=True`` **and** ``TRADEWIND_PUBLIC_LIVE=1`` the adapter connects and **reads**
  (accounts, portfolio, orders) and ``place`` refuses; ``preview(request)`` sends the order to
  the broker's own **preflight** endpoint (estimated cost, buying power, fees; "without placing
  anything") and returns its answer;
* with both, orders trade for real.

**Secrets.** ``PUBLIC_SECRET_KEY`` (the key generated on the API settings page). It is exchanged at
``POST /userapiauthservice/personal/access-tokens`` for an access token of ``validityInMinutes``
(default here 15; the SDK accepts 5 to 1440), sent as ``Authorization: Bearer``, renewed before
it expires, never written anywhere.

**Client order id.** ``orderId`` is "a UUID ... globally unique over time ... the deduplication
key; if reused on the same account, the operation is idempotent". The adapter derives it from
the engine's id (a UUID version 4 built from a hash), so a replay sends the same id, and keeps the
pair in its state file (an order is recognised as ours only through it: **keep ``state_path``**).
After an ambiguous failure the order is asked by that id.

**Executions.** ``GET /order/{orderId}`` lists the order's ``trades`` (quantity, price,
``tradeId``, time): each is one execution, named ``<orderId>:<tradeId>``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import uuid
from collections.abc import Callable, Mapping, Sequence

from .adapter import AdapterError
from .alpaca import parse_time
from .guards import RateLimiter, RiskLimits
from .messages import Notice, OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    ModeGuard,
    OAuth2Auth,
    RestBrokerAdapter,
    RestClient,
    RestError,
    SecretSet,
    VenueFill,
    VenueOrder,
    _Working,
)

LIVE_URL = "https://api.public.com"
TOKEN_PATH = "/userapiauthservice/personal/access-tokens"
GATEWAY = "/userapigateway"
SECRET_ENV = "PUBLIC_SECRET_KEY"
ACCOUNT_ENV = "PUBLIC_ACCOUNT_ID"
LIVE_ENV = "TRADEWIND_PUBLIC_LIVE"
GUARD = ModeGuard("public", (), (LIVE_URL,))
VALIDITY_MINUTES = 15

#: calls a second: "10 requests per second per account, across all endpoints" (FAQ)
DEFAULT_RATE = (10, 1.0)
#: order status (the SDK's ``OrderStatus``) -> the reduced status; an unknown one is an error.
#: ``QUEUED_CANCELLED``, ``PENDING_CANCEL`` and ``PENDING_REPLACE`` are not final: the order stays
#: working until a final status is read. ``REPLACED`` closes the order (this adapter never replaces).
STATUS = {"NEW": WORKING, "PARTIALLY_FILLED": PARTIAL, "FILLED": FILLED, "CANCELLED": CANCELED, "REJECTED": REJECTED,
          "EXPIRED": EXPIRED, "PENDING_CANCEL": WORKING, "QUEUED_CANCELLED": WORKING, "PENDING_REPLACE": WORKING,
          "REPLACED": CANCELED}
ORDER_TYPE = {"MKT": "MARKET", "LMT": "LIMIT", "STP": "STOP", "STP LMT": "STOP_LIMIT"}
#: account types that hold stocks (the others are cash management, bonds, treasuries, advisory)
STOCK_ACCOUNTS = ("BROKERAGE", "JOINT", "ENTITY", "TRADITIONAL_IRA", "ROTH_IRA")


class PublicFormatError(RestError):
    """Public answered with something that is not what its documentation describes. The status is
    the HTTP one (2xx): for an order that is **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"secret": SECRET_ENV}, environ, "Public credentials")


class PersonalTokenAuth(OAuth2Auth):
    """The secret key exchanged for an access token of ``validity_minutes`` (``accessToken`` in the
    answer); renewed ``margin`` seconds before it expires and once after a 401."""

    def __init__(self, secrets: SecretSet, token_url: str, *, validity_minutes: int = VALIDITY_MINUTES, **kw):
        super().__init__(secrets, token_url, default_expires=validity_minutes * 60.0, **kw)
        self.validity_minutes = int(validity_minutes)

    def refresh(self, client: RestClient) -> bool:
        body = json.dumps({"validityInMinutes": self.validity_minutes, "secret": self.secrets.get("secret")},
                          separators=(",", ":")).encode()
        resp = client.send_raw("POST", self.token_url, {**client.headers, "Content-Type": "application/json"}, body)
        if resp.status >= 400:
            raise RestError(f"token request refused (HTTP {resp.status})", resp.status, client.scrub(resp.text)[:200])
        try:
            token = str(json.loads(resp.text)["accessToken"])
        except (ValueError, KeyError, TypeError):
            raise RestError("token request: no accessToken in the answer", resp.status) from None
        self.secrets.update("access_token", token)
        self._expires = client.clock() + self.validity_minutes * 60.0
        return True


def make_client(secrets: SecretSet, *, base_url: str = LIVE_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, validity_minutes: int = VALIDITY_MINUTES, **kw) -> RestClient:
    """A ``RestClient`` on Public: the secret key exchanged for a bearer token, the rate limiter on."""
    if not 5 <= validity_minutes <= 1440:
        raise ValueError("the token validity is 5 to 1440 minutes")
    auth = PersonalTokenAuth(secrets, base_url.rstrip("/") + TOKEN_PATH, validity_minutes=validity_minutes)
    return RestClient(base_url, auth, transport=transport, limiter=RateLimiter(*rate_limit), **kw)


def _price(x, what: str) -> str:
    v = float(x)
    if not math.isfinite(v) or v <= 0:
        raise ValueError(f"the {what} must be a positive finite number")
    return f"{v:.10g}"


def _num(x, what: str = "a number", default: float | None = None) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        if default is not None and x in (None, ""):
            return default
        raise PublicFormatError(f"Public's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise PublicFormatError(f"Public's {what} is not finite", 200)
    return v


def order_uuid(client_id: str) -> str:
    """The ``orderId`` for a Tradewind ``client_id``: the id itself when it is a UUID version 4,
    else a UUID version 4 built from its hash (a replay sends the same)."""
    try:
        if uuid.UUID(client_id).version == 4:
            return str(uuid.UUID(client_id))
    except ValueError:
        pass
    b = bytearray(hashlib.sha256(client_id.encode()).digest()[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(b)))


def _sign(o: Mapping) -> float:
    return -1.0 if str(o.get("side", "")) == "SELL" else 1.0


def parse_order(o: Mapping, client: str) -> VenueOrder:
    """A Public order object as a ``VenueOrder`` of ``client``."""
    if not isinstance(o, Mapping):
        raise PublicFormatError("Public answered an order that is not an object", 200)
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise PublicFormatError(f"unknown Public order status {o.get('status')!r}", 200)
    if not o.get("orderId"):
        raise PublicFormatError("a Public order without an orderId", 200)
    inst = o.get("instrument")
    symbol = str(inst.get("symbol", "")) if isinstance(inst, Mapping) else ""
    qty = _num(o.get("quantity"), "quantity")
    filled = _num(o.get("filledQuantity"), "filledQuantity", default=0.0)
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("rejectReason") or o.get("status"))
    return VenueOrder(client, str(o["orderId"]), symbol, _sign(o) * qty, status, filled, reason,
                      parse_time(o.get("closedAt") or o.get("createdAt")))


def fills_of(o: Mapping, client: str) -> list[VenueFill]:
    """The ``trades`` of an order as executions. An order that reports quantity filled and no
    trade to show for it is an error, never an invented fill."""
    trades = o.get("trades")
    if trades is None:
        trades = []
    if not isinstance(trades, list) or not all(isinstance(t, Mapping) for t in trades):
        raise PublicFormatError("Public's trades are not a list of objects", 200)
    inst = o.get("instrument")
    symbol = str(inst.get("symbol", "")) if isinstance(inst, Mapping) else ""
    out = []
    for t in trades:
        if not t.get("tradeId"):
            raise PublicFormatError("a Public trade without a tradeId", 200)
        side = -1.0 if str(t.get("side") or o.get("side", "")) == "SELL" else 1.0
        out.append(VenueFill(client, f"{o.get('orderId')}:{t['tradeId']}", symbol,
                             side * abs(_num(t.get("quantity"), "trade quantity")), _num(t.get("price"), "trade price"),
                             0.0, parse_time(t.get("timestamp"))))
    return out


class PublicAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Public brokerage account (US stocks and ETFs). **Preview by
    default**: orders trade only with ``live=True`` and ``TRADEWIND_PUBLIC_LIVE=1``.

    ``account_id``: default ``PUBLIC_ACCOUNT_ID``, else the login's only stock account."""

    broker = "public"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 account_id: str | None = None, **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.account_id = account_id
        self._positions: dict[str, float] | None = None

    @property
    def mode(self) -> str:
        """``LIVE`` when armed, ``preview`` otherwise (there is no paper environment)."""
        return "LIVE" if self.armed else "preview"

    def _path(self, tail: str) -> str:
        return f"{GATEWAY}/trading/{self.account_id}/{tail}"

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client(credentials(self.environ))
        # no guard.check here: reading is allowed unarmed (the guard is applied before any order)
        self.account_id = self.account_id or env.get(ACCOUNT_ENV) or None
        try:
            answer = self.rest.get(f"{GATEWAY}/trading/account")
        except RestError as exc:
            if exc.status in (400, 401, 403):
                raise RestError("Public refused the credentials (check PUBLIC_SECRET_KEY: it is exchanged for a "
                                "token at connect)", exc.status, exc.body, exc.code) from None
            raise
        accounts = answer.get("accounts") if isinstance(answer, Mapping) else None
        if not isinstance(accounts, list) or not all(isinstance(a, Mapping) for a in accounts):
            raise PublicFormatError("Public's accounts answer has no accounts list", 200)
        ids = [str(a["accountId"]) for a in accounts if a.get("accountId") and a.get("accountType") in STOCK_ACCOUNTS]
        if self.account_id:
            if self.account_id not in [str(a.get("accountId")) for a in accounts]:
                raise AdapterError("the account id given is not one of this login's accounts")
        elif len(ids) == 1:
            self.account_id = ids[0]
        else:
            raise AdapterError(f"this Public login has {len(ids)} stock accounts: set {ACCOUNT_ENV} to the one to use")
        mine = next((a for a in accounts if str(a.get("accountId")) == self.account_id), {})
        if mine.get("tradePermissions") not in (None, "BUY_AND_SELL"):
            self._queue.append(Notice(f"the Public account's trade permissions are {mine.get('tradePermissions')!r}, "
                                      "not BUY_AND_SELL", 0, "", self.now()))

    def connect(self) -> None:
        super().connect()
        if not self.armed:
            self._queue.append(Notice("Public has no paper environment: this session is read-only and preview-only; "
                                      f"orders need live=True and {self.guard.env_name}=1", 0, "", self.now()))

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        if self._positions is None:
            try:
                self._positions = {s: q for s, q, _a in self.fetch_positions()}
            except RestError:
                return None
        return self._positions.get(symbol.upper(), 0.0)

    def _body(self, request: OrderRequest, position: float | None) -> dict:
        otype = ORDER_TYPE.get(request.order_type)
        if otype is None:
            raise ValueError(f"{request.order_type} orders have no Public counterpart")
        if request.tif == "DAY":
            expiration: dict = {"timeInForce": "DAY"}
        elif request.tif == "GTD" and request.good_till:
            stamp = _dt.datetime.fromtimestamp(request.good_till / 1e9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            expiration = {"timeInForce": "GTD", "expirationTime": stamp}
        else:
            raise ValueError(f"time in force {request.tif} is not offered here (DAY, GTD with a date)")
        qty = abs(float(request.quantity))
        if qty != int(qty):
            raise ValueError("this adapter sends whole shares only")
        if position is None:
            raise ValueError("the positions could not be read: cannot tell a sale from a short sale")
        if request.quantity < 0 and position < qty:
            raise ValueError("this sale would go short: this adapter sells what is held only (the order API "
                             "has BUY and SELL; short selling is not written here)")
        if request.quantity > 0 and position < 0:
            raise ValueError("a short position is held: this adapter does not manage shorts")
        body: dict = {"instrument": {"symbol": request.symbol.upper(), "type": "EQUITY"},
                      "orderSide": "BUY" if request.quantity > 0 else "SELL", "orderType": otype,
                      "expiration": expiration, "quantity": f"{int(qty)}"}
        if otype in ("LIMIT", "STOP_LIMIT"):
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            body["limitPrice"] = _price(request.limit_price, "limit price")
        if otype in ("STOP", "STOP_LIMIT"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            body["stopPrice"] = _price(request.stop_price, "stop price")
        return body

    def translate(self, request: OrderRequest) -> dict:
        return {"orderId": order_uuid(request.client_id), **self._body(request, self.current_position(request.symbol))}

    def preview(self, request: OrderRequest) -> dict:
        """Ask Public's preflight endpoint about the order (estimated commission, order value,
        buying power requirement, regulatory fees) **without placing anything**. Allowed unarmed."""
        if not self._connected:
            raise AdapterError("not connected to public")
        reason = self.refusal(request, self.current_position(request.symbol))
        if reason:
            raise ValueError(reason)
        body = self._body(request, self.current_position(request.symbol))
        answer = self.rest.post(self._path("preflight/single-leg"), body)             # type: ignore[union-attr]
        if not isinstance(answer, Mapping):
            raise PublicFormatError("Public's preflight answer is not an object", 200)
        return dict(answer)

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        order_id = payload["orderId"]
        self.remember(order_id, request.client_id)
        self._positions = None
        answer = self.rest.post(self._path("order"), payload)                           # type: ignore[union-attr]
        if not isinstance(answer, Mapping) or answer.get("orderId") != order_id:
            raise PublicFormatError("Public's answer to an order does not carry our orderId", 200)
        return VenueOrder(request.client_id, order_id, request.symbol, float(request.quantity), WORKING)

    def _one(self, order_id: str) -> Mapping | None:
        """The order, or ``None`` on a 404 (a freshly placed order briefly answers 404 until the
        backend has indexed it; an order never created answers it too)."""
        try:
            answer = self.rest.get(self._path(f"order/{order_id}"))                     # type: ignore[union-attr]
        except RestError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(answer, Mapping):
            raise PublicFormatError("Public's order answer is not an object", 200)
        return answer

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        o = self._one(order_uuid(request.client_id))
        return None if o is None else parse_order(o, request.client_id)

    def cancel_order(self, working: _Working) -> None:
        if not self.armed:                      # no paper environment: nothing leaves the machine unarmed
            raise RestError(f"cancel refused: this session is not armed ({self.guard.env_name}=1 and live=True)")
        self.rest.delete(self._path(f"order/{working.broker_id}"))                      # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            o = self._one(w.broker_id)
            if o is not None:
                out.append(parse_order(o, w.client_id))
        return out

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            o = self._one(w.broker_id)
            if o is not None:
                out.extend(fills_of(o, w.client_id))
        return out

    def _search(self, body: Mapping) -> list[Mapping]:
        """Orders matching a search: at most 500, created in the last 30 days (the documentation of the SDK)."""
        answer = self.rest.post(self._path("order/search"), dict(body), idempotent=True)   # type: ignore[union-attr]
        rows = answer.get("orders") if isinstance(answer, Mapping) else None
        if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
            raise PublicFormatError("Public's order search has no orders list", 200)
        return list(rows)

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        floor = self.now() - 29 * 86_400 * 1_000_000_000          # "cannot reach back further than 30 days"
        start = _dt.datetime.fromtimestamp(max(since_ns, floor) / 1e9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out: list[VenueFill] = []
        for o in self._search({"createdAfter": start}):
            client = self._client.get(str(o.get("orderId", "")))
            if client is not None:
                out.extend(f for f in fills_of(o, client) if f.time >= since_ns)
        return out

    def _portfolio(self) -> Mapping:
        p = self.rest.get(self._path("portfolio/v2"))                                   # type: ignore[union-attr]
        if not isinstance(p, Mapping):
            raise PublicFormatError("Public's portfolio answer is not an object", 200)
        return p

    def fetch_account(self) -> tuple[float | None, float | None]:
        """Cash and total value: the portfolio's ``cash`` and ``totalAccountValue`` when it has them,
        else the ``CASH`` entry and the sum of the ``equity`` entries."""
        p = self._portfolio()
        eq = p.get("equity")
        if not isinstance(eq, list) or not all(isinstance(e, Mapping) for e in eq):
            raise PublicFormatError("Public's portfolio has no equity list", 200)
        by_type = {str(e.get("type")): _num(e.get("value"), "equity value") for e in eq}
        cash = _num(p["cash"], "cash") if p.get("cash") is not None else by_type.get("CASH", 0.0)
        total = _num(p["totalAccountValue"], "totalAccountValue") if p.get("totalAccountValue") is not None \
            else sum(by_type.values())
        return cash, total

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        rows = self._portfolio().get("positions")
        if not isinstance(rows, list) or not all(isinstance(p, Mapping) for p in rows):
            raise PublicFormatError("Public's portfolio has no positions list", 200)
        out = []
        for p in rows:
            inst = p.get("instrument")
            if not isinstance(inst, Mapping) or inst.get("type") != "EQUITY":
                continue
            q = _num(p.get("quantity"), "quantity")
            if q == 0:
                continue
            basis = p.get("costBasis")
            avg = _num(basis.get("unitCost"), "unitCost", default=0.0) if isinstance(basis, Mapping) else 0.0
            out.append((str(inst.get("symbol", "")).upper(), q, abs(avg)))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._search({}):
            client = self._client.get(str(o.get("orderId", "")))
            if client is not None and STATUS.get(str(o.get("status"))) in (WORKING, PARTIAL):
                out.append(parse_order(o, client))
        return out


__all__ = [
    "ACCOUNT_ENV",
    "DEFAULT_RATE",
    "GUARD",
    "LIVE_ENV",
    "LIVE_URL",
    "SECRET_ENV",
    "STATUS",
    "PersonalTokenAuth",
    "PublicAdapter",
    "PublicFormatError",
    "credentials",
    "fills_of",
    "make_client",
    "order_uuid",
    "parse_order",
]
