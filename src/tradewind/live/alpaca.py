"""Alpaca adapter: ``AlpacaAdapter`` on the Trading API (US stocks, ETFs, crypto), **experimental**.

Written from Alpaca's public documentation (docs.alpaca.markets: the Create an Order, Get all
orders, Get account, Get all open positions and Get account activities references, "Orders at
Alpaca", "Crypto Trading", "WebSocket Streaming"). Never run against the real broker: its
answers in the tests are hand-written from those pages (``tests/fixtures/alpaca``). Treat it
as unvalidated until you have run it on **your own paper account**.

**Paper by default.** The base URL is ``https://paper-api.alpaca.markets``. The production
URL (``https://api.alpaca.markets``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_ALPACA_LIVE=1``. The daily run
(``--broker alpaca``) has no way to ask for it.

**Secrets.** Read only from ``ALPACA_API_KEY_ID`` and ``ALPACA_API_SECRET_KEY`` (headers
``APCA-API-KEY-ID`` / ``APCA-API-SECRET-KEY``), redacted in ``repr``, scrubbed from errors.

**Executions** come from polling (``GET /v2/orders`` and the ``FILL`` account activities) and,
with ``stream=True``, from the ``trade_updates`` WebSocket (the ``websockets`` package: ``pip
install tradewind[alpaca]``); both name an execution ``<order id>@<cumulative quantity>``, so
a fill seen twice is one execution. Commissions are reported as 0: US equities are
commission-free at Alpaca, and a crypto fee is posted end of day in kind (see docs/brokers.md).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import math
import queue
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from .adapter import AdapterError
from .guards import RateLimiter, RiskLimits
from .messages import OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    HeaderAuth,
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

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
KEY_ENV = "ALPACA_API_KEY_ID"
SECRET_ENV = "ALPACA_API_SECRET_KEY"
LIVE_ENV = "TRADEWIND_ALPACA_LIVE"
GUARD = ModeGuard("alpaca", (PAPER_URL,), (LIVE_URL,))

#: the third-party estimate of the Trading API limit (200 calls a minute per account); not found
#: in the pages read, so it is a default, not a promise: ``rate_limit`` overrides it
DEFAULT_RATE = (200, 60.0)
CLIENT_ID_MAX = 128
_HASHED = re.compile(r"tw[0-9a-f]{24}")

#: Alpaca order status -> the reduced status (docs: "Orders at Alpaca", Create an Order)
STATUS = {
    "new": WORKING, "accepted": WORKING, "pending_new": WORKING, "accepted_for_bidding": WORKING,
    "pending_review": WORKING, "held": WORKING, "calculated": WORKING, "pending_cancel": WORKING,
    "pending_replace": WORKING, "stopped": WORKING, "done_for_day": WORKING,
    "partially_filled": PARTIAL, "filled": FILLED, "canceled": CANCELED, "replaced": CANCELED,
    "expired": EXPIRED, "rejected": REJECTED, "suspended": REJECTED,
}
ORDER_TYPE = {"MKT": "market", "LMT": "limit", "STP": "stop", "STP LMT": "stop_limit", "MOC": "market"}
TIF = {"DAY": "day", "GTC": "gtc", "OPG": "opg"}


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"key": KEY_ENV, "secret": SECRET_ENV}, environ, "Alpaca credentials")


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Alpaca: key and secret as headers, the rate limiter on."""
    auth = HeaderAuth(secrets, {"APCA-API-KEY-ID": "key", "APCA-API-SECRET-KEY": "secret"})
    return RestClient(base_url, auth, transport=transport, limiter=RateLimiter(*rate_limit), **kw)


def norm(symbol: str) -> str:
    """A symbol with no separator (``BTC/USD`` and ``BTCUSD`` are one instrument)."""
    return symbol.upper().replace("/", "").replace("-", "")


def is_crypto(symbol: str) -> bool:
    return "/" in symbol


def parse_time(text: str | None) -> int:
    """ns since the epoch of an RFC 3339 stamp (nanosecond fractions accepted)."""
    if not text:
        return 0
    m = re.fullmatch(r"(.*?)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", text.strip())
    if m is None:
        return 0
    head, frac, zone = m.group(1), m.group(2) or "", m.group(3) or "+00:00"
    zone = "+00:00" if zone == "Z" else zone
    try:
        d = _dt.datetime.fromisoformat(head + zone)
    except ValueError:
        return 0
    frac = frac[:9].ljust(9, "0") if frac else ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return int(d.timestamp()) * 1_000_000_000 + (int(frac) if frac else 0)


def _num(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def exec_id(order_id: str, cum_qty: float) -> str:
    """One execution of an order is named by the cumulative quantity filled after it: the same
    from a poll and from the stream."""
    return f"{order_id}@{cum_qty:.10g}"


def _fixed(x: float, digits: int = 12) -> Decimal:
    """``x`` to ``digits`` significant digits (float noise gone), as a ``Decimal``."""
    return Decimal(f"{float(x):.{digits}g}")


def _plain(d: Decimal) -> str:
    """A decimal as plain text: never an exponent (``5e-05`` is not a number Alpaca documents)."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def quantity_text(qty: float) -> str:
    """The ``qty`` string: at most 9 decimals, as Alpaca keeps (extra decimals are truncated by it, so
    they are here, and the quantity the adapter counts is the one the broker holds)."""
    try:
        q = _fixed(abs(qty)).quantize(Decimal("0.000000001"), rounding=ROUND_DOWN)
    except (InvalidOperation, OverflowError):                      # more digits than a decimal context holds (1e22): not a quantity
        raise ValueError(f"a quantity of {str(qty)[:30]} is not one Alpaca could take") from None
    if q <= 0:
        raise ValueError(f"a quantity of {qty:g} is below the 9 decimals Alpaca keeps")
    return _plain(q)


def price_text(price: float, what: str, crypto: bool, side: str | None = None) -> str:
    """A limit or stop price as Alpaca takes it. US equities: "Orders received in excess of the
    minimum price variance will be rejected" (2 decimals from $1.00, 4 below: 'Orders at Alpaca',
    sub-penny increments), so the price is put on the increment, **once** (one rounding of the exact
    decimal, not a rounding to significant digits and another to the increment). The direction is the
    prudent one for a limit: a buy limit goes **down** and a sell limit **up**, so the order never
    reaches past the price the strategy gave; ``side=None`` (a stop price) goes to the nearest
    increment. A value within 1e-12 (relative) of an increment is that increment (binary float noise,
    ``150.29999999999998`` is ``150.30``). Crypto: no increment is documented in the pages read; the
    price is sent as it is (12 significant digits)."""
    if not math.isfinite(float(price)) or float(price) <= 0:
        raise ValueError(f"the {what} must be a positive finite number")
    if crypto:
        return _plain(_fixed(price))
    exact = Decimal(repr(float(price)))
    tick = Decimal("0.01") if exact >= 1 else Decimal("0.0001")
    try:
        nearest = exact.quantize(tick, rounding=ROUND_HALF_UP)
    except InvalidOperation:                      # 1e30: more digits than a decimal context holds
        raise ValueError(f"the {what} {str(price)[:30]} is not a price Alpaca could take") from None
    if side is None or abs(nearest - exact) <= exact * Decimal("1e-12"):
        p = nearest
    else:
        p = exact.quantize(tick, rounding=ROUND_DOWN if side == "buy" else ROUND_CEILING)
    if p <= 0:
        raise ValueError(f"the {what} {price:g} rounds to nothing at Alpaca's price increment")
    return _plain(p)


def order_payload(req: OrderRequest, client_order_id: str) -> dict:
    """``POST /v2/orders``'s body for a generic request. ``ValueError`` for what Alpaca cannot
    do (the docs' rules: crypto takes gtc/ioc and no plain stop; a fractional quantity only as a
    ``day`` order ('Fractional Trading': market, limit, stop and stop limit); ``gtd`` is for event
    contracts)."""
    if req.order_type not in ORDER_TYPE:
        raise ValueError(f"{req.order_type} orders have no Alpaca counterpart")
    crypto = is_crypto(req.symbol)
    qty = abs(float(req.quantity))
    tif = TIF.get(req.tif)
    if req.order_type == "MOC":
        tif = "cls"
    elif tif is None:
        raise ValueError(f"time in force {req.tif} is not offered for orders at Alpaca")
    otype = ORDER_TYPE[req.order_type]
    if crypto:
        if tif not in ("gtc", "ioc"):
            raise ValueError(f"crypto orders at Alpaca take gtc or ioc, not {tif}")
        if otype == "stop":
            raise ValueError("Alpaca crypto has no plain stop order (stop_limit only)")
        if req.quantity < 0:
            pass                                   # a sell of a held coin; shorting crypto is refused by Alpaca
    else:
        if qty != int(qty) and tif != "day":
            raise ValueError("a fractional quantity is accepted for day orders only")
    payload = {"symbol": req.symbol, "qty": quantity_text(qty), "side": "buy" if req.quantity > 0 else "sell",
               "type": otype, "time_in_force": tif, "client_order_id": client_order_id}
    if otype in ("limit", "stop_limit"):
        if req.limit_price is None:
            raise ValueError(f"{req.order_type} needs a limit price")
        payload["limit_price"] = price_text(req.limit_price, "limit price", crypto, payload["side"])
    if otype in ("stop", "stop_limit"):
        if req.stop_price is None:
            raise ValueError(f"{req.order_type} needs a stop price")
        payload["stop_price"] = price_text(req.stop_price, "stop price", crypto)
    return payload


def parse_order(o: Mapping, client_of: Callable[[str], str | None]) -> VenueOrder | None:
    """An Alpaca order object as a ``VenueOrder`` (``None`` when it is not ours)."""
    client = client_of(str(o.get("client_order_id", "")))
    if client is None:
        return None
    sign = -1.0 if o.get("side") == "sell" else 1.0
    status = STATUS.get(str(o.get("status", "")), WORKING)
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("broker_reason") or o.get("status") or "")
    time = parse_time(o.get("updated_at") or o.get("submitted_at"))
    return VenueOrder(client, str(o.get("id", "")), str(o.get("symbol", "")),
                      sign * _num(o.get("qty")), status, _num(o.get("filled_qty")), reason, time)


class TradeUpdateStream:
    """The ``trade_updates`` WebSocket, on a thread of its own that only queues what it
    reads; the adapter parses it on the engine's thread (``AlpacaAdapter.receive``).

    ``connect(url) -> connection`` is replaceable (the tests give a scripted one); the
    default needs the ``websockets`` package. A connection has ``send(text)``,
    ``recv(timeout)`` and ``close()``. The stream reconnects after a failure, waiting
    ``delays`` seconds, and puts ``("down", message)`` / ``("up", "")`` on the queue so the
    adapter can poll again for what it missed."""

    def __init__(self, url: str, secrets: SecretSet, *, connect: Callable | None = None, sleep=None,
                 delays: Sequence[float] = (1.0, 5.0, 30.0)):
        import time as _time

        self.url = url
        self.secrets = secrets
        self._connect = connect or self._default_connect
        self._sleep = sleep or _time.sleep
        self.delays = tuple(delays)
        self.events: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _default_connect(url: str):
        try:
            from websockets.sync.client import connect
        except ImportError:
            raise AdapterError("the Alpaca stream needs the websockets package: pip install "
                               "'tradewind[alpaca]'") from None
        return connect(url)

    @staticmethod
    def _decode(frame) -> list:
        if isinstance(frame, (bytes, bytearray)):
            frame = bytes(frame).decode("utf-8")
        data = json.loads(frame)
        return data if isinstance(data, list) else [data]

    def _session(self) -> None:
        conn = self._connect(self.url)
        try:
            conn.send(json.dumps({"action": "auth", "key": self.secrets.get("key"),
                                  "secret": self.secrets.get("secret")}))
            reply = self._decode(conn.recv(10))[0]
            if (reply.get("data") or {}).get("status") != "authorized":
                raise AdapterError("the Alpaca stream refused the key")
            conn.send(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
            self.events.put(("up", ""))
            while not self._stop.is_set():
                try:
                    frame = conn.recv(1.0)
                except TimeoutError:
                    continue
                for msg in self._decode(frame):
                    if msg.get("stream") == "trade_updates":
                        self.events.put(("update", msg.get("data") or {}))
                    elif msg.get("action") == "error":
                        raise AdapterError(str(msg.get("error_message", "stream error")))
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                self._session()
                attempt = 0
            except Exception as exc:                          # noqa: BLE001 - a thread must not die
                self.events.put(("down", self.secrets.scrub(f"{type(exc).__name__}: {exc}")))
                if self._stop.is_set():
                    break
                self._sleep(self.delays[min(attempt, len(self.delays) - 1)])
                attempt += 1

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="alpaca-trade-updates", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def drain(self) -> list:
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out


class AlpacaAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on an Alpaca account (US stocks, ETFs, crypto), paper by default.

    ``rest``: a ``RestClient`` (tests give one on a fake transport); default: built from the
    environment's key on the paper URL. ``live``: with ``TRADEWIND_ALPACA_LIVE=1``, the
    production URL is accepted and orders trade for real. ``stream``: also follow
    ``trade_updates`` (REST polling stays the reference). ``symbols``: the names the strategy
    trades, so positions come back under them (default: Alpaca's own symbol)."""

    broker = "alpaca"
    currency = "USD"
    order_types = ("MKT", "LMT", "STP", "STP LMT", "MOC")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 stream: bool = False, stream_factory: Callable | None = None, symbols=(),
                 own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.own_prefixes = tuple(own_prefixes)
        self.use_stream = bool(stream)
        self._stream_factory = stream_factory
        self.stream: TradeUpdateStream | None = None
        self._names: dict[str, str] = {norm(s): s for s in symbols}
        self._positions: dict[str, float] = {}

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        acct = self.rest.get("/v2/account") or {}
        if str(acct.get("currency", "USD")).upper() != "USD":
            raise AdapterError(f"the Alpaca account is in {acct.get('currency')}: USD accounts only")
        if acct.get("trading_blocked") or acct.get("account_blocked"):
            self._queue.append(self._notice("the account is blocked from trading (trading_blocked/account_blocked)"))
        if self.use_stream:
            url = self.rest.base_url.replace("https://", "wss://", 1) + "/stream"
            self.stream = TradeUpdateStream(url, self.rest.auth.secrets, connect=self._stream_factory)  # type: ignore[union-attr]
            self.stream.start()

    def _notice(self, text: str):
        from .messages import Notice

        return Notice(text, 0, "", self.now())

    def stop(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            self.stream = None

    # -- naming ------------------------------------------------------------------------------
    def name_of(self, symbol: str) -> str:
        return self._names.get(norm(symbol), symbol)

    def client_of(self, token: str) -> str | None:
        """Our client id of a ``client_order_id``: from the state file, else (the file lost
        or older than the order) by the shape of the ids this package sends: the daily run's
        ``twa-<date>-<n>``, the live engine's ``<session>-<n>`` (``own_prefixes``) and the
        hashed ``tw<hex>`` of a long id. Without it a restart would not see its own working
        orders, and size new ones on top of them."""
        known = self._client.get(token)
        if known is not None:
            return known
        if token.startswith(self.own_prefixes) or _HASHED.fullmatch(token):
            return token
        return None

    def token_of(self, client_id: str) -> str:
        """The ``client_order_id`` sent: the engine's id when it fits (128 characters, ASCII),
        else a deterministic hash of it."""
        ok = len(client_id) <= CLIENT_ID_MAX and client_id.isascii() and client_id.isprintable()
        return client_id if ok else client_token(client_id)

    # -- hooks -------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        if not self._positions:
            try:
                self._positions = {norm(s): q for s, q, _a in self.fetch_positions()}
            except RestError:
                return None
        return self._positions.get(norm(symbol), 0.0)

    def translate(self, request: OrderRequest) -> dict:
        self._names.setdefault(norm(request.symbol), request.symbol)
        return order_payload(request, self.token_of(request.client_id))

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["client_order_id"], request.client_id)
        self._positions = {}                                   # stale once an order is out
        try:
            o = self.rest.post("/v2/orders", payload) or {}    # type: ignore[union-attr]
        except RestError as exc:
            if exc.status == 422 and "client_order_id" in exc.body and "unique" in exc.body:
                # the id is already held: this very order, sent again (a replay, or a retry after a
                # time-out that the broker had in fact taken). Adopt it; a refusal is for another order.
                found = self.recover(request)
                if found is not None:
                    return found
            raise
        if not isinstance(o, Mapping):
            raise RestError("Alpaca answered an order that is not an object", 0)
        v = parse_order(o, self.client_of)
        if v is None:
            raise RestError("Alpaca answered an order that is not the one sent", 0)
        return v

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: the recent orders (documented ``GET /v2/orders``,
        ``status=all``) searched for our ``client_order_id``."""
        token = self.token_of(request.client_id)
        try:                                               # documented: GET /v2/orders:by_client_order_id
            direct = self.rest.get("/v2/orders:by_client_order_id", {"client_order_id": token})  # type: ignore[union-attr]
            candidates = [direct] if isinstance(direct, Mapping) else []
        except RestError as exc:
            if exc.status != 404:                           # 404: there is none; anything else: search the list
                candidates = self._recent_orders()
            else:
                return None
        for o in candidates:
            if isinstance(o, Mapping) and o.get("client_order_id") == token:
                # an id used before (a new session counting from 1 again) names an old order:
                # it is ours only if it is the same order. Otherwise Alpaca refused ours (a
                # client_order_id is unique) and the answer is "not found".
                same = (norm(str(o.get("symbol", ""))) == norm(request.symbol)
                        and o.get("side") == ("buy" if request.quantity > 0 else "sell")
                        and abs(_num(o.get("qty")) - abs(float(request.quantity))) <= 1e-9 * max(1.0, abs(request.quantity)))
                return parse_order(o, self.client_of) if same else None
        return None

    def cancel_order(self, working: _Working) -> None:
        try:
            self.rest.delete(f"/v2/orders/{working.broker_id}")  # type: ignore[union-attr]
        except RestError as exc:
            if exc.status != 422:                              # 422: no longer cancelable (already done)
                raise

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        ids = {w.broker_id for w in working}
        out = []
        for o in self._recent_orders():
            if str(o.get("id")) in ids:
                v = parse_order(o, self.client_of)
                if v is not None:
                    out.append(v)
        return out

    def _recent_orders(self) -> list:
        return self.rest.get("/v2/orders", {"status": "all", "limit": 500,        # type: ignore[union-attr]
                                            "direction": "desc"}) or []

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        after = self._after(self.since or 0)
        for w in working:
            # filtered here too: an account activity of another order is never ours, whatever
            # the server did with the ``order_id`` parameter
            out.extend(self._activities({"order_id": w.broker_id, "after": after},
                                        lambda oid, w=w: w.client_id if oid == w.broker_id else None))
        return out

    @staticmethod
    def _after(since_ns: int) -> str:
        return _dt.datetime.fromtimestamp(since_ns / 1e9, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        client_of_order = {str(o.get("id")): self.client_of(str(o.get("client_order_id", "")))
                           for o in self._recent_orders()}
        return self._activities({"after": self._after(since_ns)}, client_of_order.get)

    def _activities(self, params: Mapping, client_for: Callable[[str], str | None]) -> list[VenueFill]:
        """The ``FILL`` account activities (``GET /v2/account/activities/FILL``, paged by
        ``page_token``), of our orders only."""
        out: list[VenueFill] = []
        token = None
        while True:
            page = self.rest.get("/v2/account/activities/FILL",                   # type: ignore[union-attr]
                                 {**params, "direction": "asc", "page_size": 100, "page_token": token}) or []
            for a in page:
                if not isinstance(a, Mapping):
                    continue
                order_id = str(a.get("order_id", ""))
                client = client_for(order_id)
                if client is None:
                    continue
                sign = 1.0 if a.get("side") == "buy" else -1.0
                cum = _num(a.get("cum_qty"))
                # no cumulative quantity: the activity's own id, never one name for two fills
                ident = exec_id(order_id, cum) if cum > 0 else f"{order_id}#{a.get('id', '')}"
                out.append(VenueFill(client, ident,
                                     self.name_of(str(a.get("symbol", ""))), sign * _num(a.get("qty")),
                                     _num(a.get("price")), 0.0, parse_time(a.get("transaction_time"))))
            if len(page) < 100:
                return out
            token = page[-1].get("id")

    def fetch_account(self) -> tuple[float | None, float | None]:
        a = self.rest.get("/v2/account") or {}                  # type: ignore[union-attr]
        return _num(a.get("cash")), _num(a.get("equity"))

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        out = []
        for p in self.rest.get("/v2/positions") or []:          # type: ignore[union-attr]
            q = _num(p.get("qty"))
            if str(p.get("side", "long")) == "short" and q > 0:
                q = -q
            out.append((self.name_of(str(p.get("symbol", ""))), q, _num(p.get("avg_entry_price"))))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self.rest.get("/v2/orders", {"status": "open", "limit": 500}) or []:  # type: ignore[union-attr]
            v = parse_order(o, self.client_of)
            if v is not None:
                v.symbol = self.name_of(v.symbol)
                out.append(v)
        return out

    # -- the stream --------------------------------------------------------------------------
    def receive(self) -> list:
        """The stream's events as engine items; after a reconnect, one poll for what was
        missed while it was down."""
        from .messages import Connection

        if self.stream is None:
            return []
        items: list = []
        for kind, data in self.stream.drain():
            if kind == "down":
                items.append(Connection(False, f"Alpaca stream: {data}", 0, self.now()))
            elif kind == "up":
                self._last_poll = float("-inf")               # poll at once: nothing is lost
            else:
                items.extend(self.parse_update(data))
        return items

    def parse_update(self, data: Mapping) -> list:
        """One ``trade_updates`` message as ``VenueFill`` / ``VenueOrder`` items."""
        o = data.get("order") or {}
        v = parse_order(o, self.client_of)
        if v is None:
            return []
        out: list = []
        event = str(data.get("event", ""))
        if event in ("fill", "partial_fill"):
            qty = _num(data.get("qty"))
            sign = 1.0 if o.get("side") == "buy" else -1.0
            out.append(VenueFill(v.client_id, exec_id(v.broker_id, _num(o.get("filled_qty"))),
                                 self.name_of(v.symbol), sign * qty, _num(data.get("price")), 0.0,
                                 parse_time(data.get("timestamp"))))
        if event in ("canceled", "expired", "rejected", "fill"):
            out.append(v)
        return out


__all__ = ["DEFAULT_RATE", "GUARD", "KEY_ENV", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "SECRET_ENV", "STATUS",
           "AlpacaAdapter", "TradeUpdateStream", "credentials", "exec_id", "is_crypto", "make_client", "norm",
           "order_payload", "parse_order", "parse_time"]
