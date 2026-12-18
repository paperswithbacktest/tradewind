"""TradeStation adapter: ``TradeStationAdapter`` on the v3 API (US stocks and ETFs), **experimental**.

Written from TradeStation's public documentation: the OpenAPI 3.0.3 specification that the
official documentation site publishes (``api.tradestation.com/docs/specification/``: Get
Accounts, Get Balances, Get Orders, Get Orders By Order ID, Get Historical Orders, Get
Positions, Place Order, Cancel Order) and its pages "SIM vs. LIVE", "HTTP Requests", "Rate
Limiting Overview", "Authentication Overview", "Refresh Tokens" and "Scopes"; read on
2026-12-15, the URLs are in ``CLEANROOM.md``. Never run against the real broker or its
simulator: its answers in the tests are hand-written from the specification's examples
(``tests/fixtures/tradestation``). Treat it as unvalidated until you have run it on **your
own SIM account** (``docs/brokers/tradestation.md`` lists the points to confirm there).

**Paper by default.** The base URL is the simulator, ``https://sim-api.tradestation.com/v3``
("identical to the Live API in all ways except it uses fake trading accounts"). The production
URL (``https://api.tradestation.com/v3``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_TRADESTATION_LIVE=1``.

**Secrets.** ``TRADESTATION_CLIENT_ID``, ``TRADESTATION_REFRESH_TOKEN`` and, for a standard
(Auth Code) application, ``TRADESTATION_CLIENT_SECRET``. The access token (20 minutes) is
obtained from the refresh token at ``https://signin.tradestation.com/oauth/token`` and renewed
before it expires; it is never written anywhere. Obtaining the first refresh token is the
Auth Code flow of the documentation, a browser step this package does not do for you.

**No client id comes back.** The order has an ``OrderConfirmID`` ("prevents duplicates", 22
characters at most) but the order queries do not return it, so an order cannot be found again
by our id. The adapter keeps the broker's ``OrderID`` against our id in its state file (keep
``state_path``) once it has the answer to the order. After an **ambiguous** failure it looks
for exactly one working order of the same symbol, side, quantity, type and prices opened since
the attempt; with none or several it says ``UNCONFIRMED`` and stays quiet (it never resends).

**Executions.** The order reports the cumulative executed quantity and the average price, not a
list of executions: an execution is the change since the last poll, named ``<order
id>@<cumulative quantity>``, priced from the change in the average price.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence

from .adapter import AdapterError
from .alpaca import _fixed, _plain, parse_time
from .guards import RateLimiter, RiskLimits
from .messages import Notice, OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    HttpResponse,
    ModeGuard,
    OAuth2Auth,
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

PAPER_URL = "https://sim-api.tradestation.com/v3"
LIVE_URL = "https://api.tradestation.com/v3"
TOKEN_URL = "https://signin.tradestation.com/oauth/token"
CLIENT_ID_ENV = "TRADESTATION_CLIENT_ID"
CLIENT_SECRET_ENV = "TRADESTATION_CLIENT_SECRET"
REFRESH_ENV = "TRADESTATION_REFRESH_TOKEN"
ACCOUNT_ENV = "TRADESTATION_ACCOUNT_ID"
LIVE_ENV = "TRADEWIND_TRADESTATION_LIVE"
GUARD = ModeGuard("tradestation", (PAPER_URL,), (LIVE_URL,))
ACCESS_SECONDS = 20 * 60                      # "Access tokens are valid for 20 minutes"

#: calls a minute: our own ceiling, under the documented quotas (320 requests per 5 minutes for
#: accounts, orders, balances and positions; ``X-RateLimit-*`` headers); a 429 is waited out
DEFAULT_RATE = (60, 60.0)
_HASHED = re.compile(r"tw[0-9a-f]{20}")
_BATCH = 50                                   # "1 to 50 Order IDs can be specified" (Get Orders By Order ID)

#: order status ("Get Orders", the Status description) -> the reduced status. ``FLP`` (partial
#: fill, UROut) is filed by the documentation under Filled, but its remainder is gone: it is
#: closed as cancelled with what was executed. An unknown status is an error.
_OPEN = ("ACK", "ASS", "BRC", "BRF", "BRO", "CHG", "CND", "COR", "CSN", "DIS", "DOA", "DON", "ECN", "EXE", "LAT",
         "OPN", "OSO", "OTHER", "PLA", "REC", "RJC", "RPD", "RSN", "STP", "STT", "SUS", "UCN")
STATUS = {**{s: WORKING for s in _OPEN}, "FPR": PARTIAL, "FLL": FILLED, "FLP": CANCELED, "CAN": CANCELED,
          "EXP": EXPIRED, "OUT": CANCELED, "RJR": CANCELED, "SCN": CANCELED, "TSC": CANCELED, "UCH": CANCELED,
          "REJ": REJECTED}
ORDER_TYPE = {"MKT": "Market", "LMT": "Limit", "STP": "StopMarket", "STP LMT": "StopLimit"}
DURATION = {"DAY": "DAY", "GTC": "GTC", "IOC": "IOC", "FOK": "FOK"}


class TradeStationFormatError(RestError):
    """TradeStation answered with something that is not what its specification describes. The
    status is the HTTP one (2xx): for an order that is **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    """Client id and refresh token; the client secret when the application has one."""
    env = os.environ if environ is None else environ
    s = SecretSet.from_env({"client_id": CLIENT_ID_ENV, "refresh_token": REFRESH_ENV}, env, "TradeStation credentials")
    if env.get(CLIENT_SECRET_ENV):
        s.update("client_secret", env[CLIENT_SECRET_ENV])
    return s


def error_keys_transport(inner: Callable | None = None) -> Callable:
    """The error body is ``{"Error": ..., "Message": ...}``: a copy under the lower-case names
    the shared client reads, so the broker's own words reach the message."""
    inner = inner or urllib_transport

    def transport(method, url, headers, body, timeout):
        resp = _as_response(inner(method, url, headers, body, timeout))
        if resp.status == 429 and not any(k.lower() == "retry-after" for k in resp.headers):
            # "X-RateLimit-Reset: the time, in seconds, until the rate limit fully resets" (a duration, not a date)
            reset = next((v for k, v in resp.headers.items() if k.lower() == "x-ratelimit-reset"), None)
            try:
                resp = HttpResponse(429, resp.text, {**dict(resp.headers), "Retry-After": f"{float(reset):g}"})
            except (TypeError, ValueError):
                pass
        if resp.status >= 400:
            try:
                data = json.loads(resp.text)
            except ValueError:
                return resp
            if isinstance(data, dict) and ("Message" in data or "Error" in data):
                data = {**data, **{k.lower(): v for k, v in data.items() if k in ("Message", "Error")}}
                return HttpResponse(resp.status, json.dumps(data), resp.headers)
        return resp

    return transport


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, token_url: str = TOKEN_URL, **kw) -> RestClient:
    """A ``RestClient`` on TradeStation: OAuth2 refresh token (a form body, a 20-minute access
    token), the rate limiter on, the error keys understood."""
    auth = OAuth2Auth(secrets, token_url, default_expires=ACCESS_SECONDS)
    return RestClient(base_url, auth, transport=error_keys_transport(transport), limiter=RateLimiter(*rate_limit), **kw)


def _price(x, what: str) -> str:
    v = float(x)
    if not math.isfinite(v) or v <= 0:
        raise ValueError(f"the {what} must be a positive finite number")
    return _plain(_fixed(v, 10))        # plain digits, never ``1e-05``


def _num(x, what: str = "a number", default: float | None = None) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        if default is not None and x in (None, ""):
            return default
        raise TradeStationFormatError(f"TradeStation's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise TradeStationFormatError(f"TradeStation's {what} is not finite", 200)
    return v


def listing(answer, key: str) -> list[Mapping]:
    """``{"Orders": [...], "Errors": [...]}`` as the list under ``key``. An ``Errors`` entry for
    the account asked is an error, never an empty list."""
    if not isinstance(answer, Mapping):
        raise TradeStationFormatError(f"TradeStation answered {type(answer).__name__}, not an object, for {key}", 200)
    rows = answer.get(key)
    if rows is None and not answer.get("Errors"):
        rows = []
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        raise TradeStationFormatError(f"TradeStation's {key} is not a list of objects", 200)
    return list(rows)


def _errors(answer, account: str | None = None) -> list[str]:
    """The ``Errors`` of an answer as text; with ``account``, only those that name it (or no
    account): the documentation's example lists one for another account, which is not ours."""
    errs = answer.get("Errors") if isinstance(answer, Mapping) else None
    return [f"{e.get('Error', '')}: {e.get('Message', '')}" for e in errs or []
            if isinstance(e, Mapping) and (account is None or not e.get("AccountID") or account in str(e["AccountID"]).split(","))]


def _leg(o: Mapping) -> Mapping:
    legs = o.get("Legs")
    if not isinstance(legs, list) or len(legs) != 1 or not isinstance(legs[0], Mapping):
        raise TradeStationFormatError("a TradeStation order without exactly one leg", 200)
    return legs[0]


def _sign(leg: Mapping) -> float:
    return -1.0 if str(leg.get("BuyOrSell", "")).lower().startswith("sell") else 1.0


def exec_id(order_id: str, cum_qty: float) -> str:
    return f"{order_id}@{cum_qty:.10g}"


def parse_order(o: Mapping, client: str) -> VenueOrder:
    """A TradeStation order object as a ``VenueOrder`` of ``client``."""
    if not isinstance(o, Mapping):
        raise TradeStationFormatError("TradeStation answered an order that is not an object", 200)
    status = STATUS.get(str(o.get("Status", "")))
    if status is None:
        raise TradeStationFormatError(f"unknown TradeStation order status {o.get('Status')!r}", 200)
    if o.get("OrderID") in (None, ""):
        raise TradeStationFormatError("a TradeStation order without an OrderID", 200)
    leg = _leg(o)
    qty = _num(leg.get("QuantityOrdered"), "QuantityOrdered")
    filled = _num(leg.get("ExecQuantity"), "ExecQuantity", default=0.0)
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("RejectReason") or o.get("StatusDescription") or o.get("Status"))
    return VenueOrder(client, str(o["OrderID"]), str(leg.get("Symbol", "")), _sign(leg) * qty, status, filled, reason,
                      parse_time(o.get("ClosedDateTime") or o.get("OpenedDateTime")))


class TradeStationAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a TradeStation brokerage account (US stocks and ETFs), SIM by default.

    ``rest``: a ``RestClient`` (tests give one on a fake transport); default: built from the
    environment on the SIM URL. ``account_id``: default ``TRADESTATION_ACCOUNT_ID``, else the
    login's only active cash or margin account. ``live``: with ``TRADEWIND_TRADESTATION_LIVE=1``
    the production URL is accepted and orders trade for real."""

    broker = "tradestation"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")
    MAX_PAGES = 10

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 account_id: str | None = None, **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.account_id = account_id
        self._positions: dict[str, float] | None = None
        self._ledger: dict[str, list[VenueFill]] = {}
        self._sent_at: dict[str, int] = {}

    def _path(self, tail: str) -> str:
        return f"/brokerage/accounts/{self.account_id}/{tail}"

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        self.account_id = self.account_id or env.get(ACCOUNT_ENV) or None
        try:
            accounts = listing(self.rest.get("/brokerage/accounts"), "Accounts")
        except RestError as exc:
            if exc.status in (400, 401, 403):
                raise RestError("TradeStation refused the credentials (check the refresh token, the client id, "
                                "the scopes ReadAccount and Trade, and that the token belongs to this environment)",
                                exc.status, exc.body, exc.code) from None
            raise
        usable = [a for a in accounts if a.get("AccountID") and a.get("AccountType") in ("Cash", "Margin")
                  and a.get("Status", "Active") == "Active"]
        ids = [str(a["AccountID"]) for a in usable]
        if self.account_id:
            if self.account_id not in [str(a.get("AccountID")) for a in accounts]:
                raise AdapterError("the account id given is not one of this login's accounts")
        elif len(ids) == 1:
            self.account_id = ids[0]
        else:
            raise AdapterError(f"this TradeStation login has {len(ids)} active cash or margin accounts: "
                               f"set {ACCOUNT_ENV} to the one to use")
        mine = next((a for a in accounts if str(a.get("AccountID")) == self.account_id), {})
        if mine.get("AccountType") not in ("Cash", "Margin"):
            raise AdapterError("this adapter trades equity accounts (Cash or Margin), not "
                               f"{mine.get('AccountType')!r}")
        if mine.get("Status", "Active") != "Active":
            self._queue.append(Notice(f"the TradeStation account is {mine.get('Status')!r}, not Active", 0, "", self.now()))

    # -- naming ------------------------------------------------------------------------------
    def confirm_id(self, client_id: str) -> str:
        """The ``OrderConfirmID`` sent: at most 22 characters, deterministic (a replay sends the same)."""
        return client_id if _HASHED.fullmatch(client_id) else client_token(client_id, "tw", 20)

    def client_of(self, order_id) -> str | None:
        return self._client.get(str(order_id or ""))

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
            raise ValueError(f"{request.order_type} orders have no TradeStation counterpart")
        duration = DURATION.get(request.tif)
        if duration is None:
            raise ValueError(f"time in force {request.tif} is not offered here (DAY, GTC, IOC, FOK)")
        qty = abs(float(request.quantity))
        if qty != int(qty):
            raise ValueError("this adapter sends whole shares only")
        position = self.current_position(request.symbol)
        if position is None:
            raise ValueError("the positions could not be read: cannot tell SELL from SELLSHORT")
        if request.quantity > 0:
            if position < 0 and qty > -position:
                raise ValueError("this buy would cover the short and go long: send two orders")
            action = "BUYTOCOVER" if position < 0 else "BUY"
        else:
            if 0 < position < qty:
                raise ValueError("this sale would close the long and go short: send two orders")
            action = "SELL" if position > 0 else "SELLSHORT"
        body: dict = {"AccountID": self.account_id, "Symbol": request.symbol.upper(), "Quantity": f"{int(qty)}",
                      "OrderType": otype, "TradeAction": action, "TimeInForce": {"Duration": duration},
                      "Route": "Intelligent", "OrderConfirmID": self.confirm_id(request.client_id)}
        if otype in ("Limit", "StopLimit"):
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            body["LimitPrice"] = _price(request.limit_price, "limit price")
        if otype in ("StopMarket", "StopLimit"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            body["StopPrice"] = _price(request.stop_price, "stop price")
        return body

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self._positions = None
        self._sent_at[request.client_id] = self.now()
        answer = self.rest.post("/orderexecution/orders", payload)          # type: ignore[union-attr]
        if not isinstance(answer, Mapping):
            raise TradeStationFormatError("TradeStation's answer to an order is not an object", 200)
        placed = [o for o in answer.get("Orders") or [] if isinstance(o, Mapping)]
        errors = _errors(answer)
        if errors and not placed:                # "Errors": the order failed ("Order failed. Reason: ...")
            held = self._held(request, errors)
            if held is not None:
                return held
            return VenueOrder(request.client_id, "", request.symbol, float(request.quantity), REJECTED,
                              reason=self.rest.scrub("; ".join(errors))[:300])   # type: ignore[union-attr]
        if len(placed) != 1 or placed[0].get("OrderID") in (None, ""):
            raise TradeStationFormatError("TradeStation's answer to an order has no single OrderID", 200)
        order_id = str(placed[0]["OrderID"])
        try:
            self.remember(order_id, request.client_id)
        except OSError as exc:        # the order is placed: never report it as lost because the state file failed
            self._queue.append(Notice(f"order {order_id} placed but the state file could not be written ({type(exc).__name__}): "
                                      "it will not be recognised as ours after a restart", 0, request.client_id, self.now()))
            self._client[order_id] = request.client_id
        return VenueOrder(request.client_id, order_id, request.symbol, float(request.quantity), WORKING)

    def _held(self, request: OrderRequest, errors: Sequence[str]) -> VenueOrder | None:
        """An order that this very ``client_id`` already placed, when the answer to a new send is an
        error: the ``OrderConfirmID`` repeats ("prevents duplicates"), so a replay (a restart that sends
        the same order, a retry after a time-out the broker had in fact taken) is refused as a duplicate
        and must not be reported as a rejection of an order that is working. Known by our state file
        (``OrderID`` against ``client_id``); failing that, when the refusal says it is a duplicate, by
        matching, as after an ambiguous failure. (The wording of that refusal is not in the specification:
        the match on "duplicate" is an assumption, documented in docs/brokers/tradestation.md.)"""
        known = next((oid for oid, cid in self._client.items() if cid == request.client_id), None)
        if known is not None:
            rows = [o for o in self._by_ids([known]) if str(o.get("OrderID")) == known]
            # only the same order: an old client id taken again by a new session (the numbers start
            # over) names another order, whose state must not stand for the refused one
            if rows and self._same(rows[0], request):
                return parse_order(rows[0], request.client_id)
        if any("duplicate" in e.lower() for e in errors):
            return self.recover(request)
        return None

    def _today(self) -> list[Mapping]:
        """Today's orders and the open ones (at most 600 unpaginated, then pages by ``NextToken``)."""
        out: list[Mapping] = []
        params: dict = {"pageSize": 600}
        for _ in range(self.MAX_PAGES):
            answer = self.rest.get(self._path("orders"), params)             # type: ignore[union-attr]
            out.extend(listing(answer, "Orders"))
            token = answer.get("NextToken") if isinstance(answer, Mapping) else None
            if not token:
                break
            params = {"pageSize": 600, "nextToken": token}
        return out

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: exactly one order today, of an id we do not know, with the
        symbol, side, quantity, type and prices of the request, opened since the attempt. None
        or several: not found (the caller says UNCONFIRMED; nothing is resent)."""
        since = (self._sent_at.get(request.client_id, self.now()) - 120 * 1_000_000_000)
        found = []
        for o in self._today():
            if str(o.get("OrderID")) in self._client or parse_time(o.get("OpenedDateTime")) < since:
                continue
            if self._same(o, request):
                found.append(o)
        if len(found) != 1:
            return None
        v = parse_order(found[0], request.client_id)
        self.remember(v.broker_id, request.client_id)
        return v

    def _same(self, o: Mapping, request: OrderRequest) -> bool:
        """Whether an order row is the request's: symbol, side, quantity, type and prices."""
        leg = _leg(o)
        have = (str(leg.get("Symbol", "")).upper(), _sign(leg) < 0, _num(leg.get("QuantityOrdered")),
                str(o.get("OrderType")), _num(o.get("LimitPrice"), default=0.0), _num(o.get("StopPrice"), default=0.0))
        return have == self.translate_for_match(request)

    def translate_for_match(self, request: OrderRequest) -> tuple:
        return (request.symbol.upper(), request.quantity < 0, abs(float(request.quantity)),
                ORDER_TYPE.get(request.order_type, ""), float(request.limit_price or 0.0), float(request.stop_price or 0.0))

    def cancel_order(self, working: _Working) -> None:
        self.rest.delete(f"/orderexecution/orders/{working.broker_id}")      # type: ignore[union-attr]

    def _by_ids(self, ids: Sequence[str]) -> list[Mapping]:
        out: list[Mapping] = []
        for i in range(0, len(ids), _BATCH):
            chunk = ",".join(ids[i:i + _BATCH])
            out.extend(listing(self.rest.get(self._path(f"orders/{chunk}")), "Orders"))   # type: ignore[union-attr]
        return out

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        by_id = {w.broker_id: w for w in working}
        return [parse_order(o, by_id[str(o["OrderID"])].client_id) for o in self._by_ids(list(by_id))
                if str(o.get("OrderID")) in by_id]

    def _fills_of(self, o: Mapping, client: str) -> list[VenueFill]:
        oid = str(o["OrderID"])
        leg = _leg(o)
        cum = _num(leg.get("ExecQuantity"), "ExecQuantity", default=0.0)
        led = self._ledger.setdefault(oid, [])
        done = sum(abs(f.quantity) for f in led)
        if cum > done + 1e-9:
            notional = _num(o.get("FilledPrice"), "FilledPrice", default=0.0) * cum - sum(abs(f.quantity) * f.price for f in led)
            price = notional / (cum - done)
            if not price > 0:
                price = _num(leg.get("ExecutionPrice"), "ExecutionPrice", default=0.0) or _num(o.get("FilledPrice"), default=0.0)
            if not price > 0:
                raise TradeStationFormatError(f"order {oid}: {cum:g} executed but no fill price", 200)
            led.append(VenueFill(client, exec_id(oid, cum), str(leg.get("Symbol", "")), _sign(leg) * (cum - done), price,
                                 0.0, parse_time(o.get("ClosedDateTime") or o.get("OpenedDateTime"))))
        return list(led)

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        by_id = {w.broker_id: w for w in working}
        out: list[VenueFill] = []
        for o in self._by_ids(list(by_id)):
            if str(o.get("OrderID")) in by_id:
                out.extend(self._fills_of(o, by_id[str(o["OrderID"])].client_id))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        since = _dt.datetime.fromtimestamp(since_ns / 1e9, _dt.timezone.utc).date().isoformat()
        rows = list(self._today())
        params: dict = {"since": since, "pageSize": 600}
        for _ in range(self.MAX_PAGES):
            answer = self.rest.get(self._path("historicalorders"), params)     # type: ignore[union-attr]
            rows.extend(listing(answer, "Orders"))
            token = answer.get("NextToken") if isinstance(answer, Mapping) else None
            if not token:
                break
            params = {"since": since, "pageSize": 600, "nextToken": token}
        seen: set[str] = set()
        out: list[VenueFill] = []
        for o in rows:
            oid = str(o.get("OrderID"))
            client = self.client_of(oid)
            if client is None or oid in seen:
                continue
            seen.add(oid)
            out.extend(f for f in self._fills_of(o, client) if f.time >= since_ns)
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        answer = self.rest.get(self._path("balances"))                        # type: ignore[union-attr]
        rows = listing(answer, "Balances")
        if len(rows) != 1 or "CashBalance" not in rows[0] or "Equity" not in rows[0]:
            raise TradeStationFormatError("TradeStation's balances lack CashBalance or Equity for the account", 200)
        return _num(rows[0]["CashBalance"], "CashBalance"), _num(rows[0]["Equity"], "Equity")

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        answer = self.rest.get(self._path("positions"))                       # type: ignore[union-attr]
        if _errors(answer, self.account_id):
            raise TradeStationFormatError("TradeStation reported an error for the account's positions: "
                                          + "; ".join(_errors(answer, self.account_id))[:200], 200)
        out = []
        for p in listing(answer, "Positions"):
            if p.get("AssetType") != "STOCK":
                continue                      # options and futures are not the equity sleeve's
            q = _num(p.get("Quantity"), "Quantity")          # "negative for short positions"
            if q == 0:
                continue
            out.append((str(p.get("Symbol", "")).upper(), q, abs(_num(p.get("AveragePrice"), "AveragePrice", default=0.0))))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._today():
            client = self.client_of(o.get("OrderID"))
            if client is not None and STATUS.get(str(o.get("Status"))) in (WORKING, PARTIAL):
                out.append(parse_order(o, client))
        return out


__all__ = ["ACCOUNT_ENV", "CLIENT_ID_ENV", "CLIENT_SECRET_ENV", "DEFAULT_RATE", "GUARD", "LIVE_ENV", "LIVE_URL",
           "PAPER_URL", "REFRESH_ENV", "STATUS", "TOKEN_URL", "TradeStationAdapter", "TradeStationFormatError",
           "credentials", "error_keys_transport", "exec_id", "listing", "make_client", "parse_order"]
