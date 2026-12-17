"""Bybit spot adapter: ``BybitAdapter`` on the V5 REST API (unified account), **experimental**.

Written from Bybit's public documentation (bybit-exchange.github.io/docs/v5, read on 2026-12-13:
the integration guide, Place Order, Get Open & Closed Orders, Get Trade History, Cancel Order,
Get Wallet Balance, Get Instruments Info, Get Tickers, Enums, Rate Limit, Error Codes, Demo
Trading; the URLs are in ``CLEANROOM.md``). Never run against Bybit: its answers in the tests are
hand-written from those pages. Treat it as unvalidated until you have run it on **your own
testnet or demo account** (``docs/brokers/bybit.md`` lists what to check). Spot only.

**Paper by default.** The base URL is the testnet, ``https://api-testnet.bybit.com``; demo
trading, ``https://api-demo.bybit.com``, is accepted too (with keys made in demo trading). The
production URLs (``https://api.bybit.com``, ``https://api.bytick.com``) are refused unless the
adapter is built with ``live=True`` **and** the environment holds ``TRADEWIND_BYBIT_LIVE=1``.
Bybit refuses US addresses (HTTP 403): that is the user's to check.

**Secrets.** ``BYBIT_API_KEY`` and ``BYBIT_API_SECRET``. Every private request carries
``X-BAPI-API-KEY``, ``X-BAPI-TIMESTAMP`` (the local clock in milliseconds: keep it in sync),
``X-BAPI-RECV-WINDOW`` (5000) and ``X-BAPI-SIGN``, the lower-case hex HMAC SHA256 of timestamp,
key, receive window and the query string (GET) or the JSON body (POST).

**Answers.** Bybit answers HTTP 200 with a ``retCode`` (0 for success): the adapter reads it.
``retCode`` 10006 ("Too many visits!") on a read is waited out like a 429; on an order it is a
refusal (nothing was taken). Placing and cancelling are asynchronous: a 0 means the request was
accepted, the status is then polled.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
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
    HttpResponse,
    ModeGuard,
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

PAPER_URL = "https://api-testnet.bybit.com"
DEMO_URL = "https://api-demo.bybit.com"
LIVE_URLS = ("https://api.bybit.com", "https://api.bytick.com")
LIVE_URL = LIVE_URLS[0]
KEY_ENV = "BYBIT_API_KEY"
SECRET_ENV = "BYBIT_API_SECRET"
LIVE_ENV = "TRADEWIND_BYBIT_LIVE"
GUARD = ModeGuard("bybit", (PAPER_URL, DEMO_URL), LIVE_URLS)

#: calls a minute: the IP limit is 600 every 5 seconds and the per-UID limits 10 to 50 a second;
#: this is a guard well under them, the 403 and ``retCode`` 10006 are what is obeyed
DEFAULT_RATE = (300, 60.0)
RECV_WINDOW = 5000
_LINK = re.compile(r"[A-Za-z0-9_-]{1,36}")
_HASHED = re.compile(r"tw[0-9a-f]{24}")
WEEK_MS = 7 * 86_400_000

#: Bybit orderStatus (Enums) -> the reduced status; an unknown one is an error
STATUS = {
    "New": WORKING, "Untriggered": WORKING, "Triggered": WORKING, "PartiallyFilled": PARTIAL,
    "Filled": FILLED, "Cancelled": CANCELED, "PartiallyFilledCanceled": CANCELED, "Deactivated": CANCELED,
    "Rejected": REJECTED,
}
TIFS = ("GTC", "IOC", "FOK")


class BybitFormatError(RestError):
    """Bybit answered with something its documentation does not describe (HTTP 2xx): on an
    order, **ambiguous**, never a refusal."""


class BybitError(RestError):
    """Bybit answered a non-zero ``retCode`` (``code``) with HTTP 200: a definite answer."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"key": KEY_ENV, "secret": SECRET_ENV}, environ, "Bybit credentials")


def sign(payload: str, secret: str) -> str:
    """Lower-case hex HMAC SHA256, as the guide defines it."""
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _signer(request, secrets: SecretSet, now: float) -> dict:
    if request.path.startswith("/v5/market/"):
        return {}
    ts = str(int(now * 1000))
    rest = request.query if request.method == "GET" else (request.body or b"").decode()
    return {"X-BAPI-API-KEY": secrets.get("key"), "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": str(RECV_WINDOW),
            "X-BAPI-SIGN": sign(ts + secrets.get("key") + str(RECV_WINDOW) + rest, secrets.get("secret"))}


def _reset_wait(headers: Mapping[str, str], clock: Callable[[], float]) -> float:
    h = {k.lower(): v for k, v in headers.items()}
    try:
        reset = float(h["x-bapi-limit-reset-timestamp"]) / 1000.0
    except (KeyError, ValueError):
        return 1.0
    return max(1.0, min(60.0, reset - clock()))


def limit_transport(inner: Callable | None = None, clock: Callable[[], float] = time.time) -> Callable:
    """A read answered ``retCode`` 10006 becomes a 429 with ``Retry-After`` (from
    ``X-Bapi-Limit-Reset-Timestamp``), so the client waits it out. An order is left alone."""
    inner = inner or urllib_transport

    def transport(method, url, headers, body, timeout):
        resp = _as_response(inner(method, url, headers, body, timeout))
        if method.upper() == "GET" and resp.status == 200 and '"retCode":10006' in resp.text.replace(" ", ""):
            return HttpResponse(429, resp.text, {**dict(resp.headers),
                                                 "Retry-After": f"{_reset_wait(resp.headers, clock):g}"})
        return resp

    return transport


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Bybit V5: signed headers, the rate limiter on, ``retCode`` 10006 understood."""
    return RestClient(base_url, HmacAuth(secrets, _signer), transport=limit_transport(transport, kw.get("clock", time.time)),
                      limiter=RateLimiter(*rate_limit), **kw)


def norm(symbol: str) -> str:
    return symbol.upper().replace("/", "").replace("-", "")


def plain(d: Decimal) -> str:
    return format(d.normalize(), "f")


def _dec(x, what: str) -> Decimal:
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        raise BybitFormatError(f"Bybit's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not d.is_finite():
        raise BybitFormatError(f"Bybit's {what} is not finite", 200)
    return d


def _num(x, what: str) -> float:
    return float(_dec(x, what))


def _step(x: Decimal, step: Decimal, rounding) -> Decimal:
    return x if step <= 0 else (x / step).to_integral_value(rounding) * step


def _ms_ns(x) -> int:
    try:
        return int(x) * 1_000_000
    except (TypeError, ValueError):
        return 0


def result(answer, what: str, scrub: Callable[[str], str] = lambda t: t) -> Mapping:
    """The ``result`` of a V5 envelope; a non-zero ``retCode`` is a ``BybitError``, anything else
    that is not the envelope a ``BybitFormatError``."""
    if not isinstance(answer, Mapping) or not isinstance(answer.get("retCode"), int):
        raise BybitFormatError(f"Bybit's answer to {what} is not a V5 envelope", 200)
    if answer["retCode"] != 0:
        raise BybitError(scrub(f"Bybit {what}: {answer['retCode']} {answer.get('retMsg', '')}".strip())[:300], 200,
                         "", answer["retCode"])
    res = answer.get("result")
    if not isinstance(res, Mapping):
        raise BybitFormatError(f"Bybit's answer to {what} has no result", 200)
    return res


def _rows(res: Mapping, what: str) -> list[Mapping]:
    rows = res.get("list")
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        raise BybitFormatError(f"Bybit's {what} has no list of objects", 200)
    return list(rows)


def parse_order(o: Mapping, client: str, name: str | None = None) -> VenueOrder:
    status = STATUS.get(str(o.get("orderStatus", "")))
    if status is None:
        raise BybitFormatError(f"unknown Bybit order status {o.get('orderStatus')!r}", 200)
    if not o.get("orderId"):
        raise BybitFormatError("a Bybit order without an orderId", 200)
    sign_ = -1.0 if o.get("side") == "Sell" else 1.0
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("rejectReason") if o.get("rejectReason") not in (None, "", "EC_NoError")
                     else o.get("cancelType") or o.get("orderStatus"))
    return VenueOrder(client, str(o["orderId"]), name or str(o.get("symbol", "")), sign_ * _num(o.get("qty") or 0, "qty"),
                      status, _num(o.get("cumExecQty") or 0, "cumExecQty"), reason,
                      _ms_ns(o.get("updatedTime") or o.get("createdTime")))


class BybitAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Bybit unified account, spot only; testnet by default.

    ``quote``: the coin the account is valued in (default ``USDT``). ``symbols``: the names the
    strategy trades (``BTC/USDT``), so positions and fills come back under them."""

    broker = "bybit"
    order_types = ("MKT", "LMT", "STP", "STP LMT")
    MAX_PAGES = 20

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

    def _get(self, path: str, params: Mapping, what: str) -> Mapping:
        return result(self.rest.get(path, params), what, self.rest.scrub)    # type: ignore[union-attr]

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        try:
            self._balances_cache = None
            self._balances()
        except RestError as exc:
            if exc.status in (401, 403) or exc.code in (10003, 10004, 10005, 10010):
                raise RestError("Bybit refused the key (wrong key or secret, the key of another environment: "
                                "mainnet, testnet and demo keys are separate, an IP not bound to it, a missing "
                                "permission, or a US address)", exc.status, exc.body, exc.code) from None
            if exc.code == 10002:
                raise RestError("Bybit refused the timestamp (10002): this computer's clock is off: synchronise it",
                                exc.status, exc.body, exc.code) from None
            raise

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
        """The ``orderLinkId``: 36 characters of letters, digits, ``-`` and ``_`` (Place Order),
        the engine's id when it fits, else a deterministic hash."""
        return client_id if _LINK.fullmatch(client_id) else client_token(client_id)

    # -- reference data ----------------------------------------------------------------------
    def symbol_info(self, symbol: str) -> dict:
        sym = norm(symbol)
        if sym not in self._info:
            rows = _rows(self._get("/v5/market/instruments-info", {"category": "spot", "symbol": sym}, "instruments"),
                         "instruments")
            found = [r for r in rows if r.get("symbol") == sym]
            if not found:
                raise ValueError(f"{sym} is not a Bybit spot symbol")
            s = found[0]
            lot = s.get("lotSizeFilter") if isinstance(s.get("lotSizeFilter"), Mapping) else {}
            price = s.get("priceFilter") if isinstance(s.get("priceFilter"), Mapping) else {}
            self._info[sym] = {"base": str(s.get("baseCoin", "")), "quote": str(s.get("quoteCoin", "")),
                               "status": str(s.get("status", "")),
                               "step": _dec(lot.get("basePrecision") or "0", "basePrecision"),  # type: ignore[union-attr]
                               "min_amt": _dec(lot.get("minOrderAmt") or "0", "minOrderAmt"),  # type: ignore[union-attr]
                               "tick": _dec(price.get("tickSize") or "0", "tickSize")}         # type: ignore[union-attr]
        return self._info[sym]

    def _balances(self) -> dict[str, float]:
        if self._balances_cache is None:
            out: dict[str, float] = {}
            for acct in _rows(self._get("/v5/account/wallet-balance", {"accountType": "UNIFIED"}, "wallet balance"),
                              "wallet balance"):
                coins = acct.get("coin")
                if not isinstance(coins, list):
                    raise BybitFormatError("Bybit's wallet balance has no coin list", 200)
                for c in coins:
                    if not isinstance(c, Mapping):
                        raise BybitFormatError("a Bybit coin balance that is not an object", 200)
                    q = _num(c.get("walletBalance") or 0, "walletBalance")
                    if q:
                        out[str(c.get("coin", ""))] = out.get(str(c.get("coin", "")), 0.0) + q
            self._balances_cache = out
        return self._balances_cache

    def _prices(self) -> dict[str, float]:
        rows = _rows(self._get("/v5/market/tickers", {"category": "spot"}, "tickers"), "tickers")
        return {str(r.get("symbol")): _num(r.get("lastPrice"), "lastPrice") for r in rows if r.get("lastPrice") not in (None, "")}

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        try:
            return self._balances().get(self.symbol_info(symbol)["base"], 0.0)
        except (RestError, ValueError):
            return None

    def translate(self, request: OrderRequest) -> dict:
        if request.order_type not in self.order_types:
            raise ValueError(f"{request.order_type} orders have no Bybit counterpart")
        sym = norm(request.symbol)
        info = self.symbol_info(sym)
        if info["status"] != "Trading":
            raise ValueError(f"{sym} is {info['status'] or 'not trading'} at Bybit")
        side = "Buy" if request.quantity > 0 else "Sell"
        asked = abs(Decimal(str(float(request.quantity))))
        qty = _step(asked, info["step"], ROUND_FLOOR)
        if qty <= 0:
            raise ValueError(f"quantity {plain(asked)} is below {sym}'s base precision ({plain(info['step'])})")
        if side == "Sell":
            held = self.current_position(sym)
            if held is None:
                raise ValueError("the balances could not be read: cannot check a spot sale is covered")
            if float(qty) > held + 1e-12:
                raise ValueError(f"a spot account cannot sell {plain(qty)} {info['base']}: it holds {held:g}")
        limit_like = request.order_type in ("LMT", "STP LMT")
        p: dict = {"category": "spot", "symbol": sym, "side": side, "orderType": "Limit" if limit_like else "Market",
                   "qty": plain(qty), "orderLinkId": self.token_of(request.client_id)}
        if limit_like:
            if request.limit_price is None:
                raise ValueError(f"{request.order_type} needs a limit price")
            if request.tif not in TIFS:
                raise ValueError(f"time in force {request.tif} is not offered at Bybit (GTC, IOC, FOK)")
            price = _step(Decimal(str(float(request.limit_price))), info["tick"], ROUND_FLOOR if side == "Buy" else ROUND_CEILING)
            if info["min_amt"] > 0 and qty * price < info["min_amt"]:
                raise ValueError(f"{plain(qty * price)} {info['quote']} is below {sym}'s minimum order amount "
                                 f"({plain(info['min_amt'])})")
            p.update(price=plain(price), timeInForce=request.tif)
        else:
            if request.tif not in ("DAY", "IOC"):
                raise ValueError("a Bybit market order is immediate or cancel (DAY or IOC)")
            p["marketUnit"] = "baseCoin"                     # a spot market buy counts in the quote coin otherwise
        if request.order_type in ("STP", "STP LMT"):
            if request.stop_price is None:
                raise ValueError(f"{request.order_type} needs a stop price")
            p.update(triggerPrice=plain(_step(Decimal(str(float(request.stop_price))), info["tick"], ROUND_FLOOR)),
                     orderFilter="StopOrder")
        if qty != asked:
            self._queue.append(Notice(f"{request.client_id}: quantity {plain(asked)} rounded down to {plain(qty)} "
                                      f"(base precision {plain(info['step'])})", 0, request.client_id, self.now()))
        self._names.setdefault(sym, request.symbol)
        return p

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["orderLinkId"], request.client_id)
        self._balances_cache = None
        answer = self.rest.post("/v5/order/create", payload)                 # type: ignore[union-attr]
        try:
            res = result(answer, "an order", self.rest.scrub)                 # type: ignore[union-attr]
        except BybitError as exc:
            if exc.code in (10016,):                                          # "server error": ambiguous
                raise RestError(str(exc), 500, "", exc.code) from None
            return VenueOrder(request.client_id, "", request.symbol, float(request.quantity), REJECTED,
                              reason=self.rest.scrub(str(exc)))               # type: ignore[union-attr]
        if not res.get("orderId"):
            raise BybitFormatError("Bybit's answer to an order has no orderId", 200)
        return VenueOrder(request.client_id, str(res["orderId"]), request.symbol, float(request.quantity), WORKING)

    def _order(self, **params) -> Mapping | None:
        rows = _rows(self._get("/v5/order/realtime", {"category": "spot", "openOnly": 1, **params}, "orders"), "orders")
        return rows[0] if rows else None

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: ``GET /v5/order/realtime?orderLinkId=`` (recent closed
        orders included). Nothing found means it never arrived, or it is older than the 500
        closed orders Bybit keeps there."""
        o = self._order(orderLinkId=self.token_of(request.client_id))
        if o is None:
            return None
        v = parse_order(o, request.client_id, request.symbol)
        same = (o.get("side") == ("Buy" if request.quantity > 0 else "Sell")
                and abs(abs(v.quantity) - abs(float(request.quantity))) <= 1e-8 * max(1.0, abs(request.quantity)))
        return v if same else None

    def cancel_order(self, working: _Working) -> None:
        result(self.rest.post("/v5/order/cancel", {"category": "spot", "symbol": norm(working.symbol),  # type: ignore[union-attr]
                                                   "orderId": working.broker_id}), "a cancel", self.rest.scrub)  # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            o = self._order(orderId=w.broker_id)
            if o is None:
                raise BybitFormatError(f"Bybit no longer lists order {w.broker_id}", 200)
            out.append(parse_order(o, w.client_id, w.symbol))
        return out

    def _pages(self, path: str, params: Mapping, what: str) -> list[Mapping]:
        out: list[Mapping] = []
        query = dict(params)
        for _ in range(self.MAX_PAGES):
            res = self._get(path, query, what)
            out.extend(_rows(res, what))
            cursor = res.get("nextPageCursor")
            if not cursor:
                break
            query["cursor"] = cursor
        return out

    def _fills(self, rows: Sequence[Mapping], client_for: Callable[[Mapping], str | None]) -> list[VenueFill]:
        out = []
        prices: dict[str, float] | None = None
        for t in rows:
            client = client_for(t)
            if client is None or t.get("execType", "Trade") != "Trade":
                continue
            if not t.get("execId"):
                raise BybitFormatError("a Bybit execution without an execId", 200)
            sym = str(t.get("symbol", ""))
            info = self.symbol_info(sym)
            price, qty = _num(t.get("execPrice"), "execPrice"), _num(t.get("execQty"), "execQty")
            fee, asset = _num(t.get("execFee") or 0, "execFee"), str(t.get("feeCurrency") or info["quote"])
            if fee and asset == info["base"]:
                fee *= price
            elif fee and asset != info["quote"]:
                prices = self._prices() if prices is None else prices
                rate = prices.get(asset + info["quote"])
                if rate is None:
                    self._queue.append(Notice(f"{client}: a fee of {fee:g} {asset} could not be priced in {info['quote']} "
                                              "and is reported as 0", 0, client, self.now()))
                fee = fee * rate if rate is not None else 0.0
            sign_ = -1.0 if t.get("side") == "Sell" else 1.0
            out.append(VenueFill(client, str(t["execId"]), self.name_of(sym), sign_ * qty, price, fee, _ms_ns(t.get("execTime"))))
        return out

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            rows = self._pages("/v5/execution/list", {"category": "spot", "orderId": w.broker_id, "limit": 100}, "executions")
            out.extend(self._fills(rows, lambda t, w=w: w.client_id if str(t.get("orderId")) == w.broker_id else None))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        """The executions since ``since_ns``, in windows of seven days (the endpoint's maximum)."""
        start, end = since_ns // 1_000_000, self.now() // 1_000_000
        out: list[VenueFill] = []
        while start < end:
            stop = min(end, start + WEEK_MS)
            rows = self._pages("/v5/execution/list", {"category": "spot", "startTime": start, "endTime": stop, "limit": 100},
                               "executions")
            out.extend(self._fills(rows, lambda t: self.client_of(t.get("orderLinkId"))))
            start = stop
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
            self._queue.append(Notice(f"not valued in {self.quote} (no {self.quote} pair): {', '.join(sorted(new))}; "
                                      "left out of the equity", 0, "", self.now()))
        return cash, equity

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        held = {a: q for a, q in self._balances().items() if a != self.quote}
        if not held:
            return []
        prices = self._prices()
        return [(self.name_of(a + self.quote), q, 0.0) for a, q in sorted(held.items()) if a + self.quote in prices]

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._pages("/v5/order/realtime", {"category": "spot", "openOnly": 0, "limit": 50}, "orders"):
            client = self.client_of(o.get("orderLinkId"))
            if client is not None:
                out.append(parse_order(o, client, self.name_of(str(o.get("symbol", "")))))
        return out


__all__ = ["DEFAULT_RATE", "DEMO_URL", "GUARD", "KEY_ENV", "LIVE_ENV", "LIVE_URL", "LIVE_URLS", "PAPER_URL",
           "SECRET_ENV", "STATUS", "BybitAdapter", "BybitError", "BybitFormatError", "credentials",
           "limit_transport", "make_client", "norm", "parse_order", "result", "sign"]
