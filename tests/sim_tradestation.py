"""A simulated TradeStation v3 API (SIM), written from the OpenAPI file the documentation site
publishes, for ``test_sim_tradestation.py``: OAuth2 refresh (``signin`` host, told apart by the
``X-Original-Host`` header the test transport adds), accounts, balances, positions, orders
(today, by id, history), place, cancel.

Not in the specification, so assumed and flagged in the report: what a repeated
``OrderConfirmID`` answers (modelled as an ``Errors`` entry and no second order: the field
"prevents duplicates"), the delay of a cancel (immediate here), the status of a rejected
order. The access token lives 20 minutes in the real API; here ``expire_tokens`` ends it on cue.
"""

from __future__ import annotations

import datetime as _dt
import json
from urllib.parse import parse_qsl, urlencode

from spec_sim import j

ACCOUNT = "123456782"
OPEN = ("ACK", "OPN", "FPR", "DON", "SUS")


def stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TradeStationSim:
    def __init__(self, client_id, client_secret, refresh_token, *, checker=None):
        self.creds = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token}
        self.checker = checker
        self.violations: list[str] = []
        self.token = None
        self.n_tokens = 0
        self.token_refused = False
        self.orders: dict[str, dict] = {}
        self.confirm: dict[str, str] = {}
        self.positions: list[dict] = []
        self.cash = 100_000.0
        self._n = 286180000
        self.token_requests: list[dict] = []

    # -- moves of the server's own ---------------------------------------------------------------
    def expire_tokens(self) -> None:
        self.token = None

    def fill(self, order_id: str, qty: float, price: float) -> None:
        o = self.orders[order_id]
        leg = o["Legs"][0]
        total, done = float(leg["QuantityOrdered"]), float(leg["ExecQuantity"])
        qty = min(qty, total - done)
        cum = done + qty
        avg = (float(o.get("FilledPrice") or 0) * done + price * qty) / cum
        leg.update(ExecQuantity=f"{cum:g}", QuantityRemaining=f"{total - cum:g}")
        o.update(FilledPrice=f"{avg:.10g}", Status="FLL" if cum >= total else "FPR",
                 StatusDescription="Filled" if cum >= total else "Partial Fill (Alive)")
        if cum >= total:
            o["ClosedDateTime"] = stamp()
        sign = 1 if leg["BuyOrSell"].startswith("Buy") else -1
        sym = leg["Symbol"]
        pos = next((p for p in self.positions if p["Symbol"] == sym), None)
        if pos is None:
            pos = {"AccountID": ACCOUNT, "AssetType": "STOCK", "Symbol": sym, "Quantity": "0", "AveragePrice": "0",
                   "Last": f"{price:g}", "Bid": f"{price:g}", "Ask": f"{price:g}", "ConversionRate": "1",
                   "DayTradeRequirement": "0", "InitialRequirement": "0", "PositionID": f"{len(self.positions) + 1}",
                   "LongShort": "Long", "MarketValue": "0", "TodaysProfitLoss": "0", "TotalCost": "0",
                   "UnrealizedProfitLoss": "0", "UnrealizedProfitLossPercent": "0", "UnrealizedProfitLossQty": "0",
                   "Timestamp": stamp()}
            self.positions.append(pos)
        pos["Quantity"] = f"{float(pos['Quantity']) + sign * qty:g}"
        pos["AveragePrice"] = f"{price:g}"
        pos["LongShort"] = "Long" if float(pos["Quantity"]) >= 0 else "Short"
        self.cash -= sign * qty * price

    def by_confirm(self, confirm_id: str):
        oid = self.confirm.get(confirm_id)
        return self.orders.get(oid) if oid else None

    # -- the wire --------------------------------------------------------------------------------
    def handle(self, method, path, query, headers, body):
        h = {k.lower(): v for k, v in headers.items()}
        orig = h.get("x-original-host", "")
        if orig.startswith("signin."):
            return self._token(body)
        status, rh, text = self._route(method, path, query, h, body)
        if self.checker is not None:
            url = f"https://sim-api.tradestation.com{path}"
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

    def _token(self, body):
        form = dict(parse_qsl(body.decode()))
        self.token_requests.append(form)
        if self.token_refused or any(form.get(k) != v for k, v in self.creds.items()) or form.get("grant_type") != "refresh_token":
            return 403, {}, j({"error": "invalid_grant", "error_description": "Unauthorized"})
        self.n_tokens += 1
        self.token = f"invented-access-token-{self.n_tokens:04d}"
        return 200, {}, j({"access_token": self.token, "scope": "openid offline_access ReadAccount Trade",
                           "expires_in": 1200, "token_type": "Bearer"})

    def _route(self, method, path, query, h, body):
        if self.token is None or h.get("authorization") != f"Bearer {self.token}":
            return 401, {}, j({"Error": "Unauthorized", "Message": "The access token is missing or invalid"})
        base = f"/v3/brokerage/accounts/{ACCOUNT}"
        if method == "GET" and path == "/v3/brokerage/accounts":
            return 200, {}, j({"Accounts": [{"AccountID": ACCOUNT, "Currency": "USD", "Status": "Active",
                                             "AccountType": "Margin", "AccountDetail": {
                                                 "IsStockLocateEligible": False, "EnrolledInRegTProgram": False,
                                                 "RequiresBuyingPowerWarning": False, "DayTradingQualified": True,
                                                 "OptionApprovalLevel": 0, "PatternDayTrader": False}}]})
        if method == "GET" and path == base + "/balances":
            return 200, {}, j({"Balances": [{"AccountID": ACCOUNT, "AccountType": "Margin",
                                             "CashBalance": f"{self.cash:.2f}", "BuyingPower": f"{self.cash:.2f}",
                                             "Equity": f"{self.cash:.2f}", "MarketValue": "0", "TodaysProfitLoss": "0",
                                             "UnclearedDeposit": "0", "BalanceDetail": {}}], "Errors": []})
        if method == "GET" and path == base + "/positions":
            return 200, {}, j({"Positions": [p for p in self.positions if float(p["Quantity"]) != 0], "Errors": []})
        if method == "GET" and path in (base + "/orders", base + "/historicalorders"):
            return 200, {}, j({"Orders": list(self.orders.values())})
        if method == "GET" and path.startswith(base + "/orders/"):
            ids = path.rsplit("/", 1)[1].split(",")
            return 200, {}, j({"Orders": [self.orders[i] for i in ids if i in self.orders],
                               "Errors": [{"AccountID": ACCOUNT, "OrderID": i, "Error": "NotFound", "Message": "no such order"}
                                          for i in ids if i not in self.orders]})
        if method == "POST" and path == "/v3/orderexecution/orders":
            return self._place(json.loads(body))
        if method == "DELETE" and path.startswith("/v3/orderexecution/orders/"):
            oid = path.rsplit("/", 1)[1]
            o = self.orders.get(oid)
            if o is None:
                return 404, {}, j({"Error": "NotFound", "Message": f"order {oid} not found"})
            if o["Status"] in OPEN:
                o.update(Status="CAN", StatusDescription="Canceled", ClosedDateTime=stamp())
            return 200, {}, j({"Message": "Cancel request sent", "OrderID": oid})
        return 404, {}, j({"Error": "NotFound", "Message": f"no route {method} {path}"})

    def _place(self, req):
        confirm = req.get("OrderConfirmID")
        if confirm and confirm in self.confirm:
            return 200, {}, j({"Errors": [{"Error": "FAILED", "Message": "Order failed. Reason: duplicate OrderConfirmID",
                                           "OrderID": self.confirm[confirm]}]})
        qty = req["Quantity"]
        if not qty.isdigit() or int(qty) <= 0:
            return 400, {}, j({"Error": "BadRequest", "Message": "Quantity must be a positive integer"})
        self._n += 1
        oid = str(self._n)
        action = req["TradeAction"]
        row = {"AccountID": ACCOUNT, "CommissionFee": "0", "Currency": "USD", "Duration": req["TimeInForce"]["Duration"],
               "Legs": [{"OpenOrClose": "Open", "QuantityOrdered": qty, "ExecQuantity": "0", "QuantityRemaining": qty,
                         "BuyOrSell": {"BUY": "Buy", "SELL": "Sell", "SELLSHORT": "SellShort",
                                       "BUYTOCOVER": "BuyToCover"}[action], "Symbol": req["Symbol"], "AssetType": "STOCK"}],
               "OrderID": oid, "OpenedDateTime": stamp(), "OrderType": req["OrderType"], "Routing": "Intelligent",
               "Status": "OPN", "StatusDescription": "Sent", "UnbundledRouteFee": "0"}
        for k in ("LimitPrice", "StopPrice"):
            if k in req:
                row[k] = req[k]
        self.orders[oid] = row
        if confirm:
            self.confirm[confirm] = oid
        return 200, {}, j({"Orders": [{"Message": f"Sent order: {action} {qty} {req['Symbol']}", "OrderID": oid}]})
