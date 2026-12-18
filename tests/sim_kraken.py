"""A simulated Kraken spot REST API, written from Kraken's published OpenAPI file
(``docs.kraken.com/openapi/spot-rest.yaml``) and its authentication and rate-limit guides (read 2026-12-18),
for ``test_sim_kraken.py``.

Every request is checked against the specification when the checker is given (the form encoding the adapter
sends is read back as the JSON object it stands for), and so is every answer the sim makes. What the guides
state as rules is enforced: the ``API-Sign`` signature of the worked example's scheme and a strictly increasing
nonce (``EAPI:Invalid key`` / ``Invalid signature`` / ``Invalid nonce`` as an error of a 200 answer), one open
order per ``cl_ord_id``, ``validate=true`` checks and does not trade, the 50-a-page ``TradesHistory`` with its
cursor, ``EAPI:Rate limit exceeded`` and ``EService: Throttled: <timestamp>``. What they leave out is not
invented, and the wording of two refusals is the sim's own (``EOrder:Duplicate cl_ord_id``, ``EGeneral:Invalid
arguments:price``): the adapter must not depend on it.
"""

from __future__ import annotations

import time
import urllib.parse
from decimal import Decimal

from spec_sim import j

from tradewind.live.kraken import sign

PAIRS = {
    "XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD", "aclass_base": "currency", "base": "XXBT",
                 "aclass_quote": "currency", "quote": "ZUSD", "lot": "unit", "cost_decimals": 5, "pair_decimals": 1,
                 "lot_decimals": 8, "lot_multiplier": 1, "leverage_buy": [], "leverage_sell": [], "fees": [[0, 0.4]],
                 "fees_maker": [[0, 0.25]], "fee_volume_currency": "ZUSD", "margin_call": 80, "margin_stop": 40,
                 "ordermin": "0.0001", "costmin": "0.5", "tick_size": "0.1", "status": "online"},
    "XETHZUSD": {"altname": "ETHUSD", "wsname": "ETH/USD", "aclass_base": "currency", "base": "XETH",
                 "aclass_quote": "currency", "quote": "ZUSD", "lot": "unit", "cost_decimals": 5, "pair_decimals": 2,
                 "lot_decimals": 8, "lot_multiplier": 1, "leverage_buy": [], "leverage_sell": [], "fees": [[0, 0.4]],
                 "fees_maker": [[0, 0.25]], "fee_volume_currency": "ZUSD", "margin_call": 80, "margin_stop": 40,
                 "ordermin": "0.002", "costmin": "0.5", "tick_size": "0.01", "status": "online"},
}
FEE = Decimal("0.0040")


class KrakenSim:
    def __init__(self, key: str, secret: str, *, checker=None, usd: float = 100_000.0):
        self.key, self.secret = key, secret
        self.checker = checker
        self.violations: list[str] = []
        self.http_auth = 200                     # 401 or 403: the whole key is refused at the door
        self.error_auth = ""                     # "EAPI:Invalid key", "EGeneral:Permission denied"...
        self.balances = {"ZUSD": Decimal(str(usd))}
        self.prices = {"XXBTZUSD": Decimal("60000.0"), "XETHZUSD": Decimal("3000.00")}
        self.orders: dict[str, dict] = {}
        self.trades: dict[str, dict] = {}
        self.last_nonce = 0
        self.auto_market = True                  # a market order executes when it arrives
        self.throttle: list[str] = []            # errors to answer (200) to the next calls
        self.add_calls = 0
        self.warn = ""                           # a "W..." warning entry to add to the next successful AddOrder
        self._n = 0
        self._t = 1_900_000_000.0 - 3600.0          # an hour before the test clock (``test_sim_kraken.Clock``)

    # -- clock and ids ---------------------------------------------------------------------
    def now(self) -> float:
        self._t += 1.0
        return self._t

    def txid(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n:05d}-AAAAA-BBBBBB"

    def pair(self, name: str):
        for k, p in PAIRS.items():
            if name in (k, p["altname"], p["wsname"]):
                return k, p
        return None, None

    def by_cl(self, cl: str):
        return next(((t, o) for t, o in self.orders.items() if o.get("cl_ord_id") == cl), (None, None))

    # -- the server's own moves ------------------------------------------------------------
    def execute(self, txid: str, volume: float | None = None, price: float | None = None) -> str:
        """Execute ``volume`` (the rest by default) of an open order at ``price`` (the pair's price by default)."""
        o = self.orders[txid]
        k, p = self.pair(o["descr"]["pair"])
        total, done = Decimal(o["vol"]), Decimal(o["vol_exec"])
        vol = min(Decimal(str(volume)) if volume is not None else total - done, total - done)
        px = Decimal(str(price)) if price is not None else self.prices[k]
        side = o["descr"]["type"]
        fee = (vol * px * FEE).quantize(Decimal("0.00001"))
        tid = self.txid("T")
        self.trades[tid] = {"ordertxid": txid, "pair": k, "time": self.now(), "type": side, "ordertype": o["descr"]["ordertype"],
                            "price": f"{px:.5f}", "cost": f"{vol * px:.5f}", "fee": f"{fee:.5f}", "vol": f"{vol:.8f}",
                            "margin": "0.00000", "misc": ""}
        o["trades"].append(tid)
        o["vol_exec"] = f"{done + vol:.8f}"
        sign_ = 1 if side == "buy" else -1
        self.balances[p["base"]] = self.balances.get(p["base"], Decimal(0)) + sign_ * vol
        self.balances[p["quote"]] -= sign_ * vol * px + fee
        o["cost"] = f"{sum(Decimal(self.trades[t]['cost']) for t in o['trades']):.5f}"
        o["fee"] = f"{sum(Decimal(self.trades[t]['fee']) for t in o['trades']):.5f}"
        o["price"] = f"{Decimal(o['cost']) / Decimal(o['vol_exec']):.5f}"
        if done + vol >= total:
            o["status"], o["closetm"] = "closed", self.now()
        return tid

    def cancel(self, txid: str, reason: str = "User requested") -> None:
        o = self.orders[txid]
        o.update(status="canceled", reason=reason, closetm=self.now())

    def expire(self, txid: str) -> None:
        self.orders[txid].update(status="expired", reason="Order expired", closetm=self.now())

    # -- the wire --------------------------------------------------------------------------
    def handle(self, method, path, query, headers, body):
        status, rh, text = self._route(method, path, query, headers, body)
        if self.checker is not None:
            url = f"https://api.kraken.com{path}"
            if query:
                url += "?" + urllib.parse.urlencode([(k, v) for k, vs in query.items() for v in vs])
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

    @staticmethod
    def ok(result):
        return 200, {}, j({"error": [], "result": result})

    @staticmethod
    def err(*errors):
        return 200, {}, j({"error": list(errors)})

    def _route(self, method, path, query, headers, body):
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/0/public/"):
            if self.http_auth == 0:
                return 503, {}, "<html>maintenance</html>"
            return getattr(self, "do_" + name)({k: v[-1] for k, v in query.items()})
        h = {k.lower(): v for k, v in headers.items()}
        if self.http_auth != 200:
            return self.http_auth, {}, j({"error": ["EGeneral:Permission denied"]}) if self.http_auth == 403 else "Unauthorized"
        if self.throttle:
            return self.err(self.throttle.pop(0))
        if h.get("api-key") != self.key:
            return self.err("EAPI:Invalid key")
        data = dict(urllib.parse.parse_qsl(body.decode(), keep_blank_values=True))
        if h.get("api-sign") != sign(path, body.decode(), data.get("nonce", ""), self.secret):
            return self.err("EAPI:Invalid signature")
        if self.error_auth:
            return self.err(self.error_auth)
        nonce = int(data.get("nonce", 0))
        if nonce <= self.last_nonce:
            return self.err("EAPI:Invalid nonce")
        self.last_nonce = nonce
        return getattr(self, "do_" + name)(data)

    # -- public ----------------------------------------------------------------------------
    def do_AssetPairs(self, d):
        return self.ok(PAIRS)

    def do_Ticker(self, d):
        out = {}
        for n in d["pair"].split(","):
            k, _p = self.pair(n)
            if k is None:
                return self.err("EQuery:Unknown asset pair")
            px = f"{self.prices[k]:.5f}"
            out[k] = {"a": [px, "1", "1.000"], "b": [px, "1", "1.000"], "c": [px, "0.1"], "v": ["1", "1"], "p": [px, px],
                      "t": [1, 1], "l": [px, px], "h": [px, px], "o": px}
        return self.ok(out)

    def do_OHLC(self, d):
        k, _p = self.pair(d["pair"])
        if k is None:
            return self.err("EQuery:Unknown asset pair")
        day = 86_400
        end = int(self._t) // day * day
        rows = [[end - day * i, "1", "2", "0.5", "1.5", "1.2", "10", 5] for i in range(5, -1, -1)]
        return self.ok({k: rows, "last": rows[-1][0]})

    # -- private ---------------------------------------------------------------------------
    def do_BalanceEx(self, d):
        return self.ok({a: {"balance": f"{b:.10f}", "hold_trade": "0.0000"} for a, b in self.balances.items() if b})

    def do_AddOrder(self, d):
        self.add_calls += 1
        k, p = self.pair(d.get("pair", ""))
        if k is None:
            return self.err("EQuery:Unknown asset pair")
        if d.get("type") not in ("buy", "sell") or d.get("ordertype") not in ("market", "limit", "stop-loss", "stop-loss-limit"):
            return self.err("EGeneral:Invalid arguments:ordertype")
        vol = Decimal(d["volume"])
        if vol != vol.quantize(Decimal(1).scaleb(-p["lot_decimals"])):
            return self.err("EGeneral:Invalid arguments:volume")
        if vol < Decimal(p["ordermin"]):
            return self.err("EOrder:Order minimum not met")
        for f in ("price", "price2"):
            if f in d:
                px = Decimal(d[f])
                if px != px.quantize(Decimal(p["tick_size"])):
                    return self.err("EGeneral:Invalid arguments:price")
        cl = d.get("cl_ord_id")
        if cl and self.by_cl(cl)[0] is not None and self.orders[self.by_cl(cl)[0]]["status"] in ("open", "pending"):
            return self.err("EOrder:Duplicate cl_ord_id")
        ref = Decimal(d.get("price", self.prices[k])) if d["ordertype"] != "market" else self.prices[k]
        if d["type"] == "buy" and vol * ref * (1 + FEE) > self.balances["ZUSD"]:
            return self.err("EOrder:Insufficient funds")
        if d["type"] == "sell" and vol > self.balances.get(p["base"], Decimal(0)):
            return self.err("EOrder:Insufficient funds")
        descr = {"order": f"{d['type']} {d['volume']} {p['altname']} @ {d['ordertype']}"}
        if d.get("validate") == "true":
            return self.ok({"descr": descr})
        txid = self.txid("O")
        self.orders[txid] = {"status": "open", "opentm": self.now(), "starttm": 0, "expiretm": int(d.get("expiretm", 0)),
                             "vol": f"{vol:.8f}", "vol_exec": "0.00000000", "cost": "0.00000", "fee": "0.00000",
                             "price": "0.00000", "misc": "", "oflags": d.get("oflags", ""), "cl_ord_id": cl,
                             "descr": {"pair": p["altname"], "type": d["type"], "ordertype": d["ordertype"],
                                       "price": d.get("price", "0"), "price2": d.get("price2", "0"), "leverage": "none",
                                       "order": descr["order"], "close": ""},
                             "trades": [], "time_in_force": d.get("timeinforce", "GTC").lower()}
        if d["ordertype"] == "market" and self.auto_market:
            self.execute(txid)
        if self.warn:
            warn, self.warn = self.warn, ""
            return 200, {}, j({"error": [warn], "result": {"descr": descr, "txid": [txid]}})
        return self.ok({"descr": descr, "txid": [txid]})

    def _present(self, txid, o, d):
        out = {k: v for k, v in o.items() if k != "trades" and not (k == "cl_ord_id" and v is None)}
        if d.get("trades") == "true":
            out["trades"] = list(o["trades"])
        return out

    def do_OpenOrders(self, d):
        rows = {t: self._present(t, o, d) for t, o in self.orders.items() if o["status"] in ("open", "pending")
                and (not d.get("cl_ord_id") or o.get("cl_ord_id") == d["cl_ord_id"])}
        return self.ok({"open": rows})

    def do_ClosedOrders(self, d):
        rows = {t: self._present(t, o, d) for t, o in self.orders.items() if o["status"] not in ("open", "pending")
                and (not d.get("cl_ord_id") or o.get("cl_ord_id") == d["cl_ord_id"])}
        return self.ok({"closed": rows, "count": len(rows)})

    def do_QueryOrders(self, d):
        ids = d["txid"].split(",")
        if len(ids) > 50:
            return self.err("EGeneral:Invalid arguments:txid")
        rows = {t: self._present(t, self.orders[t], d) for t in ids if t in self.orders}
        if not rows:
            return self.err("EOrder:Unknown order")
        return self.ok(rows)

    def do_QueryTrades(self, d):
        ids = d["txid"].split(",")
        if len(ids) > 20:
            return self.err("EGeneral:Invalid arguments:txid")
        rows = {t: self.trades[t] for t in ids if t in self.trades}
        return self.ok(rows) if rows else self.err("EQuery:Unknown trade")

    def do_TradesHistory(self, d):
        start = float(d.get("start", 0))
        rows = sorted(((t, v) for t, v in self.trades.items() if v["time"] > start), key=lambda kv: -kv[1]["time"])
        page = 50
        if d.get("with_cursor") == "true":
            at = int(d["cursor"]) if d.get("cursor") else 0
            chunk = rows[at: at + page]
            res = {"trades": dict(chunk), "count": 0}
            if at + page < len(rows):
                res["cursor"] = {"next": str(at + page)}
            return self.ok(res)
        return self.ok({"trades": dict(rows[:page]), "count": len(rows)})            # the first page only

    def do_CancelOrder(self, d):
        txid = d.get("txid")
        if not txid and d.get("cl_ord_id"):
            txid = self.by_cl(d["cl_ord_id"])[0]
        o = self.orders.get(txid or "")
        if o is None or o["status"] not in ("open", "pending"):
            return self.err("EOrder:Unknown order")
        self.cancel(txid)
        return self.ok({"count": 1})

    def now_wall(self) -> float:
        return time.time()
