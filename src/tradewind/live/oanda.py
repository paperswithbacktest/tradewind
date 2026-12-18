"""OANDA adapter: ``OandaAdapter`` on the v20 REST API (forex, metals, CFDs), **experimental**.

Written from OANDA's public documentation: the v20 REST reference at developer.oanda.com (the
Development Guide, Authentication, Troubleshooting & Errors, Best Practices, and the Account,
Order, Transaction and Pricing endpoint pages with their examples) and the OpenAPI (Swagger 2.0)
description OANDA publishes at github.com/oanda/v20-openapi (MIT licence, v3.0.25); read on
2026-12-18, the URLs and the SHA-256 are in ``CLEANROOM.md``. Never run against the real broker
or its practice environment: its answers in the tests are hand-written from those pages
(``tests/fixtures/oanda``). Treat it as unvalidated until you have run it on **your own fxTrade
Practice account** (``docs/brokers/oanda.md`` lists the points to confirm there).

**Practice by default.** The base URL is ``https://api-fxpractice.oanda.com``. The production
URL (``https://api-fxtrade.oanda.com``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_OANDA_LIVE=1``. The daily run has no way
to ask for it.

**Secrets.** Read only from ``OANDA_API_TOKEN`` (the personal access token, sent as a Bearer
token) and ``OANDA_ACCOUNT_ID`` (when absent and the token sees exactly one account, that one is
used), redacted in ``repr`` and scrubbed from every error.

**Units are signed** (a negative number of units sells). Units are cut toward zero to the
instrument's ``tradeUnitsPrecision`` and prices are put on its ``displayPrecision`` (a buy limit
rounds down, a sell limit up, a stop to the nearest), as plain decimals (never ``5e-05``), because
OANDA rejects more precision than the instrument allows (``UNITS_PRECISION_EXCEEDED``,
``PRICE_PRECISION_EXCEEDED``).

**Idempotence.** Every order carries ``clientExtensions.id``; OANDA refuses a second order with the
same id (``CLIENT_ORDER_ID_ALREADY_EXISTS``) and an order is read back with the specifier
``@<id>``. An ambiguous failure (a time-out, a cut answer) is therefore settled by looking the id
up, never by sending again.

**Executions** are the ``ORDER_FILL`` transactions of an order, named by their transaction id
(the same from a poll and from a full sync, so a fill seen twice is one execution).
"""

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from .adapter import AdapterError
from .alpaca import _fixed, _plain, parse_time
from .guards import RateLimiter, RiskLimits
from .messages import Notice, OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    WORKING,
    HmacAuth,
    ModeGuard,
    RestBrokerAdapter,
    RestClient,
    RestError,
    SecretSet,
    VenueFill,
    VenueOrder,
    _Working,
    client_token,
)

PAPER_URL = "https://api-fxpractice.oanda.com"
LIVE_URL = "https://api-fxtrade.oanda.com"
TOKEN_ENV = "OANDA_API_TOKEN"
ACCOUNT_ENV = "OANDA_ACCOUNT_ID"
LIVE_ENV = "TRADEWIND_OANDA_LIVE"
GUARD = ModeGuard("oanda", (PAPER_URL,), (LIVE_URL,))

#: the Development Guide gives 120 requests a second per IP (excess answered 429) and the Best
#: Practices page recommends 100; the lower one
DEFAULT_RATE = (100, 1.0)
#: a client id the adapter sends as it is: the characters of a path segment (it is read back in the
#: URL as ``@<id>``) and a conservative length (no limit is stated in the pages read)
_SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_HASHED = re.compile(r"tw[0-9a-f]{24}")
ORDER_FILL = "ORDER_FILL"
#: ``orderCreateTransaction.rejectReason`` that means "this very id is already held"
DUPLICATE = "CLIENT_ORDER_ID_ALREADY_EXISTS"

#: Order.state -> the reduced status (Order definitions: PENDING, FILLED, TRIGGERED, CANCELLED)
STATE = {"PENDING": WORKING, "TRIGGERED": WORKING, "FILLED": FILLED, "CANCELLED": CANCELED}
ORDER_TYPE = {"MKT": "MARKET", "LMT": "LIMIT", "STP": "STOP", "STP LMT": "STOP"}
#: order types OANDA lists for a pending order we can have sent; the others are not ours
OUR_TYPES = frozenset({"MARKET", "LIMIT", "STOP"})


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    """The token (required) and the account id (optional: one account is found from the token)."""
    import os

    env = os.environ if environ is None else environ
    if not env.get(TOKEN_ENV):
        raise AdapterError(f"OANDA credentials missing: set {TOKEN_ENV} in the environment "
                           f"(and {ACCOUNT_ENV}, unless the token sees one account only)")
    return SecretSet(token=env[TOKEN_ENV], account=env.get(ACCOUNT_ENV, ""))


def _bearer(request, secrets: SecretSet, now: float) -> dict:
    return {"Authorization": f"Bearer {secrets.get('token')}", "Accept-Datetime-Format": "RFC3339"}


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on OANDA: a Bearer token, RFC 3339 timestamps, the rate limiter on."""
    return RestClient(base_url, HmacAuth(secrets, _bearer), transport=transport,
                      limiter=RateLimiter(*rate_limit), **kw)


def norm(symbol: str) -> str:
    """A symbol with no separator (``EUR_USD``, ``EUR/USD`` and ``EURUSD`` are one instrument)."""
    return symbol.upper().replace("/", "").replace("_", "").replace("-", "")


def _num(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class InstrumentInfo:
    """What an order on an instrument must respect (``GET /v3/accounts/{id}/instruments``)."""

    name: str                           # EUR_USD
    pip_location: int = -4              # the pip is 10 ** pipLocation
    display_precision: int = 5          # decimals of a price
    units_precision: int = 0            # decimals of a number of units (tradeUnitsPrecision)
    minimum_units: Decimal = Decimal(1)
    maximum_units: Decimal | None = None
    kind: str = "CURRENCY"

    @classmethod
    def parse(cls, d: Mapping) -> InstrumentInfo:
        def dec(x, default=None):
            try:
                return Decimal(str(x)) if x not in (None, "") else default
            except ArithmeticError:
                return default

        return cls(str(d.get("name", "")), int(d.get("pipLocation", -4)), int(d.get("displayPrecision", 5)),
                   int(d.get("tradeUnitsPrecision", 0)), dec(d.get("minimumTradeSize"), Decimal(1)),
                   dec(d.get("maximumOrderUnits")), str(d.get("type", "CURRENCY")))

    @property
    def pip(self) -> Decimal:
        return Decimal(1).scaleb(self.pip_location)


def units_text(quantity: float, info: InstrumentInfo) -> str:
    """The signed ``units`` string: cut toward zero to ``tradeUnitsPrecision`` (more decimals are
    ``UNITS_PRECISION_EXCEEDED``), a plain decimal, a minus sign for a sale, never an exponent.
    ``ValueError`` below the minimum trade size or above the maximum order size."""
    try:
        if not isinstance(quantity, (int, float)) or not math.isfinite(quantity):
            raise ValueError(f"{quantity!r} is not a quantity")
        q = _fixed(abs(quantity)).quantize(Decimal(1).scaleb(-info.units_precision), rounding=ROUND_DOWN)
    except (InvalidOperation, OverflowError):                    # more digits than a decimal context holds: not a quantity
        raise ValueError(f"{str(quantity)[:30]} units of {info.name} is not a quantity OANDA could take") from None
    if q <= 0 or q < info.minimum_units:
        raise ValueError(f"{abs(quantity):g} units of {info.name} is under the minimum trade size "
                         f"{info.minimum_units} (units precision {info.units_precision})")
    if info.maximum_units is not None and q > info.maximum_units:
        raise ValueError(f"{q} units of {info.name} is over the maximum order size {info.maximum_units}")
    return ("-" if quantity < 0 else "") + _plain(q)


def price_text(price: float, info: InstrumentInfo, what: str, side: str | None = None) -> str:
    """A limit, stop or bound price on the instrument's ``displayPrecision`` (more decimals are
    ``PRICE_PRECISION_EXCEEDED``), **once** (one rounding of the exact decimal). The direction is the
    prudent one for a limit: a buy limit goes **down** and a sell limit **up**, so the order never reaches
    past the price the strategy gave; ``side=None`` (a stop price) goes to the nearest. Float noise below
    12 significant digits is not a price (``1.1000000000000001`` is ``1.1``). A plain decimal."""
    try:
        if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            raise ValueError(f"the {what} must be a positive finite number")
        exact = _fixed(price)
    except OverflowError:                              # an int past a float
        raise ValueError(f"the {what} must be a positive finite number") from None
    tick = Decimal(1).scaleb(-info.display_precision)
    try:
        if side is None:
            p = exact.quantize(tick, rounding=ROUND_HALF_UP)
        else:
            p = exact.quantize(tick, rounding=ROUND_DOWN if side == "buy" else ROUND_CEILING)
    except (InvalidOperation, OverflowError):
        raise ValueError(f"the {what} {str(price)[:30]} is not a price OANDA could take") from None
    if p <= 0:
        raise ValueError(f"the {what} {str(price)[:30]} rounds to nothing at {info.name}'s precision")
    return _plain(p)


def _rfc3339(ns: int) -> str:
    """An RFC 3339 UTC stamp with nine decimals (the ``Accept-Datetime-Format`` the client asks for)."""
    import datetime as _dt

    d = _dt.datetime.fromtimestamp(int(ns) // 1_000_000_000, tz=_dt.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ns) % 1_000_000_000:09d}Z"


def _gtd_time(ns: int) -> str:
    return _rfc3339(int(ns) // 1_000_000_000 * 1_000_000_000)


def order_body(req: OrderRequest, instrument: InstrumentInfo, token: str) -> dict:
    """``POST /v3/accounts/{id}/orders``'s body for a generic request. ``ValueError`` for what OANDA
    cannot do. A stop-limit is a ``STOP`` with ``priceBound`` (the worst price it may fill at, "if the
    market gaps and crosses through both the price and the priceBound, the Stop Order will be
    cancelled instead of being filled")."""
    if req.order_type not in ORDER_TYPE:
        raise ValueError(f"{req.order_type} orders have no OANDA counterpart")
    kind = ORDER_TYPE[req.order_type]
    side = "buy" if req.quantity > 0 else "sell"
    order: dict = {"type": kind, "instrument": instrument.name, "units": units_text(req.quantity, instrument)}
    if kind == "MARKET":
        if req.tif not in ("DAY", "GTC", "IOC", "FOK"):
            raise ValueError(f"time in force {req.tif} is not offered for a market order (FOK or IOC)")
        order["timeInForce"] = "IOC" if req.tif == "IOC" else "FOK"
    else:
        if req.tif == "GTD":
            if not req.good_till:
                raise ValueError("a GTD order needs good_till")
            order["timeInForce"], order["gtdTime"] = "GTD", _gtd_time(req.good_till)
        elif req.tif in ("DAY", "GTC", "IOC", "FOK"):
            order["timeInForce"] = {"DAY": "GFD", "GTC": "GTC", "IOC": "IOC", "FOK": "FOK"}[req.tif]
        else:
            raise ValueError(f"time in force {req.tif} is not offered for orders at OANDA")
        if kind == "LIMIT":
            if req.limit_price is None:
                raise ValueError("LMT needs a limit price")
            order["price"] = price_text(req.limit_price, instrument, "limit price", side)
        else:
            if req.stop_price is None:
                raise ValueError(f"{req.order_type} needs a stop price")
            order["price"] = price_text(req.stop_price, instrument, "stop price")
            if req.order_type == "STP LMT":
                if req.limit_price is None:
                    raise ValueError("STP LMT needs a limit price")
                order["priceBound"] = price_text(req.limit_price, instrument, "limit price", side)
    order["positionFill"] = "DEFAULT"
    if kind != "MARKET":
        order["triggerCondition"] = "DEFAULT"
    order["clientExtensions"] = {"id": token}
    return {"order": order}


def _tx_id(x) -> str:
    return "" if x in (None, "") else str(x)


class OandaAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on an OANDA v20 account (forex, metals, CFDs), practice by default.

    ``rest``: a ``RestClient`` (tests give one on a fake transport); default: built from the
    environment's token on the practice URL. ``live``: with ``TRADEWIND_OANDA_LIVE=1``, the
    production URL is accepted and orders trade for real. ``account_id``: overrides
    ``OANDA_ACCOUNT_ID``. ``symbols``: the names the strategy trades, so positions come back under
    them (default: the instrument without its underscore, ``EURUSD``)."""

    broker = "oanda"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 symbols=(), account_id: str = "", own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.own_prefixes = tuple(own_prefixes)
        self.account_id = account_id
        self.instruments: dict[str, InstrumentInfo] = {}
        self._by_norm: dict[str, str] = {}
        self._names: dict[str, str] = {norm(s): s for s in symbols}
        self._positions: dict[str, float] = {}
        self._order_cache: dict[str, Mapping] = {}
        self._fills: dict[str, VenueFill | None] = {}            # transaction id -> the fill it is
        self._fills_of: dict[str, dict[str, VenueFill]] = {}     # order id -> its fills by transaction id
        self._cursor: str = ""                                   # the last transaction id read by the fill scan
        self._cancel_reason: dict[str, str] = {}
        self._replaced = 0
        self.hedging = False

    # -- connection --------------------------------------------------------------------------
    @property
    def _acct(self) -> str:
        return f"/v3/accounts/{urllib.parse.quote(self.account_id, safe='')}"

    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        secrets = self.rest.auth.secrets                                    # type: ignore[union-attr]
        if not self.account_id:
            self.account_id = secrets.get("account")
        if not self.account_id:
            found = [str(a.get("id")) for a in (self.rest.get("/v3/accounts") or {}).get("accounts", [])
                     if isinstance(a, Mapping)]
            if len(found) != 1:
                raise AdapterError(f"the token sees {len(found)} OANDA accounts: set {ACCOUNT_ENV} to one of them")
            self.account_id = found[0]
        secrets.update("account", self.account_id)                           # scrubbed from every message too
        acct = (self.rest.get(f"{self._acct}/summary") or {}).get("account") or {}
        if acct.get("currency"):
            self.currency = str(acct["currency"]).upper()
        self.hedging = bool(acct.get("hedgingEnabled"))
        self._cursor = _tx_id(acct.get("lastTransactionID"))
        if self.hedging:
            self._queue.append(Notice("the account has hedging enabled: positions are reported net, and an "
                                      "order may open a trade instead of reducing one; use a non-hedging "
                                      "account for a netted strategy", 0, "", self.now()))
        self.load_instruments()

    def load_instruments(self) -> dict[str, InstrumentInfo]:
        """The account's tradeable instruments (``GET /v3/accounts/{id}/instruments``): precision,
        minimum size, maximum order size."""
        rows = (self.rest.get(f"{self._acct}/instruments") or {}).get("instruments") or []   # type: ignore[union-attr]
        self.instruments = {}
        for r in rows:
            if isinstance(r, Mapping) and r.get("name"):
                info = InstrumentInfo.parse(r)
                self.instruments[info.name] = info
        self._by_norm = {norm(n): n for n in self.instruments}
        return self.instruments

    # -- naming ------------------------------------------------------------------------------
    def instrument_of(self, symbol: str) -> InstrumentInfo:
        """The instrument ``symbol`` names (``EURUSD``, ``EUR/USD``, ``EUR_USD``)."""
        name = self._by_norm.get(norm(symbol))
        if name is None:
            raise ValueError(f"OANDA has no instrument {symbol!r} on this account")
        return self.instruments[name]

    def name_of(self, instrument: str) -> str:
        return self._names.get(norm(instrument), norm(instrument))

    def client_of(self, token: str) -> str | None:
        """Our client id of a ``clientExtensions.id``: from the state file, else (the file lost
        or older than the order) by the shape of the ids this package sends."""
        known = self._client.get(token)
        if known is not None:
            return known
        if token.startswith(self.own_prefixes) or _HASHED.fullmatch(token):
            return token
        return None

    def token_of(self, client_id: str) -> str:
        """The ``clientExtensions.id`` sent: the engine's id when it is safe in a path and short, else a
        deterministic hash of it."""
        return client_id if _SAFE_ID.fullmatch(client_id) else client_token(client_id)

    # -- hooks -------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        if not self._positions:
            try:
                self._positions = {norm(s): q for s, q, _a in self.fetch_positions()}
            except RestError:
                return None
        return self._positions.get(norm(symbol), 0.0)

    def translate(self, request: OrderRequest) -> dict:
        info = self.instrument_of(request.symbol)
        self._names.setdefault(norm(request.symbol), request.symbol)
        return order_body(request, info, self.token_of(request.client_id))

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        token = payload["order"]["clientExtensions"]["id"]
        self.remember(token, request.client_id)
        self._positions = {}                                   # stale once an order is out
        try:
            answer = self.rest.post(f"{self._acct}/orders", payload) or {}        # type: ignore[union-attr]
        except RestError as exc:
            reject = _reject_of(exc)
            if reject == DUPLICATE:
                # the id is already held: this very order, sent again (a replay, a retry after a time-out
                # the broker had taken). Adopt it; the same id on another order is a refusal.
                found = self.recover(request)
                if found is not None:
                    return found
            if reject:
                raise RestError(f"{exc} [{reject}]", exc.status, exc.body, exc.code) from None
            raise
        if not isinstance(answer, Mapping):
            raise RestError("OANDA answered an order that is not an object", 0)
        created = answer.get("orderCreateTransaction") or {}
        fill = answer.get("orderFillTransaction") or {}
        cancel = answer.get("orderCancelTransaction") or {}
        order_id = _tx_id(created.get("id") or fill.get("orderID") or cancel.get("orderID"))
        if not order_id:
            raise RestError("OANDA answered an order without an order id", 0)
        sign = -1.0 if _num(created.get("units") or payload["order"]["units"]) < 0 else 1.0
        units = abs(_num(created.get("units") or payload["order"]["units"]))
        instrument = str(created.get("instrument") or payload["order"]["instrument"])
        filled = abs(_num(fill.get("units"))) if fill else 0.0
        if fill:
            self._note(order_id, self._fill_of(fill, request.client_id))
        if cancel:
            status, reason = CANCELED, str(cancel.get("reason") or "cancelled")
        elif fill and filled >= units - 1e-9:
            status, reason = FILLED, ""
        else:
            status, reason = WORKING, ""
        return VenueOrder(request.client_id, order_id, self.name_of(instrument), sign * units, status, filled,
                          reason, parse_time(created.get("time")))

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: the order read back by its client id (``@<id>``)."""
        token = self.token_of(request.client_id)
        try:
            got = self.rest.get(f"{self._acct}/orders/@{urllib.parse.quote(token, safe='')}")  # type: ignore[union-attr]
        except RestError as exc:
            if exc.status == 404:
                return None
            raise
        o = (got or {}).get("order") if isinstance(got, Mapping) else None
        if not isinstance(o, Mapping):
            return None
        # an id used before (a new session counting from 1 again) names an old order: it is ours only if
        # it is the same order
        name = self._by_norm.get(norm(request.symbol))
        same = (name is not None and o.get("instrument") == name
                and abs(_num(o.get("units")) - float(request.quantity)) <= 1e-9 * max(1.0, abs(request.quantity)))
        if not same:
            return None
        return self._venue_order(o)

    def cancel_order(self, working: _Working) -> None:
        try:
            self.rest.request("PUT", f"{self._acct}/orders/{urllib.parse.quote(working.broker_id, safe='')}/cancel",
                              idempotent=True)                 # type: ignore[union-attr]
        except RestError as exc:
            if exc.status != 404:                              # 404: no such pending order (already done)
                raise

    def replace(self, client_id: str, *, limit_price: float | None = None, stop_price: float | None = None,
                quantity: float | None = None) -> str:
        """Replace a pending order (``PUT /v3/accounts/{id}/orders/{id}``: it is cancelled and a new
        one created). The replacement has its own client id (``<id>.r<n>``: the old one is taken) and
        takes the place of the old one in the working set. Returns the new broker order id; ``ValueError``
        when the order is not working or not pending as a LIMIT or STOP."""
        w = self._working.get(client_id)
        if w is None:
            raise ValueError(f"{client_id} is not a working order")
        got = self.rest.get(f"{self._acct}/orders/{urllib.parse.quote(w.broker_id, safe='')}")    # type: ignore[union-attr]
        o = (got or {}).get("order") or {}
        if o.get("state") != "PENDING" or o.get("type") not in ("LIMIT", "STOP"):
            raise ValueError(f"{client_id} is not a pending LIMIT or STOP order")
        info = self.instruments[str(o["instrument"])]
        side = "buy" if _num(o.get("units")) > 0 else "sell"
        units = quantity if quantity is not None else _num(o.get("units"))
        order: dict = {"type": o["type"], "instrument": info.name, "units": units_text(units, info),
                       "timeInForce": o.get("timeInForce", "GTC"), "positionFill": "DEFAULT",
                       "triggerCondition": "DEFAULT"}
        if o.get("gtdTime"):
            order["gtdTime"] = o["gtdTime"]
        if o["type"] == "LIMIT":
            order["price"] = (price_text(limit_price, info, "limit price", side) if limit_price is not None
                              else str(o["price"]))
        else:
            order["price"] = (price_text(stop_price, info, "stop price") if stop_price is not None
                              else str(o["price"]))
            if o.get("priceBound") and limit_price is not None:
                order["priceBound"] = price_text(limit_price, info, "limit price", side)
            elif o.get("priceBound"):
                order["priceBound"] = str(o["priceBound"])
        self._replaced += 1
        token = self.token_of(f"{client_id}.r{self._replaced}.{self.now() // 1_000_000_000}")   # unique across sessions
        order["clientExtensions"] = {"id": token}
        self.remember(token, client_id)
        new_id = ""
        try:
            answer = self.rest.request("PUT", f"{self._acct}/orders/{urllib.parse.quote(w.broker_id, safe='')}",
                                       json_body={"order": order}, idempotent=False) or {}   # type: ignore[union-attr]
            new_id = _tx_id((answer.get("orderCreateTransaction") or {}).get("id"))
        except RestError as exc:
            if 400 <= exc.status < 500 and exc.status != 408:        # refused: the old order is untouched
                raise
        if not new_id:
            # an answer that did not come: the old order may be cancelled and the new one live. Read it back by
            # its client id before concluding; never put the PUT again.
            try:
                got = self.rest.get(f"{self._acct}/orders/@{urllib.parse.quote(token, safe='')}")   # type: ignore[union-attr]
            except RestError:
                got = None
            o = (got or {}).get("order") if isinstance(got, Mapping) else None
            if not isinstance(o, Mapping) or not o.get("id"):
                raise RestError(f"UNCONFIRMED: the replacement of {client_id} got no answer and was not found; the "
                                "old order may be cancelled and the new one live: check the account", 0)
            new_id = _tx_id(o["id"])
        w.broker_id = new_id
        w.quantity = _num(order["units"])
        return new_id

    # -- reading orders and fills ------------------------------------------------------------
    def _orders_by_id(self, ids: Sequence[str]) -> dict[str, Mapping]:
        """The orders of these ids, whatever their state (``GET /v3/accounts/{id}/orders?ids=..&state=ALL``)."""
        out: dict[str, Mapping] = {}
        ids = [i for i in ids if i]
        for i in range(0, len(ids), 50):
            page = self.rest.get(f"{self._acct}/orders",                       # type: ignore[union-attr]
                                 {"ids": ",".join(ids[i:i + 50]), "state": "ALL", "count": 500}) or {}
            for o in page.get("orders") or []:
                if isinstance(o, Mapping) and o.get("id") is not None:
                    out[str(o["id"])] = o
        return out

    def _transaction(self, tx_id: str) -> Mapping | None:
        try:
            got = self.rest.get(f"{self._acct}/transactions/{urllib.parse.quote(tx_id, safe='')}")   # type: ignore[union-attr]
        except RestError as exc:
            if exc.status == 404:
                return None
            raise
        t = (got or {}).get("transaction") if isinstance(got, Mapping) else None
        return t if isinstance(t, Mapping) else None

    def _fill_of(self, t: Mapping, client_id: str) -> VenueFill | None:
        if t.get("type") != ORDER_FILL or not t.get("id"):
            return None
        return VenueFill(client_id, _tx_id(t["id"]), self.name_of(str(t.get("instrument", ""))),
                         _num(t.get("units")), _num(t.get("price")), _num(t.get("commission")),
                         parse_time(t.get("time")))

    def _note(self, order_id: str, fill: VenueFill | None) -> None:
        if fill is not None:
            self._fills_of.setdefault(order_id, {})[fill.exec_id] = fill

    def _fill(self, tx_id: str, client_id: str) -> VenueFill | None:
        """The ORDER_FILL transaction ``tx_id`` as a fill (read once)."""
        if tx_id not in self._fills:
            t = self._transaction(tx_id)
            self._fills[tx_id] = None if t is None else self._fill_of(t, client_id)
        return self._fills[tx_id]

    def _reason(self, o: Mapping) -> str:
        """Why a cancelled order was cancelled (``reason`` of its cancelling transaction)."""
        tx = _tx_id(o.get("cancellingTransactionID"))
        if not tx:
            return "cancelled"
        if tx not in self._cancel_reason:
            try:
                t = self._transaction(tx)
            except RestError:
                t = None
            self._cancel_reason[tx] = str((t or {}).get("reason") or "cancelled")
        return self._cancel_reason[tx]

    def _venue_order(self, o: Mapping, filled: float | None = None) -> VenueOrder | None:
        """An Order object as a ``VenueOrder`` (``None`` when it is not ours)."""
        ext = o.get("clientExtensions") or {}
        client = self.client_of(str(ext.get("id", "")))
        if client is None or o.get("type", "MARKET") not in OUR_TYPES:
            return None
        units = _num(o.get("units"))
        status = STATE.get(str(o.get("state", "")), WORKING)
        reason = ""
        if filled is None:
            filled = abs(units) if status == FILLED else 0.0
        if status == CANCELED:
            reason = self._reason(o)
            if reason == "TIME_IN_FORCE_EXPIRED":
                status = EXPIRED
        elif status == FILLED and filled < abs(units) - 1e-9:
            # filled for less than it asked: what is left was cancelled (an IOC, a price bound)
            status, reason = CANCELED, f"filled {filled:g} of {abs(units):g}; the remainder was cancelled"
        return VenueOrder(client, str(o.get("id", "")), self.name_of(str(o.get("instrument", ""))), units, status,
                          filled, reason, parse_time(o.get("cancelledTime") or o.get("filledTime")
                                                     or o.get("createTime")))

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        """Every ORDER_FILL of the working orders: the transaction each order names as its filling one,
        and the fills the account's transaction log shows since the last scan (an order may be filled in
        several pieces; the order object names only the last)."""
        orders = self._orders_by_id([w.broker_id for w in working])
        self._order_cache = dict(orders)
        by_order = {w.broker_id: w.client_id for w in working}
        for w in working:
            tx = _tx_id((orders.get(w.broker_id) or {}).get("fillingTransactionID"))
            if tx:
                self._note(w.broker_id, self._fill(tx, w.client_id))
        if self._cursor:
            page = self.rest.get(f"{self._acct}/transactions/sinceid",                  # type: ignore[union-attr]
                                 {"id": self._cursor}) or {}               # ``type`` is not a parameter of sinceid
            for t in page.get("transactions") or []:
                if isinstance(t, Mapping) and _tx_id(t.get("orderID")) in by_order:
                    self._note(_tx_id(t["orderID"]), self._fill_of(t, by_order[_tx_id(t["orderID"])]))
            self._cursor = _tx_id(page.get("lastTransactionID")) or self._cursor
        out: list[VenueFill] = []
        for w in working:
            out.extend(VenueFill(w.client_id, f.exec_id, f.symbol, f.quantity, f.price, f.commission, f.time)
                       for f in self._fills_of.get(w.broker_id, {}).values())
        return out

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        orders = self._order_cache
        self._order_cache = {}
        missing = [w.broker_id for w in working if w.broker_id not in orders]
        if missing:
            orders = {**orders, **self._orders_by_id(missing)}
        out = []
        for w in working:
            o = orders.get(w.broker_id)
            if o is None:
                continue
            fills = self._fills_of.get(w.broker_id)
            v = self._venue_order(o, sum(abs(f.quantity) for f in fills.values()) if fills else None)
            if v is not None:
                out.append(v)
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        """Our ORDER_FILL transactions since ``since_ns``: the account's transaction pages of that type
        (``GET /v3/accounts/{id}/transactions``, then each page's ``idrange``), their orders read to tell
        ours from another client's. Not the filled orders: an order still working may hold fills, and
        an order names only its last filling transaction."""
        listing = self.rest.get(f"{self._acct}/transactions",                                  # type: ignore[union-attr]
                                {"from": _rfc3339(since_ns), "type": ORDER_FILL, "pageSize": 1000}) or {}
        fills: list[Mapping] = []
        for url in listing.get("pages") or []:
            # a page is an absolute URL: only its path and query are followed, on our own base URL (the
            # token is never sent to a host the answer names)
            parts = urllib.parse.urlsplit(str(url))
            if not parts.path.startswith(f"{self._acct}/transactions/idrange"):
                continue
            query = dict(urllib.parse.parse_qsl(parts.query))
            page = self.rest.get(parts.path, {**query, "type": ORDER_FILL}) or {}                # type: ignore[union-attr]
            fills.extend(t for t in page.get("transactions") or []
                         if isinstance(t, Mapping) and t.get("type") == ORDER_FILL and t.get("orderID"))
        orders = self._orders_by_id(sorted({_tx_id(t["orderID"]) for t in fills}))
        out = []
        for t in fills:
            o = orders.get(_tx_id(t["orderID"]))
            client = self.client_of(str(((o or {}).get("clientExtensions") or {}).get("id", "")))
            fill = self._fill_of(t, client) if client is not None else None
            if fill is not None and fill.time >= since_ns:
                out.append(fill)
        return out

    # -- account -----------------------------------------------------------------------------
    def fetch_account(self) -> tuple[float | None, float | None]:
        a = (self.rest.get(f"{self._acct}/summary") or {}).get("account") or {}     # type: ignore[union-attr]
        return _num(a.get("balance")), _num(a.get("NAV"))

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        out = []
        for p in (self.rest.get(f"{self._acct}/openPositions") or {}).get("positions") or []:   # type: ignore[union-attr]
            long_, short = p.get("long") or {}, p.get("short") or {}
            lu, su = _num(long_.get("units")), _num(short.get("units"))
            net = lu + su                                       # a short side carries negative units
            if net == 0:
                continue
            side = long_ if net > 0 else short
            out.append((self.name_of(str(p.get("instrument", ""))), net, _num(side.get("averagePrice"))))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in (self.rest.get(f"{self._acct}/pendingOrders") or {}).get("orders") or []:      # type: ignore[union-attr]
            v = self._venue_order(o, 0.0) if isinstance(o, Mapping) else None
            if v is not None:
                out.append(v)
        return out

    # -- prices ------------------------------------------------------------------------------
    def prices(self, symbols: Sequence[str]) -> dict[str, tuple[float, float, bool]]:
        """``{symbol: (bid, ask, tradeable)}`` (``GET /v3/accounts/{id}/pricing``): the closeout bid and
        ask, the prices a position would be closed at."""
        names = [self.instrument_of(s).name for s in symbols]
        res = self.rest.get(f"{self._acct}/pricing", {"instruments": ",".join(names)}) or {}   # type: ignore[union-attr]
        back = {self.instrument_of(s).name: s for s in symbols}
        out = {}
        for p in res.get("prices") or []:
            name = str(p.get("instrument", ""))
            if name in back:
                out[back[name]] = (_num(p.get("closeoutBid")), _num(p.get("closeoutAsk")),
                                   bool(p.get("tradeable", p.get("status") == "tradeable")))
        return out


def _reject_of(exc: RestError) -> str:
    """The ``rejectReason`` of the order-reject transaction in a 4xx body, or ``""``."""
    import json

    try:
        data = json.loads(exc.body)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, Mapping):
        return ""
    t = data.get("orderRejectTransaction")
    return str(t.get("rejectReason", "")) if isinstance(t, Mapping) else ""


__all__ = ["DEFAULT_RATE", "GUARD", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "STATE", "TOKEN_ENV", "InstrumentInfo",
           "OandaAdapter", "credentials", "make_client", "norm", "order_body", "price_text", "units_text"]
