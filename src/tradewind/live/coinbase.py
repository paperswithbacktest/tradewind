"""Coinbase Advanced Trade adapter: ``CoinbaseAdapter`` on the spot REST API, **experimental**.

Written from Coinbase's public documentation (docs.cdp.coinbase.com, read on 2026-12-13: the
Advanced Trade REST overview, "API Key Authentication", Create Order, Get Order, List Orders,
List Fills, Cancel Orders, List Accounts, Get Product, the sandbox page; the URLs are in
``CLEANROOM.md``). Never run against Coinbase: its answers in the tests are hand-written from
those pages. Treat it as unvalidated until you have run it with **your own key**
(``docs/brokers/coinbase.md`` lists what to check).

**No paper trading.** Coinbase's sandbox (``https://api-sandbox.coinbase.com``) answers
"static and pre-defined" responses for the accounts and orders endpoints: it is the default
here, so nothing trades unless armed, but it executes nothing. The production URL
(``https://api.coinbase.com/api/v3/brokerage``) is refused unless the adapter is built with
``live=True`` **and** the environment holds ``TRADEWIND_COINBASE_LIVE=1``.

**Secrets.** ``COINBASE_API_KEY_NAME`` (``organizations/{org_id}/apiKeys/{key_id}``) and
``COINBASE_API_PRIVATE_KEY`` (the PEM EC private key). Every request carries a fresh ES256 JWT
(``kid`` and ``sub`` the key name, ``iss`` ``cdp``, ``nbf`` now, ``exp`` now + 120 s, ``uri``
"METHOD host/path", a random ``nonce`` in the header). ES256 needs an elliptic-curve signature
that the standard library does not have: ``pip install 'tradewind[coinbase]'`` (the
``cryptography`` package), or hand the adapter another ``sign(message, pem) -> r||s`` function.

**Client order id.** Coinbase documents ``client_order_id`` as required and unique: "If it isn't
unique, no new order is created and the existing order with that ID is returned." The adapter
still never resends: after an ambiguous failure it lists the recent orders and matches it.
"""

from __future__ import annotations

import base64
import json
import re
import secrets as _secrets
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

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

PAPER_URL = "https://api-sandbox.coinbase.com/api/v3/brokerage"
LIVE_URL = "https://api.coinbase.com/api/v3/brokerage"
KEY_NAME_ENV = "COINBASE_API_KEY_NAME"
PRIVATE_KEY_ENV = "COINBASE_API_PRIVATE_KEY"
LIVE_ENV = "TRADEWIND_COINBASE_LIVE"
GUARD = ModeGuard("coinbase", (PAPER_URL,), (LIVE_URL,))

#: calls a minute: the REST rate-limit page could not be read (HTTP 404), so this is only a
#: guard; a 429 and its ``Retry-After`` are what is obeyed
DEFAULT_RATE = (300, 60.0)
JWT_SECONDS = 120
_HASHED = re.compile(r"tw[0-9a-f]{24}")
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: Coinbase order status -> the reduced status (Get Order); an unknown one is an error
STATUS = {
    "PENDING": WORKING, "OPEN": WORKING, "QUEUED": WORKING, "CANCEL_QUEUED": WORKING, "EDIT_QUEUED": WORKING,
    "FILLED": FILLED, "CANCELLED": CANCELED, "EXPIRED": EXPIRED, "FAILED": REJECTED,
}


class CoinbaseFormatError(RestError):
    """Coinbase answered with something its documentation does not describe (status 2xx): on an
    order, **ambiguous**, never a refusal."""


def credentials(environ: Mapping[str, str] | None = None) -> SecretSet:
    return SecretSet.from_env({"key_name": KEY_NAME_ENV, "private_key": PRIVATE_KEY_ENV}, environ,
                              "Coinbase credentials")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def es256_sign(message: bytes, pem: str) -> bytes:
    """ECDSA P-256 over SHA-256, as the 64 bytes ``r || s`` a JWT carries. Needs the optional
    ``cryptography`` package (``tradewind[coinbase]``)."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    except ImportError:
        raise RestError("Coinbase keys sign with ES256, which needs the cryptography package: "
                        "pip install 'tradewind[coinbase]'") from None
    key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise RestError("the Coinbase private key is not an EC key (ECDSA is required; Ed25519 is not supported)")
    r, s = decode_dss_signature(key.sign(message, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def build_jwt(method: str, url: str, key_name: str, pem: str, now: float,
              sign: Callable[[bytes, str], bytes] = es256_sign, nonce: str | None = None) -> str:
    """The per-request JWT of "API Key Authentication": ``uri`` is "METHOD host/path"."""
    parts = urllib.parse.urlsplit(url)
    header = {"alg": "ES256", "kid": key_name, "nonce": nonce or _secrets.token_hex(16), "typ": "JWT"}
    claims = {"sub": key_name, "iss": "cdp", "nbf": int(now), "exp": int(now) + JWT_SECONDS,
              "uri": f"{method.upper()} {parts.netloc}{parts.path}"}
    head = _b64(json.dumps(header, separators=(",", ":")).encode()) + "." + \
        _b64(json.dumps(claims, separators=(",", ":")).encode())
    return head + "." + _b64(sign(head.encode(), pem))


def jwt_signer(sign: Callable[[bytes, str], bytes] = es256_sign) -> Callable:
    def signer(request, secrets: SecretSet, now: float) -> dict:
        token = build_jwt(request.method, request.url, secrets.get("key_name"), secrets.get("private_key"), now, sign)
        return {"Authorization": f"Bearer {token}"}
    return signer


def make_client(secrets: SecretSet, *, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, sign: Callable[[bytes, str], bytes] = es256_sign,
                **kw) -> RestClient:
    """A ``RestClient`` on Coinbase Advanced Trade: a fresh JWT per request, the rate limiter on."""
    return RestClient(base_url, HmacAuth(secrets, jwt_signer(sign)), transport=transport,
                      limiter=RateLimiter(*rate_limit), **kw)


def product_of(symbol: str) -> str:
    """Coinbase's product id (``BTC-USD``) of ``BTC/USD`` or ``btc-usd``."""
    return symbol.upper().replace("/", "-")


def plain(d: Decimal) -> str:
    return format(d.normalize(), "f")


def _dec(x, what: str) -> Decimal:
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        raise CoinbaseFormatError(f"Coinbase's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not d.is_finite():
        raise CoinbaseFormatError(f"Coinbase's {what} is not finite", 200)
    return d


def _num(x, what: str) -> float:
    return float(_dec(x, what))


def _step(x: Decimal, step: Decimal, rounding) -> Decimal:
    return x if step <= 0 else (x / step).to_integral_value(rounding) * step


def _size_of(o: Mapping) -> float:
    conf = o.get("order_configuration")
    if isinstance(conf, Mapping):
        for v in conf.values():
            if isinstance(v, Mapping) and v.get("base_size") not in (None, ""):
                return _num(v["base_size"], "base_size")
    return 0.0


def parse_order(o: Mapping, client: str, name: str | None = None) -> VenueOrder:
    """A Coinbase order object (Get Order, List Orders) as a ``VenueOrder``."""
    if not isinstance(o, Mapping):
        raise CoinbaseFormatError("Coinbase answered an order that is not an object", 200)
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise CoinbaseFormatError(f"unknown Coinbase order status {o.get('status')!r}", 200)
    if not o.get("order_id"):
        raise CoinbaseFormatError("a Coinbase order without an order_id", 200)
    filled = _num(o.get("filled_size") or 0, "filled_size")
    if status == WORKING and filled > 0:
        status = PARTIAL
    sign = -1.0 if o.get("side") == "SELL" else 1.0
    reason = ""
    if status in (REJECTED, CANCELED, EXPIRED):
        reason = str(o.get("reject_reason") or o.get("cancel_message") or o.get("status"))
    return VenueOrder(client, str(o["order_id"]), name or str(o.get("product_id", "")), sign * _size_of(o), status,
                      filled, reason, parse_time(o.get("last_fill_time") or o.get("created_time")))


def _rfc3339(ns: int) -> str:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(ns / 1e9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CoinbaseAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a Coinbase Advanced Trade spot account; the static sandbox by default.

    ``quote``: the currency the account is valued in (default ``USD``). ``symbols``: the names the
    strategy trades (``BTC/USD``), so positions and fills come back under them."""

    broker = "coinbase"
    order_types = ("MKT", "LMT", "STP LMT")
    MAX_PAGES = 20

    def __init__(self, rest: RestClient | None = None, *, live: bool = False, limits: RiskLimits | None = None,
                 quote: str = "USD", symbols=(), own_prefixes: Sequence[str] = ("twa-", "tw-"), **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.quote = quote.upper()
        self.currency = self.quote
        self.own_prefixes = tuple(own_prefixes)
        self._names: dict[str, str] = {product_of(s): s for s in symbols}
        self._products: dict[str, dict] = {}
        self._balances_cache: dict[str, float] | None = None
        self._told: set[str] = set()

    # -- connection --------------------------------------------------------------------------
    def open_session(self) -> None:
        if self.rest is None:
            self.rest = make_client(credentials(self.environ), base_url=PAPER_URL)
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        try:
            self._balances_cache = None
            self._balances()
        except RestError as exc:
            if exc.status == 401:
                raise RestError("Coinbase refused the key (401): wrong key name or private key, an expired JWT "
                                "(check this computer's clock), or a key without the view permission",
                                401, exc.body, exc.code) from None
            raise
        if self.rest.base_url == PAPER_URL:
            self._queue.append(Notice("Coinbase's sandbox answers static responses: nothing is matched or filled",
                                      0, "", self.now()))

    # -- naming ------------------------------------------------------------------------------
    def name_of(self, product: str) -> str:
        return self._names.get(product_of(product), product)

    def client_of(self, token) -> str | None:
        token = str(token or "")
        known = self._client.get(token)
        if known is not None:
            return known
        if token.startswith(self.own_prefixes) or _HASHED.fullmatch(token):
            return token
        return None

    def token_of(self, client_id: str) -> str:
        """The ``client_order_id`` sent: the engine's id when it is plain (letters, digits, ``-``,
        ``_``, up to 64), else a deterministic hash (the pages give no allowed set: a cautious one)."""
        return client_id if _CLIENT_ID.fullmatch(client_id) else client_token(client_id)

    # -- reference data ----------------------------------------------------------------------
    def product(self, symbol: str) -> dict:
        pid = product_of(symbol)
        if pid not in self._products:
            try:
                p = self.rest.get(f"/products/{pid}")                       # type: ignore[union-attr]
            except RestError as exc:
                if exc.status in (400, 404):
                    raise ValueError(f"{pid} is not a Coinbase product") from None
                raise
            if not isinstance(p, Mapping) or not p.get("base_currency_id"):
                raise CoinbaseFormatError(f"Coinbase's product {pid} has no base_currency_id", 200)
            self._products[pid] = {
                "base": str(p.get("base_currency_id")), "quote": str(p.get("quote_currency_id", "")),
                "step": _dec(p.get("base_increment") or "0", "base_increment"),
                "tick": _dec(p.get("quote_increment") or "0", "quote_increment"),
                "min": _dec(p.get("base_min_size") or "0", "base_min_size"),
                "blocked": bool(p.get("trading_disabled") or p.get("is_disabled") or p.get("cancel_only")),
                "limit_only": bool(p.get("limit_only")),
                "price": p.get("price"),
            }
        return self._products[pid]

    def _pages(self, path: str, key: str, params: Mapping | None = None) -> list[Mapping]:
        out: list[Mapping] = []
        query = dict(params or {})
        for _ in range(self.MAX_PAGES):
            data = self.rest.get(path, query)                               # type: ignore[union-attr]
            if not isinstance(data, Mapping) or not isinstance(data.get(key), list):
                raise CoinbaseFormatError(f"Coinbase's {path} has no {key} list", 200)
            if not all(isinstance(r, Mapping) for r in data[key]):
                raise CoinbaseFormatError(f"Coinbase's {key} are not objects", 200)
            out.extend(data[key])
            cursor = data.get("cursor")
            if not cursor or data.get("has_next") is False or not data[key]:
                break
            query["cursor"] = cursor
        return out

    def _balances(self) -> dict[str, float]:
        if self._balances_cache is None:
            out: dict[str, float] = {}
            for a in self._pages("/accounts", "accounts", {"limit": 250}):
                cur = str(a.get("currency", ""))
                total = 0.0
                for part in ("available_balance", "hold"):
                    box = a.get(part)
                    if isinstance(box, Mapping):
                        total += _num(box.get("value") or 0, part)
                if total:
                    out[cur] = out.get(cur, 0.0) + total
            self._balances_cache = out
        return self._balances_cache

    def _price(self, asset: str) -> float | None:
        try:
            p = self.product(f"{asset}-{self.quote}")
        except ValueError:
            return None
        return _num(p["price"], "price") if p.get("price") not in (None, "") else None

    # -- orders ------------------------------------------------------------------------------
    def current_position(self, symbol: str) -> float | None:
        try:
            return self._balances().get(self.product(symbol)["base"], 0.0)
        except (RestError, ValueError):
            return None

    def translate(self, request: OrderRequest) -> dict:
        pid = product_of(request.symbol)
        info = self.product(pid)
        if info["blocked"]:
            raise ValueError(f"{pid} is not open for new orders at Coinbase (disabled or cancel only)")
        side = "BUY" if request.quantity > 0 else "SELL"
        asked = abs(Decimal(str(float(request.quantity))))
        size = _step(asked, info["step"], ROUND_FLOOR)
        if size <= 0 or size < info["min"]:
            raise ValueError(f"size {plain(asked)} is below {pid}'s minimum ({plain(info['min'])})")
        if side == "SELL":
            held = self.current_position(pid)
            if held is None:
                raise ValueError("the balances could not be read: cannot check a spot sale is covered")
            if float(size) > held + 1e-12:
                raise ValueError(f"a spot account cannot sell {plain(size)} {info['base']}: it holds {held:g}")

        def price(x: float) -> str:
            return plain(_step(Decimal(str(float(x))), info["tick"], ROUND_FLOOR if side == "BUY" else ROUND_CEILING))

        t, tif = request.order_type, request.tif
        if t == "MKT":
            if info["limit_only"]:
                raise ValueError(f"{pid} takes limit orders only at the moment")
            if tif not in ("DAY", "IOC"):
                raise ValueError("a Coinbase market order is immediate or cancel (DAY or IOC)")
            conf = {"market_market_ioc": {"base_size": plain(size)}}
        elif t == "LMT":
            if request.limit_price is None:
                raise ValueError("LMT needs a limit price")
            key = {"GTC": "limit_limit_gtc", "IOC": "sor_limit_ioc", "FOK": "limit_limit_fok"}.get(tif)
            if key is None:
                raise ValueError(f"time in force {tif} is not offered for Coinbase limit orders (GTC, IOC, FOK)")
            conf = {key: {"base_size": plain(size), "limit_price": price(request.limit_price)}}
        elif t == "STP LMT":
            if request.limit_price is None or request.stop_price is None:
                raise ValueError("STP LMT needs a limit and a stop price")
            if tif != "GTC":
                raise ValueError("a Coinbase stop-limit order is GTC (or GTD with an end time, not offered here)")
            conf = {"stop_limit_stop_limit_gtc": {
                "base_size": plain(size), "limit_price": price(request.limit_price),
                "stop_price": price(request.stop_price),
                "stop_direction": "STOP_DIRECTION_STOP_UP" if side == "BUY" else "STOP_DIRECTION_STOP_DOWN"}}
        else:
            raise ValueError(f"{t} orders have no Coinbase counterpart")
        if size != asked:
            self._queue.append(Notice(f"{request.client_id}: size {plain(asked)} rounded down to {plain(size)} "
                                      f"(base increment {plain(info['step'])})", 0, request.client_id, self.now()))
        self._names.setdefault(pid, request.symbol)
        return {"client_order_id": self.token_of(request.client_id), "product_id": pid, "side": side,
                "order_configuration": conf}

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        self.remember(payload["client_order_id"], request.client_id)
        self._balances_cache = None
        answer = self.rest.post("/orders", payload)                          # type: ignore[union-attr]
        if not isinstance(answer, Mapping) or not isinstance(answer.get("success"), bool):
            raise CoinbaseFormatError("Coinbase's answer to an order has no success flag", 200)
        if not answer["success"]:
            e = answer.get("error_response")
            if not isinstance(e, Mapping):
                raise CoinbaseFormatError("Coinbase refused an order without an error_response", 200)
            why = " ".join(str(x) for x in (e.get("new_order_failure_reason") or e.get("error"), e.get("message"))
                           if x)
            return VenueOrder(request.client_id, "", request.symbol, float(request.quantity), REJECTED,
                              reason=self.rest.scrub(why or "refused by Coinbase"))     # type: ignore[union-attr]
        ok = answer.get("success_response")
        if not isinstance(ok, Mapping) or not ok.get("order_id"):
            raise CoinbaseFormatError("Coinbase's answer to an order has no order_id", 200)
        return VenueOrder(request.client_id, str(ok["order_id"]), request.symbol, float(request.quantity), WORKING)

    def _orders(self, **params) -> list[Mapping]:
        return self._pages("/orders/historical/batch", "orders", params)

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        """After an ambiguous failure: the product's recent orders searched for our
        ``client_order_id`` (List Orders has no filter on it)."""
        token = self.token_of(request.client_id)
        pid = product_of(request.symbol)
        start = _rfc3339(self.now() - 86_400 * 1_000_000_000)
        for o in self._orders(product_ids=pid, start_date=start):
            if o.get("client_order_id") == token:
                v = parse_order(o, request.client_id, request.symbol)
                same = (o.get("side") == ("BUY" if request.quantity > 0 else "SELL")
                        and abs(abs(v.quantity) - abs(float(request.quantity))) <= 1e-8 * max(1.0, abs(request.quantity)))
                return v if same else None
        return None

    def cancel_order(self, working: _Working) -> None:
        r = self.rest.post("/orders/batch_cancel", {"order_ids": [working.broker_id]})   # type: ignore[union-attr]
        results = r.get("results") if isinstance(r, Mapping) else None
        if not isinstance(results, list) or not results or not isinstance(results[0], Mapping):
            raise CoinbaseFormatError("Coinbase's answer to a cancel has no results", 200)
        if not results[0].get("success"):
            raise RestError(f"Coinbase did not cancel: {results[0].get('failure_reason') or 'no reason given'}", 200)

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            data = self.rest.get(f"/orders/historical/{w.broker_id}")         # type: ignore[union-attr]
            o = data.get("order") if isinstance(data, Mapping) else None
            out.append(parse_order(o, w.client_id, w.symbol))                  # type: ignore[arg-type]
        return out

    def _fills(self, rows: Sequence[Mapping], client_for: Callable[[str], str | None]) -> list[VenueFill]:
        out = []
        for f in rows:
            client = client_for(str(f.get("order_id", "")))
            if client is None:
                continue
            if f.get("trade_type", "FILL") != "FILL":
                key = f"adjusted:{f.get('entry_id')}"
                if key not in self._told:
                    self._told.add(key)
                    self._queue.append(Notice(f"{client}: Coinbase posted a {f.get('trade_type')} fill "
                                              f"({f.get('entry_id')}); not applied, reconcile with the account", 0,
                                              client, self.now()))
                continue
            if not f.get("entry_id"):
                raise CoinbaseFormatError("a Coinbase fill without an entry_id", 200)
            qty = _num(f.get("size"), "size")
            if f.get("size_in_quote") is True:
                qty = qty / _num(f.get("price"), "price")
            sign = -1.0 if f.get("side") == "SELL" else 1.0
            out.append(VenueFill(client, str(f["entry_id"]), self.name_of(str(f.get("product_id", ""))), sign * qty,
                                 _num(f.get("price"), "price"), _num(f.get("commission") or 0, "commission"),
                                 parse_time(f.get("trade_time") or f.get("sequence_timestamp"))))
        return out

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        out: list[VenueFill] = []
        for w in working:
            rows = self._pages("/orders/historical/fills", "fills", {"order_ids": w.broker_id})
            out.extend(self._fills(rows, lambda oid, w=w: w.client_id if oid == w.broker_id else None))
        return out

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        start = _rfc3339(since_ns)
        owner = {str(o.get("order_id")): self.client_of(o.get("client_order_id")) for o in self._orders(start_date=start)}
        rows = self._pages("/orders/historical/fills", "fills", {"start_sequence_timestamp": start})
        return [f for f in self._fills(rows, owner.get) if f.time >= since_ns]

    def fetch_account(self) -> tuple[float | None, float | None]:
        self._balances_cache = None
        balances = self._balances()
        cash = balances.get(self.quote, 0.0)
        equity, unpriced = cash, []
        for asset, qty in balances.items():
            if asset == self.quote:
                continue
            p = self._price(asset)
            if p is None:
                unpriced.append(asset)
            else:
                equity += qty * p
        new = [a for a in unpriced if a not in self._told]
        if new:
            self._told.update(new)
            self._queue.append(Notice(f"not valued in {self.quote} (no {self.quote} product): {', '.join(sorted(new))}; "
                                      "left out of the equity", 0, "", self.now()))
        return cash, equity

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        out = []
        for asset, qty in sorted(self._balances().items()):
            if asset != self.quote and self._price(asset) is not None:
                out.append((self.name_of(f"{asset}-{self.quote}"), qty, 0.0))
        return out

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._orders(order_status="OPEN"):
            client = self.client_of(o.get("client_order_id"))
            if client is not None:
                out.append(parse_order(o, client, self.name_of(str(o.get("product_id", "")))))
        return out


__all__ = ["DEFAULT_RATE", "GUARD", "KEY_NAME_ENV", "LIVE_ENV", "LIVE_URL", "PAPER_URL", "PRIVATE_KEY_ENV", "STATUS",
           "CoinbaseAdapter", "CoinbaseFormatError", "build_jwt", "credentials", "es256_sign", "jwt_signer",
           "make_client", "parse_order", "product_of"]
