"""TradeStation (tradewind.live.tradestation), without the network and without a key.

The venue below is a small in-memory TradeStation speaking the shapes of the OpenAPI
specification (``tests/fixtures/tradestation`` are hand-written from its examples, not
recorded). It runs the broker contract (``broker_contract.py``) and the TradeStation specifics:
the OAuth2 refresh, the side chosen from the position, the order with no client id coming back
(recovery by matching, never a resend), the status table, executions priced from the average
price, and the error paths that must end in a typed error or a message, never a silent fallback.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.messages import Ack, Rejected
from tradewind.live.rest import (
    CANCELED,
    FILLED,
    PARTIAL,
    REJECTED,
    WORKING,
    RestError,
    SecretSet,
    client_token,
)
from tradewind.live.tradestation import (
    LIVE_URL,
    PAPER_URL,
    STATUS,
    TOKEN_URL,
    TradeStationAdapter,
    TradeStationFormatError,
    credentials,
    listing,
    make_client,
    parse_order,
)

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "tradestation")
CLIENT_ID = "SENTINEL-ts-client-id-0123456789"
CLIENT_SECRET = "SENTINEL-ts-client-secret-0123456789"
REFRESH = "SENTINEL-ts-refresh-token-never-to-be-seen"
ACCESS = "SENTINEL-ts-access-token-abcdef"
ACCOUNT = "123456782"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Venue(BaseVenue):
    """A TradeStation that answers from memory."""

    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.confirm: dict[str, str] = {}           # OrderConfirmID -> OrderID (not visible to the adapter)
        self.token_calls: list[dict] = []
        self.positions = fixture("positions.json")
        self._n = 286180000

    def by_client(self, client_id):
        return self.orders[self.confirm[client_token(client_id, "tw", 20)]]

    def transport(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url))
        if url.startswith(TOKEN_URL):
            req = dict(urllib.parse.parse_qsl(body.decode()))
            self.token_calls.append(req)
            good = {"grant_type": "refresh_token", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                    "refresh_token": REFRESH}
            if req != good or headers.get("Content-Type") != "application/x-www-form-urlencoded":
                return ok({"error": "invalid_grant"}, 403)
            return ok({**fixture("token.json"), "access_token": ACCESS})
        if headers.get("Authorization") != f"Bearer {ACCESS}":
            return ok(fixture("error_401.json"), 401)
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"Error": "TooManyRequests", "Message": "slow down"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"Error": "Forbidden", "Message": f"no {ACCESS} {REFRESH} {CLIENT_SECRET}"}, 403)
        path = parts.path
        base = f"/v3/brokerage/accounts/{ACCOUNT}"
        if method == "GET" and path == "/v3/brokerage/accounts":
            return ok(fixture("accounts.json"))
        if method == "GET" and path == base + "/balances":
            return ok(fixture("balances.json"))
        if method == "GET" and path == base + "/positions":
            return ok(self.positions)
        if method == "GET" and path in (base + "/orders", base + "/historicalorders"):
            return ok({"Orders": list(self.orders.values())})
        if method == "GET" and path.startswith(base + "/orders/"):
            ids = path.rsplit("/", 1)[1].split(",")
            return ok({"Orders": [self.orders[i] for i in ids if i in self.orders],
                       "Errors": [{"AccountID": ACCOUNT, "OrderID": i, "Error": "NotFound", "Message": "no such order"}
                                  for i in ids if i not in self.orders]})
        if method == "POST" and path == "/v3/orderexecution/orders":
            return self._post(json.loads(body))
        if method == "DELETE" and path.startswith("/v3/orderexecution/orders/"):
            return ok(fixture("cancel_ok.json"))
        return ok({"Error": "NotFound", "Message": f"no route {method} {path}"}, 404)

    def _post(self, req):
        self.posted.append(json.dumps(req))
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(req)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" {ACCESS}"
            return ok({"Errors": [{"Error": "FAILED", "Message": msg, "OrderID": "1234567"}]})
        if self._echo:
            return ok({"Error": "Forbidden", "Message": f"no {ACCESS}"}, 403)
        oid = self._make(req)
        return ok({"Orders": [{"Message": f"Sent order: {req['TradeAction']} {req['Quantity']} {req['Symbol']}",
                               "OrderID": oid}]})

    def _make(self, req):
        self._n += 1
        oid = str(self._n)
        row = copy.deepcopy(fixture("order_row.json")["Order"])
        for k in ("FilledPrice", "ClosedDateTime", "GoodTillDate"):
            row.pop(k, None)
        action = req["TradeAction"]
        row.update(OrderID=oid, OrderType=req["OrderType"], Status="OPN", StatusDescription="Sent",
                   OpenedDateTime=now_iso(), Duration=req["TimeInForce"]["Duration"])
        row["Legs"] = [{"OpenOrClose": "Open", "QuantityOrdered": req["Quantity"], "ExecQuantity": "0",
                        "QuantityRemaining": req["Quantity"], "BuyOrSell": {"BUY": "Buy", "SELL": "Sell",
                                                                             "SELLSHORT": "SellShort",
                                                                             "BUYTOCOVER": "BuyToCover"}[action],
                        "Symbol": req["Symbol"], "AssetType": "STOCK"}]
        for k in ("LimitPrice", "StopPrice"):
            if k in req:
                row[k] = req[k]
        self.orders[oid] = row
        self.confirm[req["OrderConfirmID"]] = oid
        return oid

    def fill(self, client_id, fraction, price):
        o = self.by_client(client_id)
        leg = o["Legs"][0]
        total = float(leg["QuantityOrdered"])
        cum = round(total * fraction, 8)
        done = float(leg["ExecQuantity"])
        if cum <= done:
            return
        avg = (float(o.get("FilledPrice", 0)) * done + price * (cum - done)) / cum
        leg.update(ExecQuantity=f"{cum:g}", QuantityRemaining=f"{total - cum:g}")
        o.update(FilledPrice=f"{avg:.10g}", Status="FLL" if cum >= total else "FPR",
                 StatusDescription="Filled" if cum >= total else "Partial Fill (Alive)")
        if cum >= total:
            o["ClosedDateTime"] = now_iso()


class TradeStationHarness(BaseHarness):
    secrets = (CLIENT_ID, CLIENT_SECRET, REFRESH, ACCESS)
    real_hosts = ("//api.tradestation.com",)           # the simulator is //sim-api.tradestation.com
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "tradestation.com"
    symbol = "MSFT"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, refresh_token=REFRESH),
                           base_url=base_url, transport=self.venue.transport, sleep=self.slept.append)
        return TradeStationAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                                   account_id=ACCOUNT, sleep=self.slept.append, **self.kw)

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        o = self.venue.by_client(client_id)
        o.update(Status="CAN", StatusDescription="Canceled")


class TestTradeStationContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return TradeStationHarness

    def test_client_id_reaches_the_broker(self, h):
        """The id sent is the ``OrderConfirmID``: 22 characters at most, derived from ours."""
        h.adapter.place(h.request("c-1", 10))
        sent = json.loads(h.orders_sent()[0])
        assert sent["OrderConfirmID"] == client_token("c-1", "tw", 20) and len(sent["OrderConfirmID"]) <= 22


# --------------------------------------------------------------------------------------------- #
# Specifics                                                                                     #
# --------------------------------------------------------------------------------------------- #
def adapter_on(script, slept=None, **kw):
    slept = [] if slept is None else slept
    rest = make_client(SecretSet(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, refresh_token=REFRESH),
                       transport=script, sleep=slept.append)
    a = TradeStationAdapter(rest, account_id=ACCOUNT, environ={}, poll_every=0.0, sleep=slept.append, **kw)
    a._connected = True
    return a, slept


def token():
    return ok({**fixture("token.json"), "access_token": ACCESS})


def test_the_access_token_comes_from_the_refresh_token_and_is_reused():
    h = TradeStationHarness()
    h.adapter.connect()
    h.adapter.snapshot()
    assert len(h.venue.token_calls) == 1, "one refresh for the session, not one per call"
    assert h.venue.token_calls[0]["grant_type"] == "refresh_token"


def test_a_401_renews_the_token_once_then_stops():
    script = Script(token(), ok(fixture("error_401.json"), 401), token(), ok(fixture("error_401.json"), 401))
    a, _ = adapter_on(script)
    with pytest.raises(RestError) as e:
        a.rest.get("/brokerage/accounts")
    assert e.value.status == 401 and "access token" in str(e.value), "the broker's own words reach the message"
    assert [p for _, p in script.paths].count("/oauth/token") == 2


def test_the_client_secret_is_optional():
    env = {"TRADESTATION_CLIENT_ID": "id", "TRADESTATION_REFRESH_TOKEN": "rt"}
    assert credentials(env).get("client_secret") == ""
    with pytest.raises(AdapterError) as e:
        credentials({})
    assert "TRADESTATION_CLIENT_ID" in str(e.value) and "TRADESTATION_REFRESH_TOKEN" in str(e.value)


def test_default_endpoint_is_the_simulator():
    a = TradeStationAdapter(environ={"TRADESTATION_CLIENT_ID": "i", "TRADESTATION_REFRESH_TOKEN": "r"})
    a.rest = None
    rest = make_client(credentials(a.environ))
    assert rest.base_url == PAPER_URL == "https://sim-api.tradestation.com/v3"


def test_account_choice():
    h = TradeStationHarness()
    h.adapter.account_id = None
    with pytest.raises(AdapterError) as e:                 # a Cash and a Margin account: ambiguous
        h.adapter.connect()
    assert "TRADESTATION_ACCOUNT_ID" in str(e.value)
    h = TradeStationHarness(environ={"TRADESTATION_ACCOUNT_ID": ACCOUNT})
    h.adapter.account_id = None
    h.adapter.connect()
    assert h.adapter.account_id == ACCOUNT
    h = TradeStationHarness()
    h.adapter.account_id = "123456781"                      # the Futures account of the example
    with pytest.raises(AdapterError):
        h.adapter.connect()
    h = TradeStationHarness()
    h.adapter.account_id = "999"
    with pytest.raises(AdapterError):
        h.adapter.connect()


@pytest.mark.parametrize("position,qty,action", [(0, 5, "BUY"), (0, -5, "SELLSHORT"), (10, -5, "SELL"),
                                                 (-10, 5, "BUYTOCOVER")])
def test_the_trade_action_follows_the_position(position, qty, action):
    h = TradeStationHarness()
    h.venue.positions = {"Positions": [{"AccountID": ACCOUNT, "AssetType": "STOCK", "Symbol": "MSFT",
                                        "Quantity": str(position), "AveragePrice": "200"}] if position else []}
    h.adapter.connect()
    h.adapter.place(h.request("c-1", qty))
    assert json.loads(h.orders_sent()[0])["TradeAction"] == action


def test_orders_that_cross_zero_fractions_and_unknown_tif_are_refused_locally():
    h = TradeStationHarness()
    h.adapter.connect()
    for req in (h.request("c-1", -15), h.request("c-2", 1.5), h.request("c-3", 1, tif="WEEK")):
        h.adapter.place(req)
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 3 and h.orders_sent() == []


def test_body_of_a_stop_limit_order():
    h = TradeStationHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10, order_type="STP LMT", limit_price=199.5, stop_price=200, tif="GTC"))
    body = json.loads(h.orders_sent()[0])
    assert body["OrderType"] == "StopLimit" and body["LimitPrice"] == "199.5" and body["StopPrice"] == "200"
    assert body["TimeInForce"] == {"Duration": "GTC"} and body["AccountID"] == ACCOUNT and body["Route"] == "Intelligent"
    h.adapter.place(h.request("c-2", 10, order_type="LMT"))        # no limit price
    assert len(h.orders_sent()) == 1 and of_type(drain_all(h.adapter), Rejected)


def test_an_errors_only_answer_is_a_refusal_with_the_brokers_words():
    h = TradeStationHarness()
    h.adapter.connect()
    h.reject_next("Order failed. Reason: Type = LMT has invalid Price greater than absolute maximum")
    h.adapter.place(h.request("c-1", 10))
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(rej) == 1 and "invalid Price" in rej[0].reason and "UNCONFIRMED" not in rej[0].reason


def test_an_answer_with_two_orders_is_ambiguous_not_a_refusal():
    two = ok({"Orders": [{"Message": "a", "OrderID": "1"}, {"Message": "b", "OrderID": "2"}]})
    a, _ = adapter_on(Script(token(), ok(fixture("positions.json")), two, ok({"Orders": []})))
    a.place(OrderRequest_("c-1", 10))
    rej = of_type(drain_all(a), Rejected)
    assert len(rej) == 1 and "UNCONFIRMED" in rej[0].reason


def OrderRequest_(client_id, qty, symbol="MSFT"):
    from tradewind.live.messages import OrderRequest
    return OrderRequest(client_id, symbol, float(qty))


def test_recovery_by_matching_needs_exactly_one_candidate():
    h = TradeStationHarness()
    h.adapter.connect()
    h.venue._make({"TradeAction": "BUY", "Quantity": "10", "Symbol": "MSFT", "OrderType": "Market",
                   "TimeInForce": {"Duration": "DAY"}, "OrderConfirmID": "other-1"})     # someone else's, same shape
    h.break_network_on_next_order(still_accepted=True)
    h.adapter.place(h.request("c-1", 10))
    rej = of_type(drain_all(h.adapter), Rejected)
    assert len(h.orders_sent()) == 1, "never resent"
    assert len(rej) == 1 and "UNCONFIRMED" in rej[0].reason, "two candidates: not guessed"


def test_a_recovered_order_is_remembered_and_filled_later():
    h = TradeStationHarness()
    h.adapter.connect()
    h.break_network_on_next_order(still_accepted=True)
    h.adapter.place(h.request("c-1", 10))
    assert [a.client_id for a in of_type(drain_all(h.adapter), Ack)] == ["c-1"]
    h.fill("c-1", 1.0, 215.0)
    execs = drain_all(h.adapter)
    assert any(getattr(e, "price", None) == pytest.approx(215.0) for e in execs)


@pytest.mark.parametrize("code,expected", [("ACK", WORKING), ("OPN", WORKING), ("DON", WORKING), ("RJC", WORKING),
                                           ("FPR", PARTIAL), ("FLL", FILLED), ("FLP", CANCELED), ("CAN", CANCELED),
                                           ("EXP", "expired"), ("UCH", CANCELED), ("REJ", REJECTED)])
def test_status_table(code, expected):
    assert STATUS[code] == expected


def test_every_documented_status_is_mapped_and_an_unknown_one_is_an_error():
    documented = ["ACK", "ASS", "BRC", "BRF", "BRO", "CHG", "CND", "COR", "DIS", "DOA", "DON", "ECN", "EXE", "FPR", "LAT", "OPN", "OSO", "OTHER", "PLA", "REC", "RJC", "RPD", "RSN", "STP", "STT", "SUS", "UCN", "CAN", "EXP", "OUT", "RJR", "SCN", "TSC", "UCH", "REJ", "FLL", "FLP"]
    assert all(c in STATUS for c in documented)
    row = copy.deepcopy(fixture("order_row.json")["Order"])
    row["Status"] = "ZZZ"
    with pytest.raises(TradeStationFormatError):
        parse_order(row, "c-1")


def test_parse_order_of_the_documented_filled_order():
    v = parse_order(fixture("order_row.json")["Order"], "c-1")
    assert (v.broker_id, v.symbol, v.quantity, v.status, v.filled) == ("123456789", "MSFT", 10.0, FILLED, 10.0)
    row = copy.deepcopy(fixture("order_row.json")["Order"])
    row["Legs"] = row["Legs"] * 2
    with pytest.raises(TradeStationFormatError):
        parse_order(row, "c-1")
    del row["Legs"]
    with pytest.raises(TradeStationFormatError):
        parse_order(row, "c-1")


def test_two_partial_fills_between_polls_are_one_execution_at_their_average():
    h = TradeStationHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.fill("c-1", 0.2, 100.0)
    h.fill("c-1", 0.5, 103.0)                    # average of 5 shares: (2*100 + 3*103) / 5
    first = [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]
    assert [e.quantity for e in first] == [5.0] and first[0].price == pytest.approx(101.8)
    h.fill("c-1", 1.0, 110.0)
    second = [e for e in drain_all(h.adapter) if hasattr(e, "exec_id")]
    assert [e.quantity for e in second] == [5.0] and second[0].price == pytest.approx(110.0)


def test_positions_keep_the_sign_and_skip_what_is_not_stock():
    a, _ = adapter_on(Script(token(), ok(fixture("positions.json"))))
    assert a.fetch_positions() == [("MSFT", 10.0, 216.68)]
    short = {"Positions": [{"AssetType": "STOCK", "Symbol": "XYZ", "Quantity": "-3", "AveragePrice": "9.5"},
                           {"AssetType": "STOCKOPTION", "Symbol": "MSFT 261218P450", "Quantity": "1",
                            "AveragePrice": "2"}]}
    a, _ = adapter_on(Script(token(), ok(short)))
    assert a.fetch_positions() == [("XYZ", -3.0, 9.5)]


def test_an_errors_entry_for_the_positions_is_an_error_not_an_empty_book():
    a, _ = adapter_on(Script(token(), ok({"Positions": [], "Errors": [{"AccountID": ACCOUNT, "Error": "Forbidden",
                                                                      "Message": "Request not supported for account type."}]})))
    with pytest.raises(TradeStationFormatError):
        a.fetch_positions()


def test_balances_shape_is_checked():
    a, _ = adapter_on(Script(token(), ok(fixture("balances.json"))))
    assert a.fetch_account() == (pytest.approx(39735538.661), pytest.approx(39893233.6211))
    a, _ = adapter_on(Script(token(), ok({"Balances": [{"AccountID": ACCOUNT, "CashBalance": "1"}]})))
    with pytest.raises(TradeStationFormatError):
        a.fetch_account()
    a, _ = adapter_on(Script(token(), ok({"Balances": [{"AccountID": ACCOUNT, "CashBalance": "x", "Equity": "1"}]})))
    with pytest.raises(TradeStationFormatError):
        a.fetch_account()


def test_listing_refuses_what_is_not_a_list():
    assert listing({"Orders": []}, "Orders") == []
    assert listing({}, "Orders") == []
    for bad in ([], {"Orders": "x"}, {"Orders": [1]}, {"Errors": [{"Error": "x"}]}):
        with pytest.raises(TradeStationFormatError):
            listing(bad, "Orders")


def test_order_ids_are_asked_fifty_at_a_time():
    from tradewind.live.rest import _Working
    script = Script(token(), ok({"Orders": []}))
    a, _ = adapter_on(script)
    a.fetch_orders([_Working(f"c{i}", str(1000 + i), "MSFT", 1.0) for i in range(120)])
    paths = [p for _, p in script.paths if "/orders/" in p]
    assert [len(p.rsplit("/", 1)[1].split(",")) for p in paths] == [50, 50, 20]


def test_state_file_lets_a_restart_follow_the_open_order(tmp_path):
    state = str(tmp_path / "state.json")
    h = TradeStationHarness(state_path=state)
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    again = TradeStationHarness(state_path=state)
    again.venue = h.venue
    again.adapter = again.make_adapter(PAPER_URL)
    again.adapter.connect()
    snap = again.adapter.snapshot()
    assert [o.client_id for o in snap.open_orders] == ["c-1"]
    assert "SENTINEL" not in (tmp_path / "state.json").read_text()


def test_fills_since_read_today_and_history_and_ignore_orders_that_are_not_ours():
    h = TradeStationHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 10))
    drain_all(h.adapter)
    h.fill("c-1", 1.0, 215.0)
    h.venue._make({"TradeAction": "BUY", "Quantity": "3", "Symbol": "AAPL", "OrderType": "Market",
                   "TimeInForce": {"Duration": "DAY"}, "OrderConfirmID": "manual"})
    snap = h.adapter.snapshot(full_sync=True)
    assert [(e.client_id, e.quantity) for e in snap.executions] == [("c-1", 10.0)]


def test_production_url_is_refused_without_both_keys():
    for live, env in ((False, {}), (True, {}), (False, {"TRADEWIND_TRADESTATION_LIVE": "1"})):
        h = TradeStationHarness(live=live, environ=env, base_url=LIVE_URL)
        with pytest.raises(AdapterError):
            h.adapter.connect()
        assert h.venue.requests == []


def test_a_429_on_an_order_is_a_refusal_not_a_retry_loop():
    script = Script(token(), ok(fixture("positions.json")), ok({"Error": "TooManyRequests", "Message": "slow"}, 429))
    a, slept = adapter_on(script, )
    a.place(OrderRequest_("c-1", 10))
    rej = of_type(drain_all(a), Rejected)
    assert len(rej) == 1 and "UNCONFIRMED" not in rej[0].reason
    posts = [p for m, p in script.paths if m == "POST" and p == "/v3/orderexecution/orders"]
    assert len(posts) == 4, "a 429 means the broker took nothing: waited out and retried, then reported"
    assert slept


def test_a_failing_state_file_does_not_turn_a_placed_order_into_a_lost_one(tmp_path):
    h = TradeStationHarness(state_path=str(tmp_path / "no" / "state.json"))
    h.adapter.connect()
    os.chmod(tmp_path, 0o500)
    try:
        h.adapter.place(h.request("c-1", 10))
        out = drain_all(h.adapter)
    finally:
        os.chmod(tmp_path, 0o700)
    assert [a.client_id for a in of_type(out, Ack)] == ["c-1"] and len(h.orders_sent()) == 1


def test_x_ratelimit_reset_is_a_duration_in_seconds():
    h = TradeStationHarness()
    h.adapter.connect()
    h.venue._throttle = None
    script = Script(token(), ok({"Error": "TooManyRequests", "Message": "x"}, 429, {"X-RateLimit-Reset": "120"}),
                    ok(fixture("positions.json")))
    a, slept = adapter_on(script)
    a.rest.get(a._path("positions"))
    assert slept and slept[0] == pytest.approx(60.0), "120 s asked, capped at the client's max wait"


@pytest.mark.parametrize("price", [float("nan"), -5.0, 0.0])
def test_a_price_that_is_not_positive_and_finite_is_refused(price):
    h = TradeStationHarness()
    h.adapter.connect()
    h.adapter.place(h.request("c-1", 1, order_type="LMT", limit_price=price))
    assert len(of_type(drain_all(h.adapter), Rejected)) == 1 and h.orders_sent() == []
