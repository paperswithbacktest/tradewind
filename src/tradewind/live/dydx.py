"""dYdX v4 adapter: ``DydxAdapter``, the indexer read by REST and orders through a signer you
supply, **experimental**.

Written from dYdX's public documentation (docs.dydx.xyz, read on 2026-12-13: "Connecting to
dYdX" (hosts), the Trading Guide (order id, order flags, short-term and long-term validity,
``node.place_order`` / ``node.cancel_order``), the Indexer Accounts API (paths and parameters),
the ``OrderResponseObject``, ``OrderStatus``, ``FillResponseObject``,
``SubaccountResponseObject``, ``PerpetualPositionResponseObject`` and
``AssetPositionResponseObject`` types; the URLs are in ``CLEANROOM.md``). Never run against
dYdX: its answers in the tests are hand-written from those pages.

**There is no API key.** An order is a transaction signed by the account's wallet and broadcast
to a validator node; the pages read describe it only through the official client
(``node.place_order(wallet, order)``), not the message and signing format. That part therefore
stays **outside** this package, behind the ``OrderNode`` interface: you hand the adapter an
object (built, for instance, on dYdX's own client and your wallet) with ``network``,
``place_order(order: DydxOrder) -> str`` and ``cancel_order(order: DydxOrder) -> str``. The
adapter never sees a mnemonic or a private key; it builds the order, checks the guards, reads
everything back from the indexer.

**Testnet by default.** The indexer is ``https://indexer.v4testnet.dydx.exchange`` and the node
must say ``network == "testnet"``. Mainnet (``https://indexer.dydx.trade``) needs ``live=True``
**and** ``TRADEWIND_DYDX_LIVE=1``, and a node saying ``"mainnet"``.

**Orders.** Long-term limit orders only (``order_flags`` 64, valid until a block time, up to the
documented 95 days): a short-term order (flags 0) is valid 40 blocks and needs the current block
height, which no page read gives a way to obtain. The client id is a 32-bit integer derived from
the engine's id; the adapter finds an order again through the indexer's orders of the
subaccount (``clientId``).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from .adapter import AdapterError
from .alpaca import parse_time
from .guards import RateLimiter, RiskLimits
from .messages import OrderRequest
from .rest import (
    CANCELED,
    FILLED,
    PARTIAL,
    WORKING,
    ModeGuard,
    RestBrokerAdapter,
    RestClient,
    RestError,
    VenueFill,
    VenueOrder,
    _Working,
)

PAPER_URL = "https://indexer.v4testnet.dydx.exchange"
LIVE_URL = "https://indexer.dydx.trade"
ADDRESS_ENV = "DYDX_ADDRESS"
LIVE_ENV = "TRADEWIND_DYDX_LIVE"
GUARD = ModeGuard("dydx", (PAPER_URL,), (LIVE_URL,))
LONG_TERM = 64
MAX_DAYS = 95
DEFAULT_DAYS = 28
DEFAULT_RATE = (120, 60.0)

#: OrderStatus -> the reduced status; an unknown one is an error
STATUS = {"Open": WORKING, "Pending": WORKING, "BestEffortOpened": WORKING, "Untriggered": WORKING,
          "Filled": FILLED, "Canceled": CANCELED, "BestEffortCanceled": CANCELED}


class DydxFormatError(RestError):
    """The indexer answered with something its documentation does not describe."""


@dataclass(frozen=True)
class DydxOrder:
    """What the node is asked to sign and broadcast (sizes and prices in the market's units:
    converting them to quantums and subticks is the node's job)."""

    ticker: str
    side: str                       # BUY or SELL
    size: float
    price: float
    client_id: int                  # 32-bit
    good_til_block_time: int        # epoch seconds
    order_flags: int = LONG_TERM
    time_in_force: str = "GTT"
    subaccount_number: int = 0


class OrderNode(Protocol):
    """Your bridge to a validator node (and your wallet): the only part that signs."""

    network: str                    # "testnet" or "mainnet"

    def place_order(self, order: DydxOrder) -> str: ...
    def cancel_order(self, order: DydxOrder) -> str: ...


def client_id_of(client_id: str) -> int:
    """A deterministic 32-bit client id."""
    return int(hashlib.sha256(client_id.encode()).hexdigest()[:8], 16)


def make_client(*, base_url: str = PAPER_URL, transport: Callable | None = None,
                rate_limit: tuple[int, float] = DEFAULT_RATE, **kw) -> RestClient:
    """A ``RestClient`` on the indexer (public reads: no authentication)."""
    return RestClient(base_url, None, transport=transport, limiter=RateLimiter(*rate_limit), **kw)


def _get(o: Mapping, *names):
    """A field under its camelCase or snake_case name (the type pages print snake_case for orders
    and fills, camelCase for subaccounts: both are read)."""
    for n in names:
        if n in o:
            return o[n]
    return None


def _num(x, what: str) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise DydxFormatError(f"the indexer's {what} is not a number: {str(x)[:40]!r}", 200) from None
    if not math.isfinite(v):
        raise DydxFormatError(f"the indexer's {what} is not finite", 200)
    return v


def parse_order(o: Mapping, client: str) -> VenueOrder:
    if not isinstance(o, Mapping):
        raise DydxFormatError("an indexer order that is not an object", 200)
    status = STATUS.get(str(o.get("status", "")))
    if status is None:
        raise DydxFormatError(f"unknown dYdX order status {o.get('status')!r}", 200)
    if not o.get("id"):
        raise DydxFormatError("an indexer order without an id", 200)
    size = _num(o.get("size"), "size")
    filled = _num(_get(o, "totalFilled", "total_filled") or 0, "totalFilled")
    if status == WORKING and filled > 0:
        status = PARTIAL
    sign = -1.0 if o.get("side") == "SELL" else 1.0
    return VenueOrder(client, str(o["id"]), str(o.get("ticker", "")), sign * size, status, filled,
                      str(o.get("status")) if status == CANCELED else "",
                      parse_time(_get(o, "updatedAt", "updated_at")))


class DydxAdapter(RestBrokerAdapter):
    """A ``BrokerAdapter`` on a dYdX v4 subaccount (perpetuals): the indexer for reading, your
    ``OrderNode`` for placing and cancelling. Testnet by default."""

    broker = "dydx"
    currency = "USD"
    order_types = ("LMT",)

    def __init__(self, rest: RestClient | None = None, *, node: OrderNode | None = None, address: str | None = None,
                 subaccount: int = 0, live: bool = False, limits: RiskLimits | None = None,
                 days: int = DEFAULT_DAYS, **kw):
        super().__init__(rest, guard=GUARD, live=live, limits=limits, **kw)
        self.node = node
        self.address = address
        self.subaccount = int(subaccount)
        if not 0 < days <= MAX_DAYS:
            raise ValueError(f"a long-term order lives 1 to {MAX_DAYS} days")
        self.days = int(days)
        self._orders: dict[str, DydxOrder] = {}

    def _q(self, **extra) -> dict:
        return {"address": self.address, "subaccountNumber": self.subaccount, **extra}

    def open_session(self) -> None:
        import os

        env = os.environ if self.environ is None else self.environ
        if self.rest is None:
            self.rest = make_client()
        self.guard.check(self.rest.base_url, self.live_requested, self.environ)
        self.address = self.address or env.get(ADDRESS_ENV) or None
        if not self.address:
            raise AdapterError(f"the dYdX address is missing: pass address= or set {ADDRESS_ENV}")
        want = "testnet" if self.rest.base_url in self.guard.paper_urls else "mainnet"
        if self.node is not None and getattr(self.node, "network", None) != want:
            raise AdapterError(f"the order node says network={getattr(self.node, 'network', None)!r} but the indexer "
                               f"is the {want}'s: refused")
        self._subaccount()

    def _subaccount(self) -> Mapping:
        data = self.rest.get(f"/v4/addresses/{self.address}/subaccountNumber/{self.subaccount}")   # type: ignore[union-attr]
        sub = data.get("subaccount") if isinstance(data, Mapping) and "subaccount" in data else data
        if not isinstance(sub, Mapping) or "equity" not in sub:
            raise DydxFormatError("the indexer's subaccount has no equity", 200)
        return sub

    # -- orders ------------------------------------------------------------------------------
    def translate(self, request: OrderRequest) -> dict:
        if self.node is None:
            raise ValueError("no order node: give the adapter an OrderNode (your wallet's signer) to place orders")
        if request.order_type != "LMT" or request.limit_price is None:
            raise ValueError("only limit orders are sent (long-term orders; a market order is a short-term order, "
                             "which needs the block height)")
        if request.tif != "GTC":
            raise ValueError("a long-term dYdX order is good until a time: use GTC")
        order = DydxOrder(request.symbol.upper(), "BUY" if request.quantity > 0 else "SELL", abs(float(request.quantity)),
                          float(request.limit_price), client_id_of(request.client_id),
                          int(self.now() // 1_000_000_000) + self.days * 86_400, subaccount_number=self.subaccount)
        return {"order": order}

    def send(self, request: OrderRequest, payload: dict) -> VenueOrder:
        order: DydxOrder = payload["order"]
        self.remember(str(order.client_id), request.client_id)
        try:
            self.node.place_order(order)                                         # type: ignore[union-attr]
        except RestError:
            raise
        except Exception as exc:                                                 # noqa: BLE001 - the node's own errors
            raise RestError(f"the order node failed: {type(exc).__name__}: {exc}", 0) from None
        found = self.recover(request)
        if found is None:
            raise DydxFormatError("the order was broadcast but the indexer does not show it yet", 200)
        self._orders[request.client_id] = order
        return found

    def _list(self) -> list[Mapping]:
        rows = self.rest.get("/v4/orders", self._q(limit=100, returnLatestOrders="true"))     # type: ignore[union-attr]
        if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
            raise DydxFormatError("the indexer's orders are not a list of objects", 200)
        return rows

    def recover(self, request: OrderRequest) -> VenueOrder | None:
        cid = client_id_of(request.client_id)
        for o in self._list():
            if str(_get(o, "clientId", "client_id")) == str(cid):
                v = parse_order(o, request.client_id)
                same = (v.symbol.upper() == request.symbol.upper() and (v.quantity < 0) == (request.quantity < 0)
                        and abs(abs(v.quantity) - abs(float(request.quantity))) < 1e-9)
                return v if same else None
        return None

    def cancel_order(self, working: _Working) -> None:
        order = self._orders.get(working.client_id)
        if order is None or self.node is None:
            raise RestError("this order was not placed in this session: cancel it with your own client", 0)
        try:
            self.node.cancel_order(order)
        except Exception as exc:                                                 # noqa: BLE001
            raise RestError(f"the order node failed to cancel: {type(exc).__name__}: {exc}", 0) from None

    def fetch_orders(self, working: Sequence[_Working]) -> list[VenueOrder]:
        out = []
        for w in working:
            o = self.rest.get(f"/v4/orders/{w.broker_id}")                       # type: ignore[union-attr]
            out.append(parse_order(o, w.client_id))
        return out

    def _fills(self) -> list[Mapping]:
        data = self.rest.get("/v4/fills", self._q(limit=100))                    # type: ignore[union-attr]
        rows = data.get("fills") if isinstance(data, Mapping) else data
        if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
            raise DydxFormatError("the indexer's fills are not a list of objects", 200)
        return rows

    def _as_fill(self, f: Mapping, client: str) -> VenueFill:
        if not f.get("id"):
            raise DydxFormatError("an indexer fill without an id", 200)
        sign = -1.0 if f.get("side") == "SELL" else 1.0
        return VenueFill(client, str(f["id"]), str(f.get("market", "")), sign * _num(f.get("size"), "size"),
                         _num(f.get("price"), "price"), _num(f.get("fee") or 0, "fee"),
                         parse_time(_get(f, "createdAt", "created_at")))

    def fetch_fills(self, working: Sequence[_Working]) -> list[VenueFill]:
        by_id = {w.broker_id: w for w in working}
        return [self._as_fill(f, by_id[str(_get(f, "orderId", "order_id"))].client_id) for f in self._fills()
                if str(_get(f, "orderId", "order_id")) in by_id]

    def fetch_fills_since(self, since_ns: int) -> list[VenueFill]:
        owner = {str(o.get("id")): self._client.get(str(_get(o, "clientId", "client_id"))) for o in self._list()}
        out = []
        for f in self._fills():
            client = owner.get(str(_get(f, "orderId", "order_id")))
            if client is not None:
                fill = self._as_fill(f, client)
                if fill.time >= since_ns:
                    out.append(fill)
        return out

    def fetch_account(self) -> tuple[float | None, float | None]:
        sub = self._subaccount()
        usdc = 0.0
        assets = _get(sub, "assetPositions", "asset_positions") or {}
        for a in (assets.values() if isinstance(assets, Mapping) else assets):
            if isinstance(a, Mapping) and a.get("symbol") == "USDC":
                usdc += _num(a.get("size"), "size") * (-1.0 if a.get("side") == "SHORT" else 1.0)
        return usdc, _num(sub.get("equity"), "equity")

    def fetch_positions(self) -> list[tuple[str, float, float]]:
        sub = self._subaccount()
        perps = _get(sub, "openPerpetualPositions", "open_perpetual_positions") or {}
        out = []
        for p in (perps.values() if isinstance(perps, Mapping) else perps):
            if not isinstance(p, Mapping):
                raise DydxFormatError("an indexer position that is not an object", 200)
            size = abs(_num(p.get("size"), "size"))
            sign = -1.0 if p.get("side") == "SHORT" else 1.0
            out.append((str(p.get("market", "")), sign * size, _num(_get(p, "entryPrice", "entry_price") or 0, "entryPrice")))
        return sorted(out)

    def fetch_open_orders(self) -> list[VenueOrder]:
        out = []
        for o in self._list():
            client = self._client.get(str(_get(o, "clientId", "client_id")))
            if client is not None and STATUS.get(str(o.get("status"))) == WORKING:
                out.append(parse_order(o, client))
        return out


__all__ = ["ADDRESS_ENV", "DEFAULT_DAYS", "GUARD", "LIVE_ENV", "LIVE_URL", "LONG_TERM", "MAX_DAYS", "PAPER_URL",
           "STATUS", "DydxAdapter", "DydxFormatError", "DydxOrder", "OrderNode", "client_id_of", "make_client",
           "parse_order"]
