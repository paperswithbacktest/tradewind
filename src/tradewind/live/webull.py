"""Webull adapter: ``WebullAdapter`` on the OpenAPI Trading API (US stocks and ETFs), **experimental**.

Written from Webull's public documentation, which the developer site serves as Markdown pages
(``developer.webull.com/apis/llms.txt`` lists them): "Authentication Overview", "Signature" (with
its worked example), "Token", "SDKs and Tools" (the hosts), "Trading API Overview / Stocks / FAQ",
and the reference pages Account List, Account Balance, Account Positions, Place Order, Cancel
Order, Replace Order, Open Orders, Order Detail, Order History; read on 2026-12-15, the URLs are
in ``CLEANROOM.md``. Never run against Webull or its test environment: its answers in the tests
are hand-written from those pages (``tests/fixtures/webull``), and the signature is checked
against the documentation's worked example. Treat it as unvalidated until you have run it on
**your own test-environment account** (``docs/brokers/webull.md``).

**Paper by default.** The base URL is the test environment, ``https://api.sandbox.webull.com``.
The production URL (``https://api.webull.com``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_WEBULL_LIVE=1``. The documentation says
production credentials do not work in the test environment, and vice versa.

**Secrets.** ``WEBULL_APP_KEY`` and ``WEBULL_APP_SECRET`` (the secret only computes the
signature: it is never sent), and, when two-factor authentication is on for the key,
``WEBULL_ACCESS_TOKEN`` (a token already verified in the Webull app, sent as ``x-access-token``;
this adapter does not create tokens: the verification is a step in the app).

**Signature.** HMAC-SHA256 over the path, the query, the signing headers and the body's SHA-256,
exactly as the "Signature" page describes (``signature`` below is checked on its worked example).

**Client order id.** ``client_order_id`` (32 characters at most, "unique per account") is a
deterministic hash of the engine's id (``tw`` + 24 hex digits: the pages give no allowed
characters). Order detail and cancellation are by this id, so it is also the broker id here.
After an ambiguous failure the order is looked up by it; "Order not present" (HTTP 417,
``OPENAPI_PARAM_ERR``) means it was never created.

**Executions.** The order reports the cumulative ``filled_quantity`` and the average
``filled_price``, not a list of executions: an execution is the change since the last poll,
named ``<client order id>@<cumulative quantity>``, priced from the change in the average.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import re
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence

from .adapter import AdapterError
from .alpaca import parse_time
from .guards import RateLimiter, RiskLimits
from .messages import OrderRequest
from .rest import (
    CANCELED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    HmacAuth,
    HttpResponse,
    ModeGuard,
    PreparedRequest,
    RestBrokerAdapter,
    RestClient,
    RestError,
    SecretSet,
    VenueFill,
    VenueOrder,
    _as_response,
    _Working,
    client_token,
    urllib_transport,
)

PAPER_URL = "https://api.sandbox.webull.com"
LIVE_URL = "https://api.webull.com"
KEY_ENV = "WEBULL_APP_KEY"
SECRET_ENV = "WEBULL_APP_SECRET"
TOKEN_ENV = "WEBULL_ACCESS_TOKEN"
ACCOUNT_ENV = "WEBULL_ACCOUNT_ID"
LIVE_ENV = "TRADEWIND_WEBULL_LIVE"
GUARD = ModeGuard("webull", (PAPER_URL,), (LIVE_URL,))

#: calls and seconds: the tightest limit of the Trading API overview (2/2s for the balance,
#: positions, open orders, order detail and history endpoints), applied to every call
DEFAULT_RATE = (2, 2.0)
_HASHED = re.compile(r"tw[0-9a-f]{24}")
#: the order statuses of "Order Detail" -> the reduced status; an unknown one is an error
STATUS = {"PENDING": WORKING, "SUBMITTED": WORKING, "PARTIAL_FILLED": PARTIAL, "FILLED": FILLED,
          "CANCELLED": CANCELED, "FAILED": REJECTED}
ORDER_TYPE = {"MKT": "MARKET", "LMT": "LIMIT", "STP": "STOP_LOSS", "STP LMT": "STOP_LOSS_LIMIT"}
TIF = {"DAY": "DAY", "GTC": "GTC"}
#: account classes that are not a stock account (Account List)
NOT_STOCK = ("CRYPTO", "FUTURES", "EVENTS_CASH")
_SIGNING = ("x-app-key", "x-signature-algorithm", "x-signature-version", "x-signature-nonce", "x-timestamp", "host")


class WebullFormatError(RestError):
    """Webull answered with something that is not what its documentation describes. The status is
    the HTTP one (2xx): for an order that is **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    env = os.environ if environ is None else environ
    s = SecretSet.from_env({"app_key": KEY_ENV, "app_secret": SECRET_ENV}, env, "Webull credentials")
    if env.get(TOKEN_ENV):
        s.update("access_token", env[TOKEN_ENV])
    return s


def signature(path: str, query: Mapping[str, str], body: str | None, *, app_key: str, app_secret: str, host: str,
              timestamp: str, nonce: str, algorithm: str = "HMAC-SHA256", version: str = "1.0") -> str:
    """The ``x-signature`` of a request (the "Signature" page: the three steps).

    Query parameters and the signing headers are merged and sorted by name into ``name=value``
    pairs joined by ``&``; with a body, ``&`` and the upper-case SHA-256 of the body follow the
    path; the whole string is URL-encoded; the key is the secret followed by ``&``."""
    signing = {"x-app-key": app_key, "x-timestamp": timestamp, "x-signature-algorithm": algorithm,
               "x-signature-version": version, "x-signature-nonce": nonce, "host": host}
    merged = {**query, **signing}
    str1 = "&".join(f"{k}={merged[k]}" for k in sorted(merged))
    str3 = f"{path}&{str1}"
    if body:
        str3 += "&" + hashlib.sha256(body.encode("utf-8")).hexdigest().upper()
    digest = hmac.new(f"{app_secret}&".encode(), urllib.parse.quote(str3, safe="").encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def make_signer(nonce: Callable[[], str] = lambda: uuid.uuid4().hex) -> Callable:
    """The ``HmacAuth`` signer: the headers of one request (a fresh nonce each time)."""

    def sign(request: PreparedRequest, secrets: SecretSet, now: float) -> dict:
        stamp = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        n = nonce()
        body = request.body.decode("utf-8") if request.body else None
        query = dict(urllib.parse.parse_qsl(request.query, keep_blank_values=True))
        host = urllib.parse.urlsplit(request.url).netloc
        headers = {"x-app-key": secrets.get("app_key"), "x-timestamp": stamp, "x-signature-algorithm": "HMAC-SHA256",
                   "x-signature-version": "1.0", "x-signature-nonce": n, "x-version": "v3",
                   "x-signature": signature(request.path, query, body, app_key=secrets.get("app_key"),
                                            app_secret=secrets.get("app_secret"), host=host, timestamp=stamp, nonce=n)}
        if secrets.get("access_token"):
            headers["x-access-token"] = secrets.get("access_token")
        return headers

    return sign


def error_code_transport(inner: Callable | None = None) -> Callable:
    """The error body is ``{"error_code": ..., "message": ...}``: the code is put in front of the
    message the shared client reads (``OPENAPI_PARAM_ERR: Order not present``)."""
    inner = inner or urllib_transport

    def transport(method, url, headers, body, timeout):
        resp = _as_response(inner(method, url, headers, body, timeout))
        if resp.status >= 400:
            try:
                data = json.loads(resp.text)
            except ValueError:
                return resp
            if isinstance(data, dict) and isinstance(data.get("error_code"), str) and isinstance(data.get("message"), str):
                data = {**data, "message": f"{data['error_code']}: {data['message']}"}
                return HttpResponse(resp.status, json.dumps(data), resp.headers)
        return resp

    return transport


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, nonce: Callable[[], str] | None = None, **kw) -> RestClient:
    """A ``RestClient`` on Webull: signed requests, the rate limiter on, error codes in messages."""
    signer = make_signer(nonce) if nonce is not None else make_signer()
    return RestClient(base_url, HmacAuth(secrets, signer), transport=error_code_transport(transport),
                      limiter=RateLimiter(*rate_limit), **kw)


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
        raise WebullFormatError(f"Webull's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise WebullFormatError(f"Webull's {what} is not finite", 200)
    return v


def exec_id(client_order_id: str, cum_qty: float) -> str:
    return f"{client_order_id}@{cum_qty:.10g}"


def order_of(combo, client_order_id: str | None = None) -> Mapping:
    """The one order of a combo object (``{"client_order_id", "orders": [...]}``): a NORMAL order
    has exactly one; anything else is an error."""
    if not isinstance(combo, Mapping) or not isinstance(combo.get("orders"), list):
        raise WebullFormatError("Webull's order answer has no orders list", 200)
    orders = [o for o in combo["orders"] if isinstance(o, Mapping)]
    if client_order_id is not None:
        orders = [o for o in orders if o.get("client_order_id") == client_order_id]
    if len(orders) != 1:
        raise WebullFormatError(f"Webull's order answer holds {len(orders)} matching orders, not one", 200)
    return orders[0]


def parse_order(o: Mapping, client: str) -> VenueOrder:
    """A Webull order object (one element of ``orders``) as a ``VenueOrder`` of ``client``. The
    broker id is the ``client_order_id``: detail and cancellation are asked by it."""
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise WebullFormatError(f"unknown Webull order status {o.get('status')!r}", 200)
    if not o.get("client_order_id"):
        raise WebullFormatError("a Webull order without a client_order_id", 200)
    sign = -1.0 if str(o.get("side", "")) in ("SELL", "SHORT") else 1.0
    return VenueOrder(client, str(o["client_order_id"]), str(o.get("symbol", "")),
                      sign * _num(o.get("total_quantity"), "total_quantity"), status,
                      _num(o.get("filled_quantity"), "filled_quantity", default=0.0),
                      "FAILED: the order did not go through (no reason in the schema)" if status == REJECTED else
                      ("cancelled" if status == CANCELED else ""),
                      parse_time(o.get("filled_time_at") or o.get("place_time_at")))


class WebullAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Webull account (US stocks and ETFs), the test environment by default.

    ``account_id``: the ``account_id`` of the Account List (not the number shown in the app);
    default ``WEBULL_ACCOUNT_ID``, else the login's only stock account."""

    broker = "webull"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")
    MAX_PAGES = 20

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 account_id: str | None = None, **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.account_id = account_id
        self._positions: dict[str, float] | None = None
        self._ledger: dict[str, list[VenueFill]] = {}

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        self.account_id = self.account_id or env.get(ACCOUNT_ENV) or None
        try:
            accounts = self.rest.get("/trading/accounts/list")
        except RestError as exc:
            if exc.status in (401, 403):
                raise RestError("Webull refused the credentials (check the App Key and Secret of THIS environment: "
                                "production credentials do not work in the test environment, and vice versa; with "
                                "two-factor authentication on, WEBULL_ACCESS_TOKEN must hold a verified token)",
                                exc.status, exc.body, exc.code) from None
            raise
        if not isinstance(accounts, list) or not all(isinstance(a, Mapping) for a in accounts):
            raise WebullFormatError("Webull's account list is not a list of objects", 200)
        ids = [str(a["account_id"]) for a in accounts if a.get("account_id") and a.get("account_class") not in NOT_STOCK]
        if self.account_id:
            if self.account_id not in [str(a.get("account_id")) for a in accounts]:
                raise AdapterError("the account id given is not one of this login's accounts (use the account_id "
                                   "of the account list, not the account number shown in the Webull app)")
        elif len(ids) == 1:
            self.account_id = ids[0]
        else:
            raise AdapterError(f"this Webull login has {len(ids)} stock accounts: set {ACCOUNT_ENV} to the one to use")

    # -- naming ------------------------------------------------------------------------------
    def token_of(self, client_id: str) -> str:
        """The ``client_order_id`` sent: ``tw`` and 24 hex digits, deterministic (a replay sends the same)."""
        return client_id if _HASHED.fullmatch(client_id) else client_token(client_id)

    def client_of(self, token) -> str | None:
        token = str(token or "")
        known = self._client.get(token)
        if known is not None:
            return known
        return token if _HASHED.fullmatch(token) else None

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
            raise ValueError(f"{request.order_type} orders have no Webull counterpart")
        tif = TIF.get(request.tif)
        if tif is None:
            raise ValueError(f"time in force {request.tif} is not offered for stock orders here (DAY, GTC)")
        qty = abs(float(request.quantity))
        if qty != int(qty):
            raise ValueError("this adapter sends whole shares only (Webull's fractional orders are market, day, core)")
        position = self.current_position(request.symbol)
        if position is None:
            raise ValueError("the positions could not be read: cannot tell SELL from SHORT")
        if request.quantity > 0:
            if position < 0 and qty > -position:
                raise ValueError("this buy would cover the short and go long: send two orders")
            side = "BUY"
        else:
            if 0 < position < qty:
                raise ValueError("this sale would close the long and go short: send two orders")
            side = "SELL" if position > 0 else "SHORT"
        order: dict = {"client_order_id": self.token_of(request.client_id), "combo_type": "NORMAL",
                       "symbol": request.symbol.upper(), "instrument_type": "EQUITY", "market": "US",
                       "order_type": otype, "quantity": f"{int(qty)}", "support_trading_session": "CORE",
                       "side": side, "time_in_force": tif, "entrust_type": "QTY"}
        if otype in ("LIMIT", "STOP_LOSS_LIMIT"):
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            order["limit_price"] = _price(request.limit_price, "limit price")
        if otype in ("STOP_LOSS", "STOP_LOSS_LIMIT"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            order["stop_price"] = _price(request.stop_price, "stop price")
        return {"account_id": self.account_id, "new_orders": [order]}

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        token = payload["new_orders"][0]["client_order_id"]
        self.remember(token, request.client_id)
        self._positions = None
        answer = self.rest.post("/trading/orders/place", payload)           # type: ignore[union-attr]
        if not isinstance(answer, Mapping) or answer.get("client_order_id") != token or not answer.get("order_id"):
            raise WebullFormatError("Webull's answer to an order does not carry our client_order_id and an order_id", 200)
        return VenueOrder(request.client_id, token, request.symbol, float(request.quantity), WORKING)

    def _detail(self, token: str) -> Mapping | None:
        """The order of this ``client_order_id``, or ``None`` for "Order not present" (never created)."""
        try:
            combo = self.rest.get("/trading/orders/get", {"account_id": self.account_id,     # type: ignore[union-attr]
                                                          "client_order_id": token})
        except RestError as exc:
            if exc.status == 417 and "order not present" in exc.body.lower() + str(exc).lower():
                return None
            raise
        return order_of(combo, token)

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: the order asked by our ``client_order_id``."""
        o = self._detail(self.token_of(request.client_id))
        if o is None:
            return None
        same = (str(o.get("symbol", "")).upper() == request.symbol.upper()
                and (str(o.get("side", "")) in ("SELL", "SHORT")) == (request.quantity < 0)
                and abs(_num(o.get("total_quantity")) - abs(float(request.quantity))) < 1e-9)
        return parse_order(o, request.client_id) if same else None

    def cancel_order(self, working: _Working) -> None:
        self.rest.post("/trading/orders/cancel", {"account_id": self.account_id,          # type: ignore[union-attr]
                                                  "client_order_id": working.broker_id})

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            o = self._detail(w.broker_id)
            if o is not None:
                out.append(parse_order(o, w.client_id))
        return out

    def _fills_of(self, o: Mapping, client: str) -> list[VenueFill]:
        token = str(o["client_order_id"])
        cum = _num(o.get("filled_quantity"), "filled_quantity", default=0.0)
        led = self._ledger.setdefault(token, [])
        done = sum(abs(f.quantity) for f in led)
        if cum > done + 1e-9:
            notional = _num(o.get("filled_price"), "filled_price", default=0.0) * cum - sum(abs(f.quantity) * f.price for f in led)
            price = notional / (cum - done)
            if not price > 0:
                price = _num(o.get("filled_price"), default=0.0)
            if not price > 0:
                raise WebullFormatError(f"order {token}: {cum:g} filled but no fill price", 200)
            sign = -1.0 if str(o.get("side", "")) in ("SELL", "SHORT") else 1.0
            led.append(VenueFill(client, exec_id(token, cum), str(o.get("symbol", "")), sign * (cum - done), price, 0.0,
                                 parse_time(o.get("filled_time_at"))))
        return list(led)

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            o = self._detail(w.broker_id)
            if o is not None:
                out.extend(self._fills_of(o, w.client_id))
        return out

    def _pages(self, path: str, params: Mapping) -> list[Mapping]:
        """The orders of a paginated listing (``data`` holds combos, ``pagination_key`` the next page)."""
        out: list[Mapping] = []
        query = dict(params)
        for _ in range(self.MAX_PAGES):
            answer = self.rest.get(path, query)                                 # type: ignore[union-attr]
            data = answer.get("data") if isinstance(answer, Mapping) else None
            if not isinstance(data, list) or not all(isinstance(c, Mapping) for c in data):
                raise WebullFormatError("Webull's order listing has no data list", 200)
            for combo in data:
                orders = combo.get("orders")
                if not isinstance(orders, list) or not all(isinstance(o, Mapping) for o in orders):
                    raise WebullFormatError("Webull's order listing holds a combo without an orders list", 200)
                out.extend(orders)
            key = answer.get("pagination_key")
            if not key:
                break
            query["pagination_key"] = key
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        start = _dt.datetime.fromtimestamp(since_ns / 1e9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        end = _dt.datetime.fromtimestamp(self.now() / 1e9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows = self._pages("/trading/orders/historical-orders/list",
                           {"account_id": self.account_id, "start_time": start, "end_time": end})
        rows += self._pages("/trading/orders/open-orders/list", {"account_id": self.account_id})
        seen: set[str] = set()
        out: list[VenueFill] = []
        for o in rows:
            token = str(o.get("client_order_id", ""))
            client = self.client_of(token)
            if client is None or token in seen:
                continue
            seen.add(token)
            out.extend(f for f in self._fills_of(o, client) if f.time >= since_ns)
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        b = self.rest.get("/trading/assets/balances/get", {"account_id": self.account_id})   # type: ignore[union-attr]
        if not isinstance(b, Mapping) or "total_cash_balance" not in b or "total_net_liquidation_value" not in b:
            raise WebullFormatError("Webull's balances lack total_cash_balance or total_net_liquidation_value", 200)
        if b.get("total_asset_currency", "USD") != "USD":
            raise WebullFormatError(f"Webull's balances are in {b.get('total_asset_currency')!r}, not USD", 200)
        return _num(b["total_cash_balance"], "total_cash_balance"), _num(b["total_net_liquidation_value"],
                                                                         "total_net_liquidation_value")

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        rows = self.rest.get("/trading/assets/positions/list", {"account_id": self.account_id})   # type: ignore[union-attr]
        if not isinstance(rows, list) or not all(isinstance(p, Mapping) for p in rows):
            raise WebullFormatError("Webull's positions are not a list of objects", 200)
        out = []
        for p in rows:
            if p.get("instrument_type") != "EQUITY":
                continue
            q = _num(p.get("quantity"), "quantity")
            if q == 0:
                continue
            out.append((str(p.get("symbol", "")).upper(), q, abs(_num(p.get("cost_price"), "cost_price", default=0.0))))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._pages("/trading/orders/open-orders/list", {"account_id": self.account_id}):
            client = self.client_of(o.get("client_order_id"))
            if client is not None and STATUS.get(str(o.get("status"))) in (WORKING, PARTIAL):
                out.append(parse_order(o, client))
        return out


__all__ = ["ACCOUNT_ENV", "DEFAULT_RATE", "GUARD", "KEY_ENV", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "SECRET_ENV",
           "STATUS", "TOKEN_ENV", "WebullAdapter", "WebullFormatError", "credentials", "error_code_transport",
           "exec_id", "make_client", "make_signer", "order_of", "parse_order", "signature"]
