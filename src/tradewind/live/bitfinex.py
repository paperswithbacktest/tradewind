"""Bitfinex adapter: ``BitfinexAdapter`` on the REST v2 API (exchange wallet, spot), **experimental**.

Written from Bitfinex's public documentation (docs.bitfinex.com, read on 2026-12-13: REST
authentication and its Python recipe, Submit Order, Retrieve Orders, Orders History, Order
Trades, Wallets, Cancel Order, User Info, Tickers, "Requirements and limitations", "Paper
trading", the glossary of order statuses; the URLs are in ``CLEANROOM.md``). Never run against
Bitfinex: its answers in the tests are hand-written from those pages. Treat it as unvalidated
until you have run it on **your own paper-trading sub-account** (``docs/brokers/bitfinex.md``).

**Paper trading is an account, not a host.** Bitfinex's paper trading is a sub-account marked
for it, with its own keys, on the production host ``https://api.bitfinex.com/v2``. The guard is
therefore on the **key**: ``connect`` reads the user info, and only a key whose ``PPT_ENABLED``
is 1 trades without arming. Any other key needs ``live=True`` **and**
``TRADEWIND_BITFINEX_LIVE=1``; without both, ``connect`` refuses.

**Secrets.** ``BITFINEX_API_KEY`` and ``BITFINEX_API_SECRET``. Every authenticated request
carries ``bfx-apikey``, ``bfx-nonce`` (milliseconds, strictly increasing: one key per process)
and ``bfx-signature``, the hex HMAC SHA384 of ``/api/v2/<endpoint>`` + nonce + JSON body.

**Client order id.** ``cid`` is an integer, unique per UTC day: the adapter derives it from the
engine's id and keeps the pair in its state file (keep ``state_path``: an order is recognised as
ours only through it). After an ambiguous failure the active orders are searched by ``cid`` and
``cid_date``, then the day's order history.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import math
import re
from collections.abc import Callable, Mapping, Sequence

from .adapter import AdapterError
from .guards import RateLimiter, RiskLimits
from .messages import Notice, OrderRequest
from .rest import (
    CANCELED,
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
    urllib_transport,
)

LIVE_URL = "https://api.bitfinex.com/v2"
PUBLIC_URL = "https://api-pub.bitfinex.com/v2"
KEY_ENV = "BITFINEX_API_KEY"
SECRET_ENV = "BITFINEX_API_SECRET"
LIVE_ENV = "TRADEWIND_BITFINEX_LIVE"
URL_GUARD = ModeGuard("bitfinex", (), (LIVE_URL,))

#: calls a minute: "between 10 and 90 requests per minute, depending on the endpoint"
DEFAULT_RATE = (10, 60.0)
BLOCK_SECONDS = 60.0
PPT_INDEX = 21
_TICKER = re.compile(r"t[A-Z0-9:]+")


class BitfinexFormatError(RestError):
    """Bitfinex answered with something its documentation does not describe: on an order,
    **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"key": KEY_ENV, "secret": SECRET_ENV}, environ, "Bitfinex credentials")


def signature(path: str, nonce: str, body: str, secret: str) -> str:
    """Hex HMAC SHA384 of ``/api/v2`` + path + nonce + body (the REST authentication recipe)."""
    return hmac.new(secret.encode(), f"/api/v2{path}{nonce}{body}".encode(), hashlib.sha384).hexdigest()


def nonce_signer() -> Callable:
    last = [0]

    def signer(request, secrets: SecretSet, now: float) -> dict:
        if not request.path.startswith("/auth/"):
            return {}
        last[0] = max(last[0] + 1, int(now * 1000))
        nonce = str(last[0])
        body = (request.body or b"").decode()
        return {"bfx-apikey": secrets.get("key"), "bfx-nonce": nonce,
                "bfx-signature": signature(request.path, nonce, body, secrets.get("secret"))}
    return signer


def limit_transport(inner: Callable | None = None) -> Callable:
    """``ERR_RATE_LIMIT`` (the IP is blocked 60 seconds; the HTTP status is not documented):
    on a read or a public call a 429 with ``Retry-After: 60``, waited out; on a write a 400,
    a refusal (the request was not processed)."""
    inner = inner or urllib_transport

    def transport(method, url, headers, body, timeout):
        resp = _as_response(inner(method, url, headers, body, timeout))
        if "ERR_RATE_LIMIT" in resp.text:
            if "/auth/w/" in url:
                return HttpResponse(400, resp.text, dict(resp.headers))
            given = {k.lower() for k in resp.headers}
            extra = {} if "retry-after" in given else {"Retry-After": f"{BLOCK_SECONDS:g}"}
            return HttpResponse(429, resp.text, {**dict(resp.headers), **extra})
        return resp

    return transport


def make_client(secrets: SecretSet, *, base_url: str = LIVE_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on Bitfinex: signed headers with an increasing nonce, the rate limiter on."""
    kw.setdefault("max_wait", BLOCK_SECONDS)
    return RestClient(base_url, HmacAuth(secrets, nonce_signer()), transport=limit_transport(transport),
                      limiter=RateLimiter(*rate_limit), **kw)


def pair_of(symbol: str) -> str:
    """Bitfinex's trading pair: ``tBTCUSD`` of ``BTC/USD``; ``tTESTBTC:TESTUSD`` when a side is
    longer than three letters; a ``t...`` symbol is kept."""
    if _TICKER.fullmatch(symbol):
        return symbol
    base, _, quote = symbol.upper().replace("-", "/").partition("/")
    if not quote:
        raise ValueError(f"{symbol}: give a pair as BASE/QUOTE (BTC/USD) or Bitfinex's tBTCUSD")
    return f"t{base}{quote}" if len(base) == 3 and len(quote) == 3 else f"t{base}:{quote}"


def assets_of(pair: str) -> tuple[str, str]:
    body = pair[1:]
    if ":" in body:
        base, quote = body.split(":", 1)
        return base, quote
    return body[:3], body[3:]


def cid_of(client_id: str) -> int:
    """A deterministic integer client id (under 2**48: a safe JSON integer)."""
    return int(hashlib.sha256(client_id.encode()).hexdigest()[:12], 16)


def _num(x, what: str) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise BitfinexFormatError(f"Bitfinex's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise BitfinexFormatError(f"Bitfinex's {what} is not finite", 200)
    return v


def _row(o, what: str, length: int) -> list:
    if not isinstance(o, list) or len(o) < length:
        raise BitfinexFormatError(f"Bitfinex's {what} is not an array of at least {length} fields", 200)
    return o


def status_of(text: str, active: bool) -> str:
    """The reduced status of an order's ``STATUS`` text (glossary): ``ACTIVE``, ``EXECUTED @ ...``,
    ``PARTIALLY FILLED @ ...`` (still working among the active orders, its rest cancelled in the
    history), ``CANCELED``, ``... CANCELED``, ``INSUFFICIENT BALANCE``, ``RSN_...``."""
    t = str(text or "").upper()
    if t.startswith("ACTIVE"):
        return WORKING
    if t.startswith(("EXECUTED", "FORCED EXECUTED")):
        return FILLED
    if t.startswith("PARTIALLY FILLED"):
        return PARTIAL if active else CANCELED
    if "CANCELED" in t or t.startswith(("INSUFFICIENT", "RSN_")):
        return CANCELED
    raise BitfinexFormatError(f"unknown Bitfinex order status {text!r}", 200)


def parse_order(o, client: str, active: bool, name: str | None = None) -> VenueOrder:
    o = _row(o, "order", 18)
    if o[0] in (None, ""):
        raise BitfinexFormatError("a Bitfinex order without an id", 200)
    orig, left = _num(o[7], "AMOUNT_ORIG"), _num(o[6], "AMOUNT")
    status = status_of(o[13], active)
    filled = max(0.0, abs(orig) - abs(left))
    if status == WORKING and filled > 1e-12:
        status = PARTIAL
    reason = str(o[13]) if status in (CANCELED, REJECTED) else ""
    return VenueOrder(client, str(o[0]), name or str(o[3]), orig, status, filled, reason,
                      int(_num(o[5] or o[4] or 0, "MTS_UPDATE")) * 1_000_000)


class _KeyGuard:
    """The production host is also the paper host: paper is a property of the key."""

    def __init__(self, adapter: BitfinexAdapter):
        self._adapter = adapter
        self.broker, self.env_name = URL_GUARD.broker, URL_GUARD.env_name
        self.paper_urls, self.live_urls = URL_GUARD.paper_urls, URL_GUARD.live_urls

    def armed(self, live: bool, environ=None) -> bool:
        return URL_GUARD.armed(live, environ)

    def check(self, base_url: str, live: bool, environ=None) -> bool:
        if self._adapter.paper is True and base_url.rstrip("/") in URL_GUARD.live_urls:
            return False
        if self._adapter.paper is None:
            raise AdapterError("the Bitfinex key is not checked yet: connect first")
        if not URL_GUARD.armed(live, environ):
            raise AdapterError(f"this Bitfinex key is not a paper-trading sub-account's: it needs live=True and "
                               f"{URL_GUARD.env_name}=1 in the environment (paper is the default)")
        return True


class BitfinexAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Bitfinex exchange wallet (spot), a paper sub-account by default.

    ``quote``: the currency the account is valued in (``USD``; ``TESTUSD`` on a paper account).
    ``symbols``: the names the strategy trades (``BTC/USD``)."""

    broker = "bitfinex"
    order_types = ("MKT", "LMT", "STP", "STP LMT")

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 quote: str = "USD", symbols=(), **kw):
        self.paper: bool | None = None
        super().__init__(rest, guard=URL_GUARD, live=live, limits=limits, **kw)
        self.guard = _KeyGuard(self)                                    # type: ignore[assignment]
        self.quote = quote.upper()
        self.currency = self.quote
        self._names: dict[str, str] = {}
        for s in symbols:
            self._names[pair_of(s)] = s
        self._balances_cache: dict[str, float] | None = None
        self._told: set[str] = set()

    @property
    def mode(self) -> str:
        return "paper" if self.paper else ("LIVE" if self.armed else "paper")

    def _read(self, path: str, body: Mapping | None = None):
        return self.rest.request("POST", path, json_body=body, idempotent=True)     # type: ignore[union-attr]

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ))
        if self.rest.base_url.rstrip("/") not in URL_GUARD.live_urls:
            raise AdapterError(f"{self.rest.base_url} is not Bitfinex's API host: refused")
        try:
            info = self._read("/auth/r/info/user")
        except RestError as exc:
            if exc.status in (401, 403) or "10100" in str(exc) or "apikey" in str(exc).lower():
                raise RestError("Bitfinex refused the key (wrong key or secret, a missing permission, or a nonce "
                                "lower than one already used with this key: one key per process)",
                                exc.status, exc.body, exc.code) from None
            raise
        info = _row(info, "user info", PPT_INDEX + 1)
        self.paper = info[PPT_INDEX] == 1
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        if self.paper:
            self._queue.append(Notice("Bitfinex paper-trading sub-account (PPT_ENABLED): trades are simulated",
                                      0, "", self.now()))

    # -- naming ------------------------------------------------------------------------------
    def name_of(self, pair: str) -> str:
        return self._names.get(pair, pair)

    def client_of(self, cid) -> str | None:
        return self._client.get(str(cid)) if cid not in (None, "") else None

    # -- account -----------------------------------------------------------------------------
    def _balances(self) -> dict[str, float]:
        if self._balances_cache is None:
            rows = self._read("/auth/r/wallets")
            if not isinstance(rows, list):
                raise BitfinexFormatError("Bitfinex's wallets are not an array", 200)
            out: dict[str, float] = {}
            for w in rows:
                w = _row(w, "wallet", 5)
                if w[0] == "exchange":
                    q = _num(w[2] or 0, "BALANCE")
                    if q:
                        out[str(w[1])] = out.get(str(w[1]), 0.0) + q
            self._balances_cache = out
        return self._balances_cache

    def _prices(self) -> dict[str, float]:
        rows = self.rest.request("GET", "/tickers", {"symbols": "ALL"}, url=PUBLIC_URL + "/tickers")   # type: ignore[union-attr]
        if not isinstance(rows, list):
            raise BitfinexFormatError("Bitfinex's tickers are not an array", 200)
        return {str(r[0]): _num(r[7], "LAST_PRICE") for r in rows
                if isinstance(r, list) and len(r) > 7 and str(r[0]).startswith("t") and r[7] is not None}

    def _pair_for(self, asset: str) -> str:
        return f"t{asset}{self.quote}" if len(asset) == 3 and len(self.quote) == 3 else f"t{asset}:{self.quote}"

    def current_position(self, symbol: str) -> float | None:
        try:
            return self._balances().get(assets_of(pair_of(symbol))[0], 0.0)
        except (RestError, ValueError):
            return None

    # -- orders ------------------------------------------------------------------------------
    def translate(self, request: OrderRequest) -> dict:
        pair = pair_of(request.symbol)
        base, _quote = assets_of(pair)
        amount = float(request.quantity)
        if amount < 0:
            held = self.current_position(request.symbol)
            if held is None:
                raise ValueError("the balances could not be read: cannot check a spot sale is covered")
            if -amount > held + 1e-12:
                raise ValueError(f"an exchange wallet cannot sell {-amount:g} {base}: it holds {held:g}")
        t, tif = request.order_type, request.tif
        body: dict = {"symbol": pair, "amount": f"{amount:.10g}", "cid": cid_of(request.client_id)}
        if t == "MKT":
            if tif not in ("DAY", "IOC", "GTC"):
                raise ValueError(f"time in force {tif} is not offered for a Bitfinex market order")
            body.update(type="EXCHANGE MARKET", price="0")
        elif t == "LMT":
            if request.limit_price is None:
                raise ValueError("LMT needs a limit price")
            kind = {"GTC": "EXCHANGE LIMIT", "IOC": "EXCHANGE IOC", "FOK": "EXCHANGE FOK"}.get(tif)
            if kind is None:
                raise ValueError(f"time in force {tif} is not offered at Bitfinex (GTC, IOC, FOK; no day orders)")
            body.update(type=kind, price=f"{float(request.limit_price):.10g}")
        elif t in ("STP", "STP LMT"):
            if request.stop_price is None:
                raise ValueError(f"{t} needs a stop price")
            if tif != "GTC":
                raise ValueError("a Bitfinex stop order stays until cancelled: use GTC")
            body.update(type="EXCHANGE STOP" if t == "STP" else "EXCHANGE STOP LIMIT",
                        price=f"{float(request.stop_price):.10g}")
            if t == "STP LMT":
                if request.limit_price is None:
                    raise ValueError("STP LMT needs a limit price")
                body["price_aux_limit"] = f"{float(request.limit_price):.10g}"
        else:
            raise ValueError(f"{t} orders have no Bitfinex counterpart")
        self._names.setdefault(pair, request.symbol)
        return body

    def _notification(self, answer, what: str):
        """``[MTS, TYPE, MESSAGE_ID, null, DATA, CODE, STATUS, TEXT]``: DATA (the order) on
        SUCCESS; a ``RestError`` with TEXT otherwise."""
        n = _row(answer, f"answer to {what}", 8)
        status = str(n[6] or "")
        if status != "SUCCESS":
            raise RestError(self.rest.scrub(f"Bitfinex {what}: {status} {n[7] or ''}".strip())[:300], 400)  # type: ignore[union-attr]
        data = n[4]
        if isinstance(data, list) and data and isinstance(data[0], list):
            data = data[0]
        return data

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(str(payload["cid"]), request.client_id)
        self._balances_cache = None
        answer = self.rest.post("/auth/w/order/submit", payload)            # type: ignore[union-attr]
        try:
            order = self._notification(answer, "an order")
        except BitfinexFormatError:
            raise
        except RestError as exc:
            return VenueOrder(request.client_id, "", request.symbol, float(request.quantity), REJECTED, reason=str(exc))
        v = parse_order(order, request.client_id, True, request.symbol)
        return v

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        cid = cid_of(request.client_id)
        day = _dt.datetime.fromtimestamp(self.now() / 1e9, _dt.timezone.utc).date().isoformat()
        rows = self._read("/auth/r/orders", {"cid": cid, "cid_date": day})
        if not isinstance(rows, list):
            raise BitfinexFormatError("Bitfinex's orders are not an array", 200)
        active = True
        found = [o for o in rows if isinstance(o, list) and len(o) > 2 and o[2] == cid]
        if not found:
            start = int(_dt.datetime.fromisoformat(day).replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
            hist = self._read("/auth/r/orders/hist", {"start": start, "limit": 2500})
            found = [o for o in hist or [] if isinstance(o, list) and len(o) > 2 and o[2] == cid]
            active = False
        if not found:
            return None
        v = parse_order(found[0], request.client_id, active, request.symbol)
        same = (v.quantity < 0) == (request.quantity < 0) and abs(abs(v.quantity) - abs(float(request.quantity))) < 1e-9
        return v if same else None

    def cancel_order(self, working: _Working) -> None:
        self._notification(self.rest.post("/auth/w/order/cancel", {"id": int(working.broker_id)}), "a cancel")  # type: ignore[union-attr]

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        ids = [int(w.broker_id) for w in working]
        by_id = {w.broker_id: w for w in working}
        active = {str(o[0]): o for o in self._read("/auth/r/orders", {"id": ids}) or [] if isinstance(o, list)}
        out = [parse_order(o, by_id[i].client_id, True, by_id[i].symbol) for i, o in active.items() if i in by_id]
        gone = [i for i in ids if str(i) not in active]
        if gone:
            for o in self._read("/auth/r/orders/hist", {"id": gone}) or []:
                if isinstance(o, list) and str(o[0]) in by_id:
                    out.append(parse_order(o, by_id[str(o[0])].client_id, False, by_id[str(o[0])].symbol))
        return out

    def _trades(self, pair: str, order_id: str, client: str) -> list[VenueFill]:
        rows = self._read(f"/auth/r/order/{pair}:{order_id}/trades")
        if not isinstance(rows, list):
            raise BitfinexFormatError("Bitfinex's order trades are not an array", 200)
        out = []
        prices: dict[str, float] | None = None
        base, quote = assets_of(pair)
        for t in rows:
            t = _row(t, "trade", 11)
            price, qty = _num(t[5], "EXEC_PRICE"), _num(t[4], "EXEC_AMOUNT")
            fee, cur = abs(_num(t[9] or 0, "FEE")), str(t[10] or quote)
            if fee and cur == base:
                fee *= price
            elif fee and cur != quote:
                prices = self._prices() if prices is None else prices
                rate = prices.get(f"t{cur}{quote}") or prices.get(f"t{cur}:{quote}")
                if rate is None:
                    self._queue.append(Notice(f"{client}: a fee of {fee:g} {cur} could not be priced in {quote} and is "
                                              "reported as 0", 0, client, self.now()))
                fee = fee * rate if rate is not None else 0.0
            out.append(VenueFill(client, f"{pair}:{t[0]}", self.name_of(pair), qty, price, fee,
                                 int(_num(t[2], "MTS")) * 1_000_000))
        return out

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            out.extend(self._trades(pair_of(w.symbol), w.broker_id, w.client_id))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        """The trades of our orders in the order history since ``since_ns`` (kept two weeks;
        an order's trades are served for ten days)."""
        out: list[VenueFill] = []
        rows = self._read("/auth/r/orders/hist", {"start": since_ns // 1_000_000, "limit": 2500}) or []
        rows = list(rows) + list(self._read("/auth/r/orders") or [])
        for o in rows:
            o = _row(o, "order", 18)
            client = self.client_of(o[2])
            if client is not None and abs(_num(o[7], "AMOUNT_ORIG")) > abs(_num(o[6], "AMOUNT")):
                out.extend(f for f in self._trades(str(o[3]), str(o[0]), client) if f.time >= since_ns)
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
                p = prices.get(self._pair_for(asset))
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
        return [(self.name_of(self._pair_for(a)), q, 0.0) for a, q in sorted(held.items()) if self._pair_for(a) in prices]

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._read("/auth/r/orders") or []:
            o = _row(o, "order", 18)
            client = self.client_of(o[2])
            if client is not None:
                out.append(parse_order(o, client, True, self.name_of(str(o[3]))))
        return out


__all__ = ["DEFAULT_RATE", "KEY_ENV", "LIVE_ENV", "LIVE_URL", "PUBLIC_URL", "SECRET_ENV", "BitfinexAdapter",
           "BitfinexFormatError", "assets_of", "cid_of", "credentials", "limit_transport", "make_client",
           "nonce_signer", "pair_of", "parse_order", "signature", "status_of"]
