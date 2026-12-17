"""Tastytrade adapter: ``TastytradeAdapter`` on the REST API (US stocks and ETFs), **experimental**.

Written from Tastytrade's public documentation (developer.tastytrade.com, read on 2026-12-13:
OAuth2 authentication, Sandbox, Orders & Order Types, Order Lifecycle, "Place an equity order",
"Idempotency & retries", "Rate limits & backoff", "Error handling", Accounts & Customers, the
Search Orders, Submit Order, Get Account Balances and List Account Positions references and the
orders and balances OpenAPI files; the URLs are in ``CLEANROOM.md``). Never run against
Tastytrade or its sandbox: its answers in the tests are hand-written from those pages. Treat it
as unvalidated until you have run it on **your own sandbox account**
(``docs/brokers/tastytrade.md``).

**Paper by default.** The base URL is the sandbox, ``https://api.cert.tastyworks.com`` (orders
go to a market simulator; the environment is reset every 24 hours). The production URL
(``https://api.tastyworks.com``) is refused unless the adapter is built with ``live=True``
**and** the environment holds ``TRADEWIND_TASTYTRADE_LIVE=1``. Sandbox and production use
separate OAuth applications: a token of one fails on the other.

**Secrets.** ``TASTYTRADE_CLIENT_SECRET`` and ``TASTYTRADE_REFRESH_TOKEN`` (a personal OAuth
grant: the refresh token does not expire and is not rotated); ``TASTYTRADE_CLIENT_ID`` is
optional. The 15-minute access token is fetched with ``POST /oauth/token`` (a JSON body) and
renewed before it expires. Every request carries ``User-Agent: tradewind/<version>``, which the
API requires.

**Client order id.** ``external-identifier`` is echoed back but **not enforced**: "the API does
not deduplicate submissions". After an ambiguous failure the adapter looks for it in today's
orders and never resends.
"""

from __future__ import annotations

import datetime as _dt
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence

from .. import __version__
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
    client_token,
)

PAPER_URL = "https://api.cert.tastyworks.com"
LIVE_URL = "https://api.tastyworks.com"
SECRET_ENV = "TASTYTRADE_CLIENT_SECRET"
REFRESH_ENV = "TASTYTRADE_REFRESH_TOKEN"
CLIENT_ID_ENV = "TASTYTRADE_CLIENT_ID"
ACCOUNT_ENV = "TASTYTRADE_ACCOUNT_NUMBER"
LIVE_ENV = "TRADEWIND_TASTYTRADE_LIVE"
GUARD = ModeGuard("tastytrade", (PAPER_URL,), (LIVE_URL,))
USER_AGENT = f"tradewind/{__version__}"
ACCESS_SECONDS = 15 * 60

#: calls a minute: no REST quota is published ("reasonable thresholds"); the rate-limit guide
#: suggests a client-side ceiling, this one is well under its 50 a second
DEFAULT_RATE = (120, 60.0)
_EXT_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_HASHED = re.compile(r"tw[0-9a-f]{24}")

#: order status (Order Lifecycle) -> the reduced status; an unknown one is an error
STATUS = {
    "Received": WORKING, "Routed": WORKING, "In Flight": WORKING, "Live": WORKING, "Cancel Requested": WORKING,
    "Replace Requested": WORKING, "Contingent": WORKING, "Filled": FILLED, "Cancelled": CANCELED,
    "Expired": EXPIRED, "Rejected": REJECTED, "Removed": CANCELED, "Partially Removed": CANCELED,
}
ORDER_TYPE = {"MKT": "Market", "LMT": "Limit", "STP": "Stop", "STP LMT": "Stop Limit"}
TIF = {"DAY": "Day", "GTC": "GTC", "IOC": "IOC"}


class TastytradeFormatError(RestError):
    """Tastytrade answered with something its documentation does not describe (HTTP 2xx): on an
    order, **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    env = os.environ if environ is None else environ
    s = SecretSet.from_env({"client_secret": SECRET_ENV, "refresh_token": REFRESH_ENV}, env, "Tastytrade credentials")
    if env.get(CLIENT_ID_ENV):
        s.update("client_id", env[CLIENT_ID_ENV])
    return s


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Tastytrade: OAuth2 refresh (JSON body, 15-minute token), the required
    ``User-Agent``, the rate limiter on."""
    auth = OAuth2Auth(secrets, base_url.rstrip("/") + "/oauth/token", json_body=True, default_expires=ACCESS_SECONDS)
    return RestClient(base_url, auth, transport=transport, limiter=RateLimiter(*rate_limit),
                      headers={"User-Agent": USER_AGENT}, **kw)


def _num(x, what: str) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise TastytradeFormatError(f"Tastytrade's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise TastytradeFormatError(f"Tastytrade's {what} is not finite", 200)
    return v


def data_of(answer, what: str) -> Mapping:
    if not isinstance(answer, Mapping) or not isinstance(answer.get("data"), Mapping):
        raise TastytradeFormatError(f"Tastytrade's answer to {what} has no data object", 200)
    return answer["data"]


def items_of(answer, what: str) -> list[Mapping]:
    items = data_of(answer, what).get("items")
    if not isinstance(items, list) or not all(isinstance(i, Mapping) for i in items):
        raise TastytradeFormatError(f"Tastytrade's {what} has no items list", 200)
    return list(items)


def _leg(o: Mapping) -> Mapping:
    legs = o.get("legs")
    if not isinstance(legs, list) or len(legs) != 1 or not isinstance(legs[0], Mapping):
        raise TastytradeFormatError("a Tastytrade order without exactly one leg", 200)
    return legs[0]


def _sign(leg: Mapping) -> float:
    return -1.0 if str(leg.get("action", "")).startswith("Sell") else 1.0


def parse_order(o: Mapping, client: str) -> VenueOrder:
    if not isinstance(o, Mapping):
        raise TastytradeFormatError("Tastytrade answered an order that is not an object", 200)
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise TastytradeFormatError(f"unknown Tastytrade order status {o.get('status')!r}", 200)
    if o.get("id") in (None, ""):
        raise TastytradeFormatError("a Tastytrade order without an id", 200)
    leg = _leg(o)
    qty = _num(leg.get("quantity"), "quantity")
    remaining = _num(leg.get("remaining-quantity", qty), "remaining-quantity")
    filled = max(0.0, qty - remaining)
    if status == WORKING and filled > 0:
        status = PARTIAL
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("reject-reason") or o.get("status"))
    return VenueOrder(client, str(o["id"]), str(leg.get("symbol", "")), _sign(leg) * qty, status, filled, reason,
                      parse_time(o.get("updated-at") or o.get("received-at")))


def fills_of(o: Mapping, client: str) -> list[VenueFill]:
    leg = _leg(o)
    out = []
    for f in leg.get("fills") or []:
        if not isinstance(f, Mapping):
            raise TastytradeFormatError("a Tastytrade fill that is not an object", 200)
        fid = f.get("fill-id") or f.get("ext-exec-id")
        if not fid:
            raise TastytradeFormatError("a Tastytrade fill without a fill-id", 200)
        out.append(VenueFill(client, f"{o.get('id')}:{fid}", str(leg.get("symbol", "")),
                             _sign(leg) * _num(f.get("quantity"), "fill quantity"), _num(f.get("fill-price"), "fill-price"),
                             0.0, parse_time(f.get("filled-at"))))
    return out


class TastytradeAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Tastytrade account (US stocks and ETFs), sandbox by default.

    ``account_number``: default ``TASTYTRADE_ACCOUNT_NUMBER``, else the login's only account."""

    broker = "tastytrade"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")
    MAX_PAGES = 20

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 account_number: str | None = None, own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.account_number = account_number
        self.own_prefixes = tuple(own_prefixes)
        self._positions: dict[str, float] | None = None

    def _path(self, tail: str) -> str:
        return f"/accounts/{self.account_number}/{tail}"

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        self.account_number = self.account_number or env.get(ACCOUNT_ENV) or None
        try:
            items = items_of(self.rest.get("/customers/me/accounts"), "the accounts")
        except RestError as exc:
            if exc.status in (400, 401, 403):
                raise RestError("Tastytrade refused the credentials: a wrong or deleted grant, the grant of the other "
                                "environment (sandbox and production are separate applications), or too many failed "
                                "logins (an IP block of about eight hours)", exc.status, exc.body, exc.code) from None
            raise
        numbers = [str(i["account"].get("account-number")) for i in items
                   if isinstance(i.get("account"), Mapping) and i["account"].get("account-number")]
        if self.account_number:
            if self.account_number not in numbers:
                raise AdapterError("the account number given is not one of this login's accounts")
        elif len(numbers) == 1:
            self.account_number = numbers[0]
        else:
            raise AdapterError(f"this Tastytrade login has {len(numbers)} accounts: set {ACCOUNT_ENV} to the one to use")

    # -- naming ------------------------------------------------------------------------------
    def client_of(self, token) -> str | None:
        token = str(token or "")
        known = self._client.get(token)
        if known is not None:
            return known
        if token.startswith(self.own_prefixes) or _HASHED.fullmatch(token):
            return token
        return None

    def token_of(self, client_id: str) -> str:
        """The ``external-identifier`` sent (the pages give no allowed set: letters, digits,
        ``.``, ``_``, ``-`` up to 64, else a hash)."""
        return client_id if _EXT_ID.fullmatch(client_id) else client_token(client_id)

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        if self._positions is None:
            try:
                self._positions = {s: q for s, q, _a in self.fetch_positions()}
            except RestError:
                return None
        return self._positions.get(symbol.upper(), 0.0)

    def translate(self, request: OrderRequest) -> dict:
        otype = ORDER_TYPE.get(request.order_type)
        if otype is None:
            raise ValueError(f"{request.order_type} orders have no Tastytrade counterpart")
        tif = TIF.get(request.tif)
        if tif is None:
            raise ValueError(f"time in force {request.tif} is not offered here (Day, GTC, IOC)")
        qty = abs(float(request.quantity))
        if qty != int(qty):
            raise ValueError("Tastytrade equity orders are in whole shares")
        position = self.current_position(request.symbol)
        if position is None:
            raise ValueError("the positions could not be read: cannot choose the opening or closing action")
        if request.quantity > 0:
            if position < 0 and qty > -position:
                raise ValueError("this buy would cover the short and go long: send two orders")
            action = "Buy to Close" if position < 0 else "Buy to Open"
        else:
            if 0 < position < qty:
                raise ValueError("this sale would close the long and go short: send two orders")
            action = "Sell to Close" if position > 0 else "Sell to Open"
        body: dict = {"time-in-force": tif, "order-type": otype, "source": "tradewind",
                      "external-identifier": self.token_of(request.client_id),
                      "legs": [{"instrument-type": "Equity", "symbol": request.symbol.upper(), "quantity": int(qty),
                                "action": action}]}
        if otype in ("Limit", "Stop Limit"):
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            body["price"] = f"{float(request.limit_price):.10g}"
            body["price-effect"] = "Debit" if request.quantity > 0 else "Credit"
        if otype in ("Stop", "Stop Limit"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            body["stop-trigger"] = f"{float(request.stop_price):.10g}"
        return body

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["external-identifier"], request.client_id)
        self._positions = None
        data = data_of(self.rest.post(self._path("orders"), payload), "an order")     # type: ignore[union-attr]
        order = data.get("order")
        if not isinstance(order, Mapping) or order.get("id") in (None, ""):
            raise TastytradeFormatError("Tastytrade's answer to an order has no order id", 201)
        v = parse_order(order, request.client_id)
        v.symbol = request.symbol
        return v

    def _live(self) -> list[Mapping]:
        return items_of(self.rest.get(self._path("orders/live")), "today's orders")    # type: ignore[union-attr]

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: today's orders searched for our ``external-identifier``."""
        token = self.token_of(request.client_id)
        for o in self._live():
            if o.get("external-identifier") == token:
                v = parse_order(o, request.client_id)
                same = (v.symbol.upper() == request.symbol.upper() and (v.quantity < 0) == (request.quantity < 0)
                        and abs(abs(v.quantity) - abs(float(request.quantity))) < 1e-9)
                return v if same else None
        return None

    def cancel_order(self, working: _Working) -> None:
        self.rest.delete(self._path(f"orders/{working.broker_id}"))            # type: ignore[union-attr]

    def _one(self, w: _Working) -> Mapping:
        return data_of(self.rest.get(self._path(f"orders/{w.broker_id}")), "an order")   # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        return [parse_order(self._one(w), w.client_id) for w in working]

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            out.extend(fills_of(self._one(w), w.client_id))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        start = _dt.datetime.fromtimestamp(since_ns / 1e9, _dt.timezone.utc).date().isoformat()
        out: list[VenueFill] = []
        for page in range(self.MAX_PAGES):
            answer = self.rest.get(self._path("orders"), {"start-date": start, "per-page": 200,    # type: ignore[union-attr]
                                                          "page-offset": page, "sort": "Asc"})
            items = items_of(answer, "the orders")
            for o in items:
                client = self.client_of(o.get("external-identifier"))
                if client is not None:
                    out.extend(f for f in fills_of(o, client) if f.time >= since_ns)
            pages = answer.get("pagination") if isinstance(answer, Mapping) else None
            total = pages.get("total-pages") if isinstance(pages, Mapping) else None
            if not items or not isinstance(total, int) or page + 1 >= total:
                break
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        b = data_of(self.rest.get(self._path("balances")), "the balances")    # type: ignore[union-attr]
        if "cash-balance" not in b or "net-liquidating-value" not in b:
            raise TastytradeFormatError("Tastytrade's balances lack cash-balance or net-liquidating-value", 200)
        if b.get("currency", "USD") != "USD":
            self._queue.append(Notice(f"the Tastytrade balance is in {b.get('currency')}, read as USD", 0, "", self.now()))
        return _num(b["cash-balance"], "cash-balance"), _num(b["net-liquidating-value"], "net-liquidating-value")

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        out = []
        for p in items_of(self.rest.get(self._path("positions")), "the positions"):     # type: ignore[union-attr]
            q = _num(p.get("quantity"), "quantity")
            direction = str(p.get("quantity-direction", ""))
            if q == 0 or direction == "Zero":
                continue
            if direction not in ("Long", "Short"):
                raise TastytradeFormatError(f"unknown quantity-direction {direction!r}", 200)
            q = -abs(q) if direction == "Short" else abs(q)
            out.append((str(p.get("symbol", "")).upper(), q, abs(_num(p.get("average-open-price") or 0, "average-open-price"))))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._live():
            client = self.client_of(o.get("external-identifier"))
            if client is not None and STATUS.get(str(o.get("status"))) == WORKING:
                out.append(parse_order(o, client))
        return out


__all__ = ["ACCOUNT_ENV", "CLIENT_ID_ENV", "DEFAULT_RATE", "GUARD", "LIVE_ENV", "LIVE_URL", "PAPER_URL",
           "REFRESH_ENV", "SECRET_ENV", "STATUS", "USER_AGENT", "TastytradeAdapter", "TastytradeFormatError",
           "credentials", "data_of", "fills_of", "items_of", "make_client", "parse_order"]
