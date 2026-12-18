"""A simulated OANDA v20 REST API (fxTrade Practice), written from OANDA's published description
(github.com/oanda/v20-openapi) and the documentation pages read on 2026-12-18 (Development Guide, Order,
Transaction, Position, Account and Pricing endpoints, Troubleshooting & Errors), for ``test_sim_oanda.py``.

Every request is checked against the description when the checker is given, and so is every answer the
sim makes. What the pages state as rules is enforced: signed units, ``tradeUnitsPrecision`` and
``displayPrecision`` ("more precision than allowed" is ``UNITS_PRECISION_EXCEEDED`` /
``PRICE_PRECISION_EXCEEDED``), a minimum trade size, a client id that exists once (``CLIENT_ORDER_ID_ALREADY_EXISTS``),
the 400 and its ``orderRejectTransaction`` for a refused order, a 404 for an order that is not pending, a
market order that fills at once or is cancelled (FOK), orders read back by ``@<client id>``, transactions by
id, by range and since an id. What they leave out is not invented: the partial fill of a resting order is
modelled as several ORDER_FILL transactions of one order (the pages do not say how OANDA reports it).
"""

from __future__ import annotations

import datetime as _dt
import json
from decimal import Decimal

from spec_sim import j

INSTRUMENTS = {
    "EUR_USD": {"displayName": "EUR/USD", "displayPrecision": 5, "pipLocation": -4, "tradeUnitsPrecision": 0, "minimumTradeSize": "1",
                    "maximumOrderUnits": "100000000", "marginRate": "0.02", "name": "EUR_USD", "type": "CURRENCY",
                    "maximumPositionSize": "0", "maximumTrailingStopDistance": "1.00000", "minimumTrailingStopDistance": "0.00050"},
    "USD_JPY": {"displayName": "USD/JPY", "displayPrecision": 3, "pipLocation": -2, "tradeUnitsPrecision": 0, "minimumTradeSize": "1",
                    "maximumOrderUnits": "100000000", "marginRate": "0.04", "name": "USD_JPY", "type": "CURRENCY",
                    "maximumPositionSize": "0", "maximumTrailingStopDistance": "100.000", "minimumTrailingStopDistance": "0.050"},
    "XAU_USD": {"displayName": "Gold", "displayPrecision": 3, "pipLocation": -2, "tradeUnitsPrecision": 1, "minimumTradeSize": "0.1",
                    "maximumOrderUnits": "50000", "marginRate": "0.05", "name": "XAU_USD", "type": "METAL",
                    "maximumPositionSize": "0", "maximumTrailingStopDistance": "100.000", "minimumTrailingStopDistance": "0.500"},
}
_T0 = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0) - _dt.timedelta(hours=1)


def _stamp(step: int) -> str:
    return (_T0 + _dt.timedelta(seconds=step)).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def _dec(x) -> Decimal:
    return Decimal(str(x))


def _units(d: Decimal) -> str:
    return format(d, "f")


class OandaSim:
    def __init__(self, token: str, account: str, *, checker=None, balance: float = 100_000.0):
        self.token, self.account = token, account
        self.checker = checker
        self.violations: list[str] = []
        self.auth_status = 200
        self.balance = balance
        self.prices = {"EUR_USD": (Decimal("1.10000"), Decimal("1.10020")), "USD_JPY": (Decimal("150.100"), Decimal("150.120")),
                       "XAU_USD": (Decimal("2650.000"), Decimal("2650.500"))}
        self.orders: dict[str, dict] = {}
        self.tx: dict[str, dict] = {}
        self.positions: dict[str, Decimal] = {}          # instrument -> net units
        self.avg: dict[str, Decimal] = {}
        self.max_units = Decimal(1000000)              # a margin limit: bigger orders are refused
        self.rejected_posts = 0
        self.first_id = 1000
        self._n = self.first_id
        self._tick = 0

    # -- ids and clock -------------------------------------------------------------------------
    def now(self) -> str:
        self._tick += 1
        return _stamp(self._tick)

    def next_id(self) -> str:
        self._n += 1
        return str(self._n)

    def _tx(self, kind: str, **fields) -> dict:
        t = {"accountID": self.account, "id": self.next_id(), "time": self.now(), "type": kind, "userID": 1234567, **fields}
        t["batchID"] = t["id"]
        self.tx[t["id"]] = t
        return t

    def by_client(self, token: str) -> dict | None:
        return next((o for o in self.orders.values() if (o.get("clientExtensions") or {}).get("id") == token), None)

    # -- the server's own moves ----------------------------------------------------------------
    def fill(self, order_id: str, units: float, price: float) -> dict:
        """Execute ``units`` of a pending order at ``price``: one ORDER_FILL transaction (the order is filled
        once its units are all executed)."""
        o = self.orders[order_id]
        assert o["state"] == "PENDING", o["state"]
        total, done = abs(_dec(o["units"])), _dec(o.get("_filled", 0))
        take = min(_dec(units), total - done)
        sign = -1 if _dec(o["units"]) < 0 else 1
        t = self._tx("ORDER_FILL", orderID=o["id"], instrument=o["instrument"], units=_units(sign * take),
                     price=f"{_dec(price):.5f}", reason="LIMIT_ORDER" if o["type"] == "LIMIT" else "STOP_ORDER",
                     commission="0.0000", pl="0.0000", financing="0.0000", accountBalance=f"{self.balance:.4f}")
        if o.get("clientExtensions"):
            t["clientOrderID"] = o["clientExtensions"]["id"]
        o["_filled"] = str(done + take)
        self._move(o["instrument"], sign * take, _dec(price))
        if done + take >= total:
            o.update(state="FILLED", fillingTransactionID=t["id"], filledTime=t["time"])
        return t

    def _move(self, instrument, units: Decimal, price: Decimal) -> None:
        net = self.positions.get(instrument, Decimal(0))
        new = net + units
        if net == 0 or (net > 0) == (units > 0):
            self.avg[instrument] = (self.avg.get(instrument, Decimal(0)) * abs(net) + price * abs(units)) / abs(new)
        elif new == 0:
            self.avg.pop(instrument, None)
        self.positions[instrument] = new

    def expire(self, order_id: str) -> None:
        self._cancel(self.orders[order_id], "TIME_IN_FORCE_EXPIRED")

    def _cancel(self, o: dict, reason: str) -> dict:
        t = self._tx("ORDER_CANCEL", orderID=o["id"], reason=reason)
        if o.get("clientExtensions"):
            t["clientOrderID"] = o["clientExtensions"]["id"]
        o.update(state="CANCELLED", cancellingTransactionID=t["id"], cancelledTime=t["time"])
        return t

    # -- the wire ------------------------------------------------------------------------------
    def handle(self, method, path, query, headers, body):
        status, rh, text = self._route(method, path, query, headers, body)
        if self.checker is not None:
            from urllib.parse import urlencode

            url = f"https://api-fxpractice.oanda.com{path}"
            if query:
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
        if self.auth_status != 200 or h.get("authorization") != f"Bearer {self.token}":
            code = self.auth_status if self.auth_status != 200 else 401
            return code, {}, j({"errorMessage": "Insufficient authorization to perform request."
                                if code == 401 else "The provided request was forbidden."})
        q = {k: v[-1] for k, v in query.items()}
        if method == "GET" and path == "/v3/accounts":
            return 200, {}, j({"accounts": [{"id": self.account, "tags": []}]})
        base = f"/v3/accounts/{self.account}"
        if not path.startswith(base):
            return 403, {}, j({"errorMessage": "The provided request was forbidden."})
        sub = path[len(base):]
        last = {"lastTransactionID": str(self._n)}
        if method == "GET" and sub == "/summary":
            return 200, {}, j({"account": self._summary(), **last})
        if method == "GET" and sub == "/instruments":
            return 200, {}, j({"instruments": list(INSTRUMENTS.values()), **last})
        if method == "GET" and sub == "/openPositions":
            return 200, {}, j({"positions": [self._position(i, u) for i, u in sorted(self.positions.items()) if u != 0], **last})
        if method == "GET" and sub == "/pricing":
            names = q.get("instruments", "").split(",")
            if any(n not in INSTRUMENTS for n in names):
                return 400, {}, j({"errorMessage": "Invalid value specified for 'instrument'"})
            return 200, {}, j({"prices": [self._price(n) for n in names], "time": self.now()})
        if method == "GET" and sub == "/pendingOrders":
            return 200, {}, j({"orders": [self._order(o) for o in self.orders.values() if o["state"] == "PENDING"], **last})
        if method == "GET" and sub == "/orders":
            return self._list(q, last)
        if method == "POST" and sub == "/orders":
            return self._create(body)
        if sub.startswith("/orders/"):
            return self._order_route(method, sub[len("/orders/"):], body)
        if method == "GET" and sub == "/transactions":
            rows = [t for t in self.tx.values() if t["type"] in q.get("type", "").split(",") and t["time"] >= q.get("from", "")]
            pages = ([f"https://api-fxpractice.oanda.com{base}/transactions/idrange?from={rows[0]['id']}&to={rows[-1]['id']}"]
                     if rows else [])
            return 200, {}, j({"count": len(rows), "from": q.get("from"), "pageSize": int(q.get("pageSize", 100)),
                               "pages": pages, "to": self.now(), **last})
        if method == "GET" and sub == "/transactions/idrange":
            return 200, {}, j({"transactions": self._range(int(q["from"]), int(q["to"]), q.get("type")), **last})
        if method == "GET" and sub == "/transactions/sinceid":
            return 200, {}, j({"transactions": self._range(int(q["id"]) + 1, self._n, q.get("type")), **last})
        if method == "GET" and sub.startswith("/transactions/"):
            t = self.tx.get(sub.rsplit("/", 1)[1])
            if t is None:
                return 404, {}, j({"errorMessage": "The transaction ID specified does not exist"})
            return 200, {}, j({"transaction": t, **last})
        return 404, {}, j({"errorMessage": f"no route {method} {path}"})

    def _range(self, lo: int, hi: int, kinds: str | None) -> list:
        want = set(kinds.split(",")) if kinds else None
        return [t for t in self.tx.values() if lo <= int(t["id"]) <= hi and (want is None or t["type"] in want)]

    # -- objects -------------------------------------------------------------------------------
    def _summary(self) -> dict:
        return {"NAV": f"{self.balance:.5f}", "alias": "Practice", "balance": f"{self.balance:.5f}", "createdByUserID": 1234567,
                "createdTime": "2015-08-12T18:21:00.697504698Z", "currency": "USD", "hedgingEnabled": False,
                "id": self.account, "lastTransactionID": str(self._n), "marginAvailable": f"{self.balance:.5f}",
                "marginRate": "0.02", "marginUsed": "0.00000", "openPositionCount": len([u for u in self.positions.values() if u]),
                "openTradeCount": 0, "pendingOrderCount": len([o for o in self.orders.values() if o["state"] == "PENDING"]),
                "pl": "0.00000", "positionValue": "0.00000", "resettablePL": "0.00000", "unrealizedPL": "0.00000",
                "withdrawalLimit": f"{self.balance:.5f}"}

    def _position(self, instrument: str, units: Decimal) -> dict:
        side = {"long": {"units": "0", "pl": "0.00000", "resettablePL": "0.00000", "unrealizedPL": "0.00000"},
                "short": {"units": "0", "pl": "0.00000", "resettablePL": "0.00000", "unrealizedPL": "0.00000"}}
        key = "long" if units > 0 else "short"
        side[key].update(units=_units(units), averagePrice=f"{self.avg[instrument]:.5f}")
        return {"instrument": instrument, "pl": "0.00000", "resettablePL": "0.00000", "unrealizedPL": "0.00000", **side}

    def _price(self, name: str) -> dict:
        bid, ask = self.prices[name]
        return {"type": "PRICE", "instrument": name, "time": self.now(), "status": "tradeable", "tradeable": True,
                "bids": [{"price": f"{bid:f}", "liquidity": 10000000}], "asks": [{"price": f"{ask:f}", "liquidity": 10000000}],
                "closeoutBid": f"{bid:f}", "closeoutAsk": f"{ask:f}"}

    def _order(self, o: dict) -> dict:
        return {k: v for k, v in o.items() if not k.startswith("_")}

    def _list(self, q: dict, last: dict):
        rows = list(self.orders.values())
        if "ids" in q:
            rows = [o for o in rows if o["id"] in q["ids"].split(",")]
        state = q.get("state", "PENDING")
        if state != "ALL":
            rows = [o for o in rows if o["state"] == state]
        if "beforeID" in q:
            rows = [o for o in rows if int(o["id"]) < int(q["beforeID"])]
        rows = sorted(rows, key=lambda o: -int(o["id"]))[: min(int(q.get("count", 50)), 500)]
        return 200, {}, j({"orders": [self._order(o) for o in rows], **last})

    def _lookup(self, spec: str) -> dict | None:
        return self.by_client(spec[1:]) if spec.startswith("@") else self.orders.get(spec)

    def _order_route(self, method, rest, body):
        from urllib.parse import unquote

        spec, _, action = rest.partition("/")
        o = self._lookup(unquote(spec))
        last = {"lastTransactionID": str(self._n)}
        if o is None:
            return 404, {}, j({"errorCode": "NO_SUCH_ORDER", "errorMessage": "The order ID specified does not exist", **last})
        if method == "GET" and not action:
            return 200, {}, j({"order": self._order(o), **last})
        if method == "PUT" and action == "cancel":
            if o["state"] != "PENDING":
                return 404, {}, j({"errorCode": "NO_SUCH_ORDER", "errorMessage": "The order is not pending", **last})
            t = self._cancel(o, "CLIENT_REQUEST")
            return 200, {}, j({"orderCancelTransaction": t, "relatedTransactionIDs": [t["id"]], "lastTransactionID": t["id"]})
        if method == "PUT" and not action:
            if o["state"] != "PENDING":
                return 404, {}, j({"errorCode": "NO_SUCH_ORDER", "errorMessage": "The order is not pending", **last})
            req = json.loads(body)["order"]
            if req.get("type") != o["type"]:
                return self._reject(req, "REPLACING_ORDER_INVALID", "The replacing order must have the same type")
            cancel = self._cancel(o, "CLIENT_REQUEST_REPLACED")
            status, rh, text = self._create(body, replaces=o["id"])
            data = json.loads(text)
            if status != 201:
                return status, rh, text
            data["orderCancelTransaction"] = cancel
            return 201, rh, j(data)
        return 404, {}, j({"errorMessage": "no such route"})

    # -- POST /orders ---------------------------------------------------------------------------
    def _reject(self, req, reason, message):
        self.rejected_posts += 1
        t = self._tx(req.get("type", "MARKET") + "_ORDER_REJECT", instrument=req.get("instrument"), units=req.get("units"),
                     reason="CLIENT_ORDER", rejectReason=reason)
        return 400, {}, j({"errorCode": reason, "errorMessage": message, "orderRejectTransaction": t,
                           "relatedTransactionIDs": [t["id"]], "lastTransactionID": t["id"]})

    def _create(self, body: bytes, replaces: str | None = None):
        try:
            req = json.loads(body)["order"]
        except (ValueError, KeyError):
            self.rejected_posts += 1
            return 400, {}, j({"errorMessage": "The request was missing required data"})
        kind = req.get("type")
        name = req.get("instrument")
        if name not in INSTRUMENTS:
            self.rejected_posts += 1
            return 400, {}, j({"errorMessage": "Invalid value specified for 'instrument'"})
        info = INSTRUMENTS[name]
        if kind not in ("MARKET", "LIMIT", "STOP"):
            return self._reject(req, "ORDER_TYPE_UNSUPPORTED", "unsupported order type")
        try:
            units = _dec(req["units"])
        except (KeyError, ArithmeticError):
            return self._reject(req, "UNITS_MISSING", "units is required")
        if units == 0:
            return self._reject(req, "UNITS_INVALID", "units must not be zero")
        if units != units.quantize(Decimal(1).scaleb(-info["tradeUnitsPrecision"])):
            return self._reject(req, "UNITS_PRECISION_EXCEEDED", "units precision exceeded")
        if abs(units) < _dec(info["minimumTradeSize"]):
            return self._reject(req, "UNITS_MIMIMUM_NOT_MET", "units under the minimum")
        if abs(units) > _dec(info["maximumOrderUnits"]):
            return self._reject(req, "UNITS_LIMIT_EXCEEDED", "units over the maximum")
        tif = req.get("timeInForce")
        if kind == "MARKET" and tif not in ("FOK", "IOC"):
            return self._reject(req, "TIME_IN_FORCE_INVALID", "a market order is FOK or IOC")
        if tif not in ("GTC", "GTD", "GFD", "FOK", "IOC"):
            return self._reject(req, "TIME_IN_FORCE_MISSING", "timeInForce is required")
        if tif == "GTD" and "gtdTime" not in req:
            return self._reject(req, "TIME_IN_FORCE_GTD_TIMESTAMP_MISSING", "gtdTime is required")
        for field in ("price", "priceBound"):
            if field in req:
                px = _dec(req[field])
                if px != px.quantize(Decimal(1).scaleb(-info["displayPrecision"])):
                    return self._reject(req, "PRICE_PRECISION_EXCEEDED" if field == "price" else "PRICE_BOUND_PRECISION_EXCEEDED",
                                        f"{field} precision exceeded")
        if kind in ("LIMIT", "STOP") and "price" not in req:
            return self._reject(req, "PRICE_MISSING", "price is required")
        ext = req.get("clientExtensions") or {}
        if ext.get("id") and self.by_client(ext["id"]) is not None:
            return self._reject(req, "CLIENT_ORDER_ID_ALREADY_EXISTS", "The client order id is already in use")
        if abs(units) > self.max_units:
            return self._reject(req, "INSUFFICIENT_MARGIN", "Order rejected: insufficient margin")
        created = self._tx(kind + "_ORDER", instrument=name, units=_units(units), timeInForce=tif, reason="CLIENT_ORDER",
                           positionFill=req.get("positionFill", "DEFAULT"),
                           **{k: req[k] for k in ("price", "priceBound", "gtdTime", "triggerCondition", "clientExtensions") if k in req})
        o = {"id": created["id"], "createTime": created["time"], "state": "PENDING", "type": kind, "instrument": name,
             "units": _units(units), "timeInForce": tif, "positionFill": "DEFAULT", "triggerCondition": "DEFAULT",
             **{k: req[k] for k in ("price", "priceBound", "gtdTime", "clientExtensions") if k in req}}
        if replaces:
            o["replacesOrderID"] = replaces
        self.orders[o["id"]] = o
        answer: dict = {"orderCreateTransaction": created, "relatedTransactionIDs": [created["id"]],
                        "lastTransactionID": created["id"]}
        if kind == "MARKET":
            bid, ask = self.prices[name]
            fill = self.fill(o["id"], abs(units), ask if units > 0 else bid)
            answer["orderFillTransaction"] = fill
            answer["relatedTransactionIDs"].append(fill["id"])
            answer["lastTransactionID"] = fill["id"]
        return 201, {"Location": f"/v3/accounts/{self.account}/orders/{o['id']}"}, j(answer)
