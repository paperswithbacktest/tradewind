"""Binance spot adapter: ``BinanceAdapter`` on the Spot REST API, **experimental**.

Written from Binance's public documentation (the Spot API docs: general info, "Endpoint security
type" and the HMAC SHA256 signature section, market data endpoints, "Account endpoints", "Trading
endpoints", "Filters", "Error codes"). Never run against the real exchange or its testnet: its
answers in the tests are hand-written from those pages (``tests/fixtures/binance``). Treat it as
unvalidated until you have run it on **your own testnet account** (``docs/brokers/binance.md``
lists what to confirm there). Spot only: no margin, no futures, no Binance.US.

**Paper by default.** The base URL is the spot testnet, ``https://testnet.binance.vision``. The
production URL (``https://api.binance.com``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_BINANCE_LIVE=1``.

**Secrets.** ``BINANCE_API_KEY`` (header ``X-MBX-APIKEY``) and ``BINANCE_API_SECRET`` (the HMAC
SHA256 key), redacted in ``repr``, scrubbed from errors and logs. Every request to a signed
endpoint carries ``recvWindow``, ``timestamp`` (the local clock: keep it in sync) and the
signature of its query string, computed afresh for each attempt.

**What a spot account is.** There are no positions, only balances: a position is the free plus
locked balance of an asset, valued against ``quote`` (default ``USDT``) from the all-symbols
price ticker; an average cost does not exist and is reported as 0. An asset with no price pair
is left out of the equity and named in a notice, never valued at zero silently.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from .guards import RateLimiter, RiskLimits
from .messages import Notice, OrderRequest
from .rest import (
    CANCELED,
    EXPIRED,
    FILLED,
    PARTIAL,
    REJECTED,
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

PAPER_URL = "https://testnet.binance.vision"
LIVE_URL = "https://api.binance.com"
KEY_ENV = "BINANCE_API_KEY"
SECRET_ENV = "BINANCE_API_SECRET"
LIVE_ENV = "TRADEWIND_BINANCE_LIVE"
GUARD = ModeGuard("binance", (PAPER_URL,), (LIVE_URL,))

#: calls a minute. Binance counts a weight per IP (6000 a minute); a call weighs 1 to 80, so a
#: call count is only a guard: the 429 and its ``Retry-After`` are what is obeyed
DEFAULT_RATE = (300, 60.0)
RECV_WINDOW = 5000
CLIENT_ID_MAX = 36
_CLIENT_ID = re.compile(r"[.A-Za-z0-9:/_-]{1,36}")
_HASHED = re.compile(r"tw[0-9a-f]{24}")

#: the endpoints that need a signature (the rest of the ones used are public)
SIGNED = frozenset({"/api/v3/account", "/api/v3/order", "/api/v3/openOrders", "/api/v3/allOrders",
                    "/api/v3/myTrades"})

#: Binance order status -> the reduced status; an unknown one is an error, not a guess
STATUS = {
    "NEW": WORKING, "PENDING_NEW": WORKING, "PENDING_CANCEL": WORKING, "PARTIALLY_FILLED": PARTIAL,
    "FILLED": FILLED, "CANCELED": CANCELED, "REJECTED": REJECTED, "EXPIRED": EXPIRED,
    "EXPIRED_IN_MATCH": EXPIRED,
}
ORDER_TYPE = {"MKT": "MARKET", "LMT": "LIMIT", "STP": "STOP_LOSS", "STP LMT": "STOP_LOSS_LIMIT"}
TIFS = ("DAY", "GTC", "IOC", "FOK")


class BinanceFormatError(RestError):
    """Binance answered with something that is not what its documentation describes. The status
    is the HTTP one (2xx): for an order that is **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"key": KEY_ENV, "secret": SECRET_ENV}, environ, "Binance credentials")


def sign_query(query: str, secret: str) -> str:
    """The HMAC SHA256 signature (hex) of a query string, as the documentation defines it."""
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def _signer(request, secrets: SecretSet, now: float) -> dict:
    """Headers for every request; for a signed endpoint, ``recvWindow``, ``timestamp`` and
    ``signature`` appended to the query (the client sends what is left in ``request.url``)."""
    if request.path in SIGNED:
        query = request.query + ("&" if request.query else "") + f"recvWindow={RECV_WINDOW}&timestamp={int(now * 1000)}"
        request.query = f"{query}&signature={sign_query(query, secrets.get('secret'))}"
        request.url = request.url.split("?", 1)[0] + "?" + request.query
    return {"X-MBX-APIKEY": secrets.get("key")}


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Binance: key header, signed queries, the rate limiter on."""
    return RestClient(base_url, HmacAuth(secrets, _signer), transport=transport, limiter=RateLimiter(*rate_limit), **kw)


def norm(symbol: str) -> str:
    """Binance's symbol (``BTCUSDT``) of ``BTC/USDT``, ``btc-usdt`` or ``BTCUSDT``."""
    return symbol.upper().replace("/", "").replace("-", "")


def plain(d: Decimal) -> str:
    """A decimal as Binance wants it: no exponent, no trailing zeros."""
    return format(d.normalize(), "f")


def _dec(x, what: str) -> Decimal:
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        raise BinanceFormatError(f"Binance's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not d.is_finite():
        raise BinanceFormatError(f"Binance's {what} is not finite", 200)
    return d


def _num(x, what: str = "number") -> float:
    return float(_dec(x, what))


def _ms_ns(x) -> int:
    try:
        return int(x) * 1_000_000
    except (TypeError, ValueError):
        return 0


def _floor_to(x: Decimal, step: Decimal, rounding=ROUND_FLOOR) -> Decimal:
    return x if step <= 0 else (x / step).to_integral_value(rounding) * step


def listing(payload, what: str) -> list[Mapping]:
    if not isinstance(payload, list) or not all(isinstance(i, Mapping) for i in payload):
        raise BinanceFormatError(f"Binance's {what} is not a list of objects", 200)
    return list(payload)


def parse_order(o: Mapping, client: str, name: str | None = None) -> VenueOrder:
    """A Binance order object (``POST``/``GET /api/v3/order``, ``openOrders``) as a ``VenueOrder``."""
    if not isinstance(o, Mapping):
        raise BinanceFormatError("Binance answered an order that is not an object", 200)
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise BinanceFormatError(f"unknown Binance order status {o.get('status')!r}", 200)
    if o.get("orderId") in (None, ""):
        raise BinanceFormatError("a Binance order without an orderId", 200)
    sign = -1.0 if o.get("side") == "SELL" else 1.0
    reason = str(o.get("status")) if status in (REJECTED, CANCELED, EXPIRED) else ""
    return VenueOrder(client, str(o["orderId"]), name or str(o.get("symbol", "")), sign * _num(o.get("origQty"), "origQty"),
                      status, _num(o.get("executedQty", 0), "executedQty"), reason,
                      _ms_ns(o.get("updateTime") or o.get("transactTime") or o.get("time")))


class BinanceAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Binance spot account, testnet by default.

    ``rest``: a ``RestClient`` (tests give one on a fake transport); default: built from the
    environment's key on the testnet. ``live``: with ``TRADEWIND_BINANCE_LIVE=1`` the production
    URL is accepted and orders trade for real. ``quote``: the asset the account is valued in
    and the positions are quoted against (default ``USDT``). ``symbols``: the names the strategy
    trades (``BTC/USDT``), so positions and fills come back under them; they are also the
    symbols a full sync reads the trades of (with the symbols of the assets held)."""

    broker = "binance"
    order_types = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 quote: str = "USDT", symbols=(), own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.quote = quote.upper()
        self.currency = self.quote
        self.own_prefixes = tuple(own_prefixes)
        self._names: dict[str, str] = {norm(s): s for s in symbols}
        self._info: dict[str, dict] = {}
        self._balances_cache: dict[str, float] | None = None
        self._told: set[str] = set()

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        try:
            acct = self.rest.get("/api/v3/account")
        except RestError as exc:
            if exc.status in (401, 403) or exc.code == -2015:
                raise RestError("Binance refused the key (wrong key, an IP or permission restriction on it, or the "
                                "key of the other environment: testnet and production keys are separate)",
                                exc.status, exc.body, exc.code) from None
            if exc.code == -1021:
                raise RestError("Binance refused the timestamp (-1021): this computer's clock is off by more than "
                                f"{RECV_WINDOW} ms: synchronise it", exc.status, exc.body, exc.code) from None
            raise
        if not isinstance(acct, Mapping) or not isinstance(acct.get("balances"), list):
            raise BinanceFormatError("Binance's account has no balances", 200)
        if acct.get("canTrade") is False:
            self._queue.append(Notice("the Binance account cannot trade (canTrade is false)", 0, "", self.now()))

    # -- naming ------------------------------------------------------------------------------
    def name_of(self, symbol: str) -> str:
        return self._names.get(norm(symbol), symbol)

    def client_of(self, token) -> str | None:
        token = str(token or "")
        known = self._client.get(token)
        if known is not None:
            return known
        if token.startswith(self.own_prefixes) or _HASHED.fullmatch(token):
            return token
        return None

    def token_of(self, client_id: str) -> str:
        """The ``newClientOrderId`` sent: the engine's id when Binance accepts it (36 characters
        from ``[.A-Za-z0-9:/_-]``), else a deterministic hash of it."""
        return client_id if _CLIENT_ID.fullmatch(client_id) else client_token(client_id)

    # -- reference data ----------------------------------------------------------------------
    def symbol_info(self, symbol: str) -> dict:
        """Base and quote asset, status and the LOT_SIZE / PRICE_FILTER of a symbol, from
        ``GET /api/v3/exchangeInfo?symbol=`` (read once)."""
        sym = norm(symbol)
        if sym not in self._info:
            try:
                data = self.rest.get("/api/v3/exchangeInfo", {"symbol": sym})    # type: ignore[union-attr]
            except RestError as exc:
                if exc.code == -1121:                                            # "Invalid symbol."
                    raise ValueError(f"{sym} is not a Binance spot symbol") from None
                raise
            found = [s for s in (data.get("symbols") if isinstance(data, Mapping) else None) or []
                     if isinstance(s, Mapping) and s.get("symbol") == sym]
            if not found:
                raise ValueError(f"{sym} is not a Binance spot symbol")
            s = found[0]
            filters = {f.get("filterType"): f for f in s.get("filters", []) if isinstance(f, Mapping)}
            lot, tick = filters.get("LOT_SIZE", {}), filters.get("PRICE_FILTER", {})
            self._info[sym] = {"base": str(s.get("baseAsset", "")), "quote": str(s.get("quoteAsset", "")),
                               "status": str(s.get("status", "")),
                               "step": _dec(lot.get("stepSize", "0"), "stepSize"),
                               "min_qty": _dec(lot.get("minQty", "0"), "minQty"),
                               "tick": _dec(tick.get("tickSize", "0"), "tickSize")}
        return self._info[sym]

    def _balances(self) -> dict[str, float]:
        if self._balances_cache is None:
            acct = self.rest.get("/api/v3/account")                            # type: ignore[union-attr]
            rows = acct.get("balances") if isinstance(acct, Mapping) else None
            if not isinstance(rows, list):
                raise BinanceFormatError("Binance's account has no balances", 200)
            out: dict[str, float] = {}
            for b in rows:
                if not isinstance(b, Mapping):
                    raise BinanceFormatError("a Binance balance that is not an object", 200)
                total = _num(b.get("free", 0), "free") + _num(b.get("locked", 0), "locked")
                if total:
                    out[str(b.get("asset", ""))] = total
            self._balances_cache = out
        return self._balances_cache

    def _prices(self) -> dict[str, float]:
        rows = listing(self.rest.get("/api/v3/ticker/price"), "price ticker")     # type: ignore[union-attr]
        return {str(r.get("symbol")): _num(r.get("price"), "price") for r in rows}

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        try:
            return self._balances().get(self.symbol_info(symbol)["base"], 0.0)
        except (RestError, ValueError):
            return None

    def translate(self, request: OrderRequest) -> dict:
        if request.order_type not in ORDER_TYPE:
            raise ValueError(f"{request.order_type} orders have no Binance counterpart")
        if request.tif not in TIFS:
            raise ValueError(f"time in force {request.tif} is not offered at Binance (gtc, ioc, fok)")
        sym = norm(request.symbol)
        info = self.symbol_info(sym)
        if info["status"] != "TRADING":
            raise ValueError(f"{sym} is {info['status'] or 'not trading'} at Binance")
        otype = ORDER_TYPE[request.order_type]
        limit_like = otype in ("LIMIT", "STOP_LOSS_LIMIT")
        if limit_like and request.tif == "DAY":
            raise ValueError("Binance has no day orders: use gtc, ioc or fok for a limit order")
        side = "BUY" if request.quantity > 0 else "SELL"
        asked = abs(Decimal(str(float(request.quantity))))
        qty = _floor_to(asked, info["step"])
        if qty <= 0 or qty < info["min_qty"]:
            raise ValueError(f"quantity {plain(asked)} is below the lot size of {sym} (minimum {plain(info['min_qty'])}, "
                             f"step {plain(info['step'])})")
        if side == "SELL":
            held = self.current_position(sym)
            if held is None:
                raise ValueError("the balances could not be read: cannot check a spot sale is covered")
            if float(qty) > held + 1e-12:
                raise ValueError(f"a spot account cannot sell {plain(qty)} {info['base']}: it holds {held:g}")
        if qty != asked:
            self._queue.append(Notice(f"{request.client_id}: quantity {plain(asked)} rounded down to {plain(qty)} "
                                      f"(lot step {plain(info['step'])})", 0, request.client_id, self.now()))
        self._names.setdefault(sym, request.symbol)
        params = {"symbol": sym, "side": side, "type": otype, "quantity": plain(qty),
                  "newClientOrderId": self.token_of(request.client_id), "newOrderRespType": "RESULT"}
        if limit_like:
            params["timeInForce"] = request.tif
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            params["price"] = plain(self._tick(request.limit_price, info["tick"], side == "BUY"))
        if otype in ("STOP_LOSS", "STOP_LOSS_LIMIT"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            params["stopPrice"] = plain(self._tick(request.stop_price, info["tick"], side == "BUY"))
        return params

    @staticmethod
    def _tick(price: float, tick: Decimal, buy: bool) -> Decimal:
        """A price on the tick, on the passive side (a buy rounds down, a sale up)."""
        p = Decimal(str(float(price)))
        return _floor_to(p, tick, ROUND_FLOOR if buy else ROUND_CEILING)

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["newClientOrderId"], request.client_id)
        self._balances_cache = None                                   # stale once an order is out
        o = self.rest.post("/api/v3/order", params=payload)           # type: ignore[union-attr]
        return parse_order(o, request.client_id, self.name_of(payload["symbol"]))

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: ``GET /api/v3/order?origClientOrderId=`` (the order id we
        chose). "Order does not exist" (-2013) means it never arrived."""
        sym = norm(request.symbol)
        try:
            o = self.rest.get("/api/v3/order", {"symbol": sym,         # type: ignore[union-attr]
                                                "origClientOrderId": self.token_of(request.client_id)})
        except RestError as exc:
            if exc.code == -2013:
                return None
            raise
        v = parse_order(o, request.client_id, self.name_of(sym))
        same = (o.get("side") == ("BUY" if request.quantity > 0 else "SELL")
                and abs(abs(v.quantity) - abs(float(request.quantity))) <= 1e-8 * max(1.0, abs(request.quantity)))
        return v if same else None

    def cancel_order(self, working: _Working) -> None:
        self.rest.delete("/api/v3/order", {"symbol": norm(working.symbol), "orderId": working.broker_id})  # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            o = self.rest.get("/api/v3/order", {"symbol": norm(w.symbol), "orderId": w.broker_id})   # type: ignore[union-attr]
            out.append(parse_order(o, w.client_id, w.symbol))
        return out

    def _trade_fills(self, rows: Sequence[Mapping], client_for: Callable[[str], str | None]) -> list[VenueFill]:
        out = []
        prices: dict[str, float] | None = None
        for t in rows:
            client = client_for(str(t.get("orderId", "")))
            if client is None:
                continue
            sym = str(t.get("symbol", ""))
            info = self.symbol_info(sym)
            price, qty = _num(t.get("price"), "price"), _num(t.get("qty"), "qty")
            fee, asset = _num(t.get("commission", 0), "commission"), str(t.get("commissionAsset", ""))
            if fee and asset not in (info["quote"], info["base"]):
                prices = self._prices() if prices is None else prices
                rate = prices.get(asset + info["quote"])
                if rate is None:
                    self._queue.append(Notice(f"{client}: a commission of {fee:g} {asset} could not be priced in "
                                              f"{info['quote']} and is reported as 0", 0, client, self.now()))
                fee = fee * rate if rate is not None else 0.0
            elif asset == info["base"]:
                fee *= price
            sign = 1.0 if t.get("isBuyer") else -1.0
            out.append(VenueFill(client, f"{sym}:{t.get('id')}", self.name_of(sym), sign * qty, price, fee,
                                 _ms_ns(t.get("time"))))
        return out

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            rows = listing(self.rest.get("/api/v3/myTrades", {"symbol": norm(w.symbol),      # type: ignore[union-attr]
                                                              "orderId": w.broker_id}), "myTrades")
            out.extend(self._trade_fills(rows, lambda oid, w=w: w.client_id if oid == w.broker_id else None))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        """The trades of the symbols we know (``symbols=``, those ordered this session, the
        assets held), last 1000 per symbol, of our orders, since ``since_ns``."""
        symbols = set(self._names) | {norm(w.symbol) for w in self._working.values()}
        symbols |= {norm(s) for s, _q, _a in self.fetch_positions()}
        out: list[VenueFill] = []
        for sym in sorted(symbols):
            orders = listing(self.rest.get("/api/v3/allOrders", {"symbol": sym, "limit": 1000}), "allOrders")  # type: ignore[union-attr]
            owner = {str(o.get("orderId")): self.client_of(o.get("clientOrderId")) for o in orders}
            trades = listing(self.rest.get("/api/v3/myTrades", {"symbol": sym, "limit": 1000}), "myTrades")  # type: ignore[union-attr]
            out.extend(f for f in self._trade_fills([t for t in trades if _ms_ns(t.get("time")) >= since_ns], owner.get)
                       if f.time >= since_ns)
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        self._balances_cache = None
        balances = self._balances()
        cash = balances.get(self.quote, 0.0)
        equity, unpriced = cash, []
        held = {a: q for a, q in balances.items() if a != self.quote}
        if held:
            prices = self._prices()
            for asset, qty in held.items():
                p = prices.get(asset + self.quote)
                if p is None:
                    unpriced.append(asset)
                else:
                    equity += qty * p
        new = [a for a in unpriced if a not in self._told]
        if new:
            self._told.update(new)
            self._queue.append(Notice(f"not valued in {self.quote} (no {self.quote} price pair): {', '.join(sorted(new))}; "
                                      "left out of the equity", 0, "", self.now()))
        return cash, equity

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        balances = {a: q for a, q in self._balances().items() if a != self.quote}
        if not balances:
            return []
        prices = self._prices()
        return [(self.name_of(a + self.quote), q, 0.0) for a, q in sorted(balances.items()) if a + self.quote in prices]

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in listing(self.rest.get("/api/v3/openOrders"), "openOrders"):      # type: ignore[union-attr]
            client = self.client_of(o.get("clientOrderId"))
            if client is not None:
                out.append(parse_order(o, client, self.name_of(str(o.get("symbol", "")))))
        return out


__all__ = ["DEFAULT_RATE", "GUARD", "KEY_ENV", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "SECRET_ENV", "SIGNED",
           "STATUS", "BinanceAdapter", "BinanceFormatError", "credentials", "make_client", "norm",
           "parse_order", "plain", "sign_query"]
