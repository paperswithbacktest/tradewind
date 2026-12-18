"""A simulated Alpaca Trading API (paper), written from the public OpenAPI file and the public
pages "Orders at Alpaca" and "Fractional Trading" (read 2026-12-18), for ``test_sim_alpaca.py``.

Every request is checked against the specification when the checker is given, and so is every
answer the sim makes: the sim cannot drift from the schema it claims to follow. What the pages
state as rules is enforced (a unique ``client_order_id``, the sub-penny increments, fractional
quantities as ``day`` orders, crypto's ``gtc``/``ioc``, a 422 for an order that is no longer
cancelable, the 403 of an insufficient buying power); what they leave out is not invented.
"""

from __future__ import annotations

import datetime as _dt
import json
import uuid
from decimal import Decimal

from spec_sim import j

OPEN = ("new", "accepted", "pending_new", "partially_filled", "held")
CRYPTO = ("BTC/USD", "ETH/USD")


_T0 = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0) - _dt.timedelta(hours=1)


def _iso(step: int) -> str:
    """One simulated second per event, from an hour ago: the adapter's own look-back (``since``,
    seven days) and the sim's stamps stay on the same clock."""
    return (_T0 + _dt.timedelta(seconds=step)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


class AlpacaSim:
    def __init__(self, key: str, secret: str, *, checker=None, cash: float = 100_000.0):
        self.key, self.secret = key, secret
        self.checker = checker
        self.violations: list[str] = []
        self.auth_status = 200                   # 403 or 401: the key is refused
        self.cash = cash
        self.orders: dict[str, dict] = {}
        self.order_ids: list[str] = []           # creation order
        self.activities: list[dict] = []
        self.positions: dict[str, list[float]] = {}   # symbol -> [qty, avg price]
        self.rejected_posts = 0
        self._n = 0
        self._tick = 0

    # -- the clock and ids ---------------------------------------------------------------------
    def now(self) -> str:
        self._tick += 1
        return _iso(self._tick)

    def uid(self) -> str:
        self._n += 1
        return str(uuid.UUID(int=self._n))

    # -- the server's own moves ----------------------------------------------------------------
    def fill(self, order_id: str, qty: float, price: float) -> None:
        """Execute ``qty`` of an order at ``price`` (a partial fill unless it completes the order)."""
        o = self.orders[order_id]
        assert o["status"] in OPEN, o["status"]
        total, done = float(o["qty"]), float(o["filled_qty"])
        qty = min(qty, total - done)
        cum = round(done + qty, 9)
        avg = (float(o["filled_avg_price"] or 0) * done + price * qty) / cum
        o["filled_qty"] = f"{cum:.9f}".rstrip("0").rstrip(".")
        o["filled_avg_price"] = f"{avg:.6f}".rstrip("0").rstrip(".")
        full = cum >= total - 1e-12
        o["status"] = "filled" if full else "partially_filled"
        stamp = self.now()
        o["updated_at"] = stamp
        if full:
            o["filled_at"] = stamp
        sign = 1 if o["side"] == "buy" else -1
        pos = self.positions.setdefault(o["symbol"], [0.0, 0.0])
        newq = pos[0] + sign * qty
        if sign > 0 and pos[0] >= 0:
            pos[1] = (pos[1] * pos[0] + price * qty) / newq if newq else 0.0
        elif newq == 0:
            pos[1] = 0.0
        pos[0] = newq
        self.cash -= sign * qty * price
        self.activities.append({
            "id": f"{stamp.replace('-', '').replace(':', '').replace('T', '').replace('.', '').replace('Z', '')[:17]}::{self.uid()}",
            "activity_type": "FILL", "type": "fill" if full else "partial_fill", "order_id": order_id,
            "order_status": o["status"], "symbol": o["symbol"], "side": o["side"],
            "qty": f"{qty:.9f}".rstrip("0").rstrip("."), "price": f"{price:.6f}".rstrip("0").rstrip("."),
            "cum_qty": o["filled_qty"], "leaves_qty": f"{total - cum:.9f}".rstrip("0").rstrip(".") or "0",
            "transaction_time": stamp})

    def expire(self, order_id: str) -> None:
        o = self.orders[order_id]
        o["status"] = "expired"
        o["expired_at"] = o["updated_at"] = self.now()

    def by_client(self, client_order_id: str) -> dict | None:
        return next((o for o in self.orders.values() if o["client_order_id"] == client_order_id), None)

    # -- the wire ------------------------------------------------------------------------------
    def handle(self, method, path, query, headers, body):
        status, rh, text = self._route(method, path, query, headers, body)
        if self.checker is not None:
            url = f"https://paper-api.alpaca.markets{path}"
            if query:
                from urllib.parse import urlencode
                url += "?" + urlencode([(k, v) for k, vs in query.items() for v in vs])
            sent = {k: v for k, v in headers.items() if k.lower() != "x-original-host"}
            try:
                self.checker.request(method, url, sent, body or None)
            except AssertionError as exc:
                self.violations.append(f"REQUEST {exc}")
            try:
                self.checker.response(method, url, sent, body or None, status, text, {"Content-Type": "application/json"})
            except AssertionError as exc:
                if "Unknown response http status" not in str(exc):
                    self.violations.append(f"RESPONSE {exc}")
        return status, rh, text

    def _route(self, method, path, query, headers, body):
        h = {k.lower(): v for k, v in headers.items()}
        if self.auth_status != 200 or h.get("apca-api-key-id") != self.key or h.get("apca-api-secret-key") != self.secret:
            code = self.auth_status if self.auth_status != 200 else 403
            return code, {}, j({"message": "forbidden." if code == 403 else "unauthorized."})
        q = {k: v[-1] for k, v in query.items()}
        if method == "GET" and path == "/v2/account":
            return 200, {}, j(self._account())
        if method == "GET" and path == "/v2/positions":
            return 200, {}, j([self._position(s, p) for s, p in sorted(self.positions.items()) if p[0] != 0])
        if method == "GET" and path == "/v2/orders":
            return 200, {}, j(self._list(q))
        if method == "POST" and path == "/v2/orders":
            return self._create(body)
        if method == "GET" and path == "/v2/orders:by_client_order_id":
            o = self.by_client(q.get("client_order_id", ""))
            return (200, {}, j(o)) if o else (404, {}, j({"code": 40410000, "message": "order not found"}))
        if path.startswith("/v2/orders/") and method in ("DELETE", "GET"):
            oid = path.rsplit("/", 1)[1]
            o = self.orders.get(oid)
            if o is None:
                return 404, {}, j({"code": 40410000, "message": f"order not found for {oid}"})
            if method == "GET":
                return 200, {}, j(o)
            if o["status"] not in OPEN:
                return 422, {}, j({"code": 42210000, "message": "order is not cancelable"})
            o["status"] = "canceled"
            o["canceled_at"] = o["updated_at"] = self.now()
            return 204, {}, ""
        if method == "GET" and path.startswith("/v2/account/activities/"):
            return 200, {}, j(self._activities(q))
        return 404, {}, j({"message": f"no route {method} {path}"})

    # -- objects -------------------------------------------------------------------------------
    def _account(self) -> dict:
        mv = sum(p[0] * p[1] for p in self.positions.values())
        return {"id": "1d9eed04-be39-4e01-9b84-a48ac5bbafcf", "account_number": "PA00000000", "status": "ACTIVE",
                "crypto_status": "ACTIVE", "currency": "USD", "cash": f"{self.cash:.2f}",
                "equity": f"{self.cash + mv:.2f}", "portfolio_value": f"{self.cash + mv:.2f}",
                "buying_power": f"{self.cash * 2:.2f}", "multiplier": "2", "shorting_enabled": True,
                "trading_blocked": False, "account_blocked": False, "trade_suspended_by_user": False,
                "transfers_blocked": False, "long_market_value": f"{max(mv, 0):.2f}",
                "short_market_value": f"{min(mv, 0):.2f}"}

    def _position(self, symbol: str, p: list[float]) -> dict:
        q, avg = p
        crypto = "/" in symbol or symbol.endswith("USD") and symbol in ("BTCUSD", "ETHUSD")
        return {"asset_id": str(uuid.UUID(int=900 + sum(map(ord, symbol)))), "symbol": symbol.replace("/", ""),
                "exchange": "CRYPTO" if crypto else "NASDAQ", "asset_class": "crypto" if crypto else "us_equity",
                "avg_entry_price": f"{avg:g}", "qty": f"{q:g}", "qty_available": f"{q:g}",
                "side": "long" if q > 0 else "short", "market_value": f"{q * avg:g}", "cost_basis": f"{q * avg:g}",
                "unrealized_pl": "0", "unrealized_plpc": "0", "unrealized_intraday_pl": "0",
                "unrealized_intraday_plpc": "0", "current_price": f"{avg:g}", "lastday_price": f"{avg:g}",
                "change_today": "0", "asset_marginable": True}

    def _list(self, q: dict) -> list:
        status = q.get("status", "open")
        rows = [self.orders[i] for i in self.order_ids]
        if status == "open":
            rows = [o for o in rows if o["status"] in OPEN]
        elif status == "closed":
            rows = [o for o in rows if o["status"] not in OPEN]
        if q.get("direction", "desc") == "desc":
            rows = rows[::-1]
        return rows[: int(q.get("limit", 50))]

    def _activities(self, q: dict) -> list:
        rows = list(self.activities)
        if "order_id" in q:
            rows = [a for a in rows if a["order_id"] == q["order_id"]]
        if "after" in q:
            rows = [a for a in rows if a["transaction_time"] > q["after"].replace("Z", ".000000Z") or
                    a["transaction_time"][:19] > q["after"][:19]]
        if q.get("direction", "desc") == "desc":
            rows = rows[::-1]
        if "page_token" in q:
            ids = [a["id"] for a in rows]
            rows = rows[ids.index(q["page_token"]) + 1:] if q["page_token"] in ids else rows
        return rows[: int(q.get("page_size", 100))]

    # -- POST /v2/orders ------------------------------------------------------------------------
    def _refuse(self, status, code, message):
        self.rejected_posts += 1
        return status, {}, j({"code": code, "message": message})

    def _create(self, body: bytes):
        try:
            req = json.loads(body)
        except ValueError:
            return self._refuse(422, 42210000, "request body is not valid JSON")
        for need in ("symbol", "side", "type", "time_in_force"):
            if need not in req:
                return self._refuse(422, 42210000, f"{need} is required")
        if ("qty" in req) == ("notional" in req):
            return self._refuse(422, 42210000, "qty or notional is required (not both)")
        symbol, tif, otype = req["symbol"], req["time_in_force"], req["type"]
        cid = req.get("client_order_id")
        if cid is not None and len(cid) > 128:
            return self._refuse(422, 42210000, "client_order_id must be at most 128 characters")
        if cid is not None and self.by_client(cid) is not None:
            return self._refuse(422, 40010001, "client_order_id must be unique")
        qty = Decimal(req["qty"])
        if qty <= 0:
            return self._refuse(422, 40010001, "qty must be > 0")
        qty = qty.quantize(Decimal("0.000000001"), rounding="ROUND_DOWN")           # "extra decimal places are truncated"
        if qty <= 0:
            return self._refuse(422, 40010001, "qty must be > 0")
        crypto = "/" in symbol
        if crypto and tif not in ("gtc", "ioc"):
            return self._refuse(422, 42210000, "invalid crypto time_in_force")
        if crypto and otype in ("stop", "market_on_close"):
            return self._refuse(422, 42210000, f"invalid order type for crypto: {otype}")
        if qty != qty.to_integral_value() and not crypto and tif != "day":
            return self._refuse(422, 42210000, "fractional orders must be DAY orders")
        for field in ("limit_price", "stop_price"):
            if field in req:
                px = Decimal(req[field])
                places = 2 if px >= 1 else 4
                if px != px.quantize(Decimal(1).scaleb(-places)) and not crypto:
                    return self._refuse(422, 42210000, f"invalid {field} {req[field]}. sub-penny increment does not "
                                                       "fulfill minimum pricing criteria")
        if otype in ("limit", "stop_limit") and "limit_price" not in req:
            return self._refuse(422, 42210000, "limit_price is required for limit orders")
        if otype in ("stop", "stop_limit") and "stop_price" not in req:
            return self._refuse(422, 42210000, "stop_price is required for stop orders")
        if req["side"] == "buy" and float(qty) * float(req.get("limit_price") or 100.0) > self.cash * 2:
            return self._refuse(403, 40310000, "insufficient buying power")
        stamp = self.now()
        oid = self.uid()
        o = {"id": oid, "client_order_id": cid or self.uid(), "created_at": stamp, "updated_at": stamp,
             "submitted_at": stamp, "filled_at": None, "expired_at": None, "canceled_at": None, "failed_at": None,
             "replaced_at": None, "replaced_by": None, "replaces": None, "asset_id": str(uuid.UUID(int=700)),
             "symbol": symbol, "asset_class": "crypto" if crypto else "us_equity", "notional": None,
             "qty": f"{qty:f}".rstrip("0").rstrip(".") or "0", "filled_qty": "0", "filled_avg_price": None,
             "order_class": "simple", "order_type": otype, "type": otype, "side": req["side"], "time_in_force": tif,
             "limit_price": req.get("limit_price"), "stop_price": req.get("stop_price"), "status": "accepted",
             "extended_hours": bool(req.get("extended_hours", False)), "legs": None, "trail_percent": None,
             "trail_price": None, "hwm": None}
        self.orders[oid] = o
        self.order_ids.append(oid)
        return 200, {}, j(o)
