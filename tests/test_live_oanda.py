"""OANDA (tradewind.live.oanda), without the network and without a token.

The venue below is a small in-memory OANDA speaking the REST shapes of the v20 documentation
(``tests/fixtures/oanda`` are hand-written from developer.oanda.com, not recorded): the account
summary, instruments, open positions, orders and their states, transactions (``ORDER_FILL``,
``ORDER_CANCEL``), pricing, and the error body of a rejected order. It runs the broker contract
(``broker_contract.py``) and the OANDA specifics: signed units, precision, prudent rounding, the
client id as the idempotence key, partial fills, the replacement of an order.
"""

from __future__ import annotations

import copy
import json
import os
import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, ok

from tradewind.live import RiskLimits
from tradewind.live.adapter import AdapterError
from tradewind.live.messages import (
    Ack,
    Canceled,
    Connection,
    Execution,
    Notice,
    OrderRequest,
    Rejected,
)
from tradewind.live.oanda import (
    LIVE_URL,
    PAPER_URL,
    InstrumentInfo,
    OandaAdapter,
    credentials,
    make_client,
    norm,
    order_body,
    price_text,
    units_text,
)
from tradewind.live.rest import RestError, SecretSet

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "oanda")
TOKEN = "SENTINEL-oanda-token-0123456789abcdef-never-to-be-seen"
ACCOUNT = "101-004-1234567-001"


def fixture(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        payload = json.load(fh)
    payload.pop("_source", None)
    return payload


def reject_body(reason="INSUFFICIENT_MARGIN", message="Order rejected: insufficient margin"):
    body = fixture("error_400_reject.json")
    body["errorCode"], body["errorMessage"] = reason, message
    body["orderRejectTransaction"]["rejectReason"] = reason
    return body


class Venue(BaseVenue):
    """An OANDA that answers from memory. ``transport`` is what the client calls."""

    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.tx: dict[str, dict] = {}
        self.positions = fixture("open_positions.json")
        self.summary = fixture("account_summary.json")
        self.n = 6400
        self.get_orders_calls = 0

    def next_id(self) -> str:
        self.n += 1
        return str(self.n)

    def by_ext(self, ext):
        return next(o for o in self.orders.values() if (o.get("clientExtensions") or {}).get("id") == ext)

    def _tx(self, kind, **fields):
        t = {"accountID": ACCOUNT, "id": self.next_id(), "time": f"2026-12-11T14:3{len(self.tx) % 10}:00.000000000Z",
             "type": kind, "userID": 1234567, **fields}
        t["batchID"] = t["id"]
        self.tx[t["id"]] = t
        return t

    # -- the wire --------------------------------------------------------------------------
    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return ok({"errorMessage": "Insufficient authorization to perform request."}, 401)
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        if method == "GET":
            retry = self.take_throttle()
            if retry is not None:
                return ok({"errorMessage": "Too many requests"}, 429, {"Retry-After": str(retry)})
            if self._echo:
                return ok({"errorMessage": f"forbidden for {TOKEN} in {ACCOUNT}"}, 403)
        if path == "/v3/accounts":
            return ok(fixture("accounts.json"))
        base = f"/v3/accounts/{ACCOUNT}"
        if not path.startswith(base):
            return ok({"errorMessage": "The provided request was forbidden."}, 403)
        sub = path[len(base):]
        last = {"lastTransactionID": str(self.n)}
        if method == "GET" and sub == "/summary":
            s = copy.deepcopy(self.summary)
            s["account"]["lastTransactionID"] = s["lastTransactionID"] = str(self.n)
            return ok(s)
        if method == "GET" and sub == "/instruments":
            return ok(fixture("instruments.json"))
        if method == "GET" and sub == "/openPositions":
            return ok(self.positions)
        if method == "GET" and sub == "/pricing":
            return ok(fixture("pricing.json"))
        if method == "GET" and sub == "/pendingOrders":
            return ok({"orders": [o for o in self.orders.values() if o["state"] == "PENDING"], **last})
        if method == "GET" and sub == "/orders":
            self.get_orders_calls += 1
            rows = list(self.orders.values())
            if "ids" in query:
                rows = [o for o in rows if o["id"] in query["ids"].split(",")]
            if query.get("state", "PENDING") != "ALL":
                rows = [o for o in rows if o["state"] == query.get("state", "PENDING")]
            return ok({"orders": rows[::-1][: int(query.get("count", 50))], **last})
        if sub == "/orders" and method == "POST":
            return self._post(body)
        if sub.startswith("/orders/"):
            return self._order(method, sub[len("/orders/"):], body)
        if method == "GET" and sub == "/transactions":
            rows = [t for t in self.tx.values() if t["type"] in query.get("type", "").split(",")]
            pages = [f"https://api-fxpractice.oanda.com{base}/transactions/idrange?from={rows[0]['id']}&to={rows[-1]['id']}"] if rows else []
            return ok({"count": len(rows), "from": query.get("from"), "pageSize": 1000, "pages": pages, **last})
        if method == "GET" and sub == "/transactions/idrange":
            kinds = set(query.get("type", "").split(","))
            rows = [t for t in self.tx.values() if int(query["from"]) <= int(t["id"]) <= int(query["to"]) and (not kinds - {""} or t["type"] in kinds)]
            return ok({"transactions": rows, **last})
        if method == "GET" and sub.startswith("/transactions/sinceid"):
            kinds = set(query.get("type", "").split(","))
            rows = [t for t in self.tx.values() if int(t["id"]) > int(query["id"]) and (not kinds - {""} or t["type"] in kinds)]
            return ok({"transactions": rows, **last})
        if method == "GET" and sub.startswith("/transactions/"):
            t = self.tx.get(sub.rsplit("/", 1)[1])
            return ok({"transaction": t, **last}) if t else ok({"errorMessage": "The transaction ID specified does not exist"}, 404)
        return ok({"errorMessage": f"no route {method} {path}"}, 404)

    def _lookup(self, spec):
        if spec.startswith("@"):
            return next((o for o in self.orders.values() if (o.get("clientExtensions") or {}).get("id") == spec[1:]), None)
        return self.orders.get(spec)

    def _order(self, method, rest, body):
        spec, _, action = rest.partition("/")
        o = self._lookup(urllib.parse.unquote(spec))
        if o is None:
            return ok({"errorCode": "NO_SUCH_ORDER", "errorMessage": "The order ID specified does not exist"}, 404)
        if method == "GET" and not action:
            return ok({"order": o, "lastTransactionID": str(self.n)})
        if method == "PUT" and action == "cancel":
            if o["state"] != "PENDING":
                return ok({"errorMessage": "The order is not pending"}, 404)
            return ok({"orderCancelTransaction": self._cancel(o, "CLIENT_REQUEST"), "lastTransactionID": str(self.n)})
        if method == "PUT" and not action:
            if o["state"] != "PENDING":
                return ok({"errorMessage": "The order is not pending"}, 404)
            self.posted.append(body.decode())
            cancel = self._cancel(o, "CLIENT_REQUEST_REPLACED")
            new = self._make(json.loads(body)["order"])
            return ok({"orderCancelTransaction": cancel, "orderCreateTransaction": self.tx[new["id"]],
                       "lastTransactionID": str(self.n)}, 201)
        return ok({"errorMessage": "no such route"}, 404)

    def _cancel(self, o, reason):
        t = self._tx("ORDER_CANCEL", orderID=o["id"], reason=reason)
        o.update(state="CANCELLED", cancellingTransactionID=t["id"], cancelledTime=t["time"])
        return t

    def _post(self, body):
        text = body.decode()
        self.posted.append(text)
        order = json.loads(text)["order"]
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(order)
            raise OSError("connection reset by peer")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            if self._echo:
                msg += f" token={TOKEN} account={ACCOUNT}"
            return ok(reject_body(message=msg), 400)
        if self._echo:
            return ok({"errorMessage": f"no {TOKEN} for {ACCOUNT}"}, 403)
        ext = (order.get("clientExtensions") or {}).get("id")
        if ext and any((o.get("clientExtensions") or {}).get("id") == ext for o in self.orders.values()):
            return ok(reject_body("CLIENT_ORDER_ID_ALREADY_EXISTS", "The client order id is already in use"), 400)
        o = self._make(order)
        created = self.tx[o["id"]]
        answer = {"orderCreateTransaction": created, "relatedTransactionIDs": [o["id"]], "lastTransactionID": o["id"]}
        if order["type"] == "MARKET":
            fill = self._fill_tx(o, abs(float(order["units"])), 1.13027)
            answer["orderFillTransaction"] = fill
            answer["relatedTransactionIDs"].append(fill["id"])
            answer["lastTransactionID"] = fill["id"]
        return ok(answer, 201)

    def _make(self, req):
        created = self._tx(req["type"] + "_ORDER", instrument=req["instrument"], units=req["units"],
                           timeInForce=req.get("timeInForce"), reason="CLIENT_ORDER", **{
                               k: v for k, v in req.items() if k in ("price", "priceBound", "gtdTime", "clientExtensions")})
        o = {"id": created["id"], "createTime": created["time"], "state": "PENDING", "type": req["type"],
             "instrument": req["instrument"], "units": req["units"], "timeInForce": req.get("timeInForce"),
             "positionFill": "DEFAULT", "triggerCondition": "DEFAULT",
             **{k: v for k, v in req.items() if k in ("price", "priceBound", "gtdTime", "clientExtensions")}}
        self.orders[o["id"]] = o
        return o

    def _fill_tx(self, o, units, price):
        sign = -1 if float(o["units"]) < 0 else 1
        t = self._tx("ORDER_FILL", orderID=o["id"], instrument=o["instrument"], units=f"{sign * units:g}",
                     price=f"{price:.5f}", reason="LIMIT_ORDER" if o["type"] == "LIMIT" else "MARKET_ORDER",
                     commission="0.0000", pl="0.0000", financing="0.0000", accountBalance="43650.0")
        o["filled"] = o.get("filled", 0.0) + units
        if o["filled"] >= abs(float(o["units"])) - 1e-9:
            o.update(state="FILLED", fillingTransactionID=t["id"], filledTime=t["time"])
        return t

    def fill(self, ext, fraction, price):
        o = self.by_ext(ext)
        total = abs(float(o["units"]))
        cum = round(total * fraction)
        done = o.get("filled", 0.0)
        if cum > done:
            self._fill_tx(o, cum - done, price)


class OandaHarness(BaseHarness):
    secrets = (TOKEN, ACCOUNT)
    real_hosts = ("api-fxtrade.oanda.com",)
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "oanda.com"
    symbol = "EURUSD"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        rest = make_client(SecretSet(token=TOKEN, account=ACCOUNT), base_url=base_url,
                           transport=self.venue.transport, sleep=self.slept.append)
        return OandaAdapter(rest, live=self.live, limits=self.limits, environ=self.environ,
                            sleep=self.slept.append, **self.kw)

    def request(self, client_id, quantity, **fields):
        fields.setdefault("order_type", "LMT")
        fields.setdefault("limit_price", 1.1)
        fields.setdefault("tif", "GTC")
        return super().request(client_id, quantity, **fields)

    @property
    def requests(self):
        return [(m, u) for m, u in self.venue.requests if self.host in u]

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id, fraction, price)

    def cancel_at_venue(self, client_id):
        o = self.venue.by_ext(client_id)
        self.venue._cancel(o, "CLIENT_REQUEST")


class TestOandaContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return OandaHarness


def adapter_for(**kw):
    h = OandaHarness(**kw)
    h.adapter.connect()
    h.adapter.drain()
    return h


def restarted(h):
    """A new adapter on the same account (a restart): nothing but the venue is kept."""
    h2 = OandaHarness()
    h2.venue = h.venue
    h2.adapter = h2.make_adapter(PAPER_URL)
    h2.adapter.connect()
    return h2


def req(**kw):
    base = {"client_id": "c-1", "symbol": "EURUSD", "quantity": 1000.0, "order_type": "LMT",
            "limit_price": 1.1, "tif": "GTC"}
    base.update(kw)
    return OrderRequest(**base)


EURUSD = InstrumentInfo.parse(fixture("instruments.json")["instruments"][0])
USDJPY = InstrumentInfo.parse(fixture("instruments.json")["instruments"][1])
GOLD = InstrumentInfo.parse(fixture("instruments.json")["instruments"][4])


# --------------------------------------------------------------------------------------------- #
# credentials and the default environment                                                       #
# --------------------------------------------------------------------------------------------- #
class TestEnvironment:
    def test_the_default_base_url_is_practice(self):
        assert PAPER_URL == "https://api-fxpractice.oanda.com"
        assert make_client(SecretSet(token="t")).base_url == PAPER_URL

    def test_missing_token_names_the_variable_and_nothing_else(self):
        with pytest.raises(AdapterError, match="OANDA_API_TOKEN"):
            credentials({})

    def test_token_and_account_are_read_from_the_environment_only(self):
        s = credentials({"OANDA_API_TOKEN": "tok-xyz-123", "OANDA_ACCOUNT_ID": ACCOUNT})
        assert s.get("token") == "tok-xyz-123" and s.get("account") == ACCOUNT
        assert "tok-xyz-123" not in repr(s) and ACCOUNT not in repr(s)

    def test_one_account_is_found_from_the_token(self):
        h = OandaHarness()
        h.adapter.rest.auth.secrets.update("account", "")
        h.adapter.rest.auth.secrets._values.pop("account")
        h.adapter.connect()
        assert h.adapter.account_id == ACCOUNT

    def test_several_accounts_without_an_id_is_an_error(self):
        h = OandaHarness()
        h.adapter.rest.auth.secrets._values.pop("account")
        accounts = fixture("accounts.json")
        accounts["accounts"].append({"id": "101-004-1234567-002", "tags": []})
        t = h.venue.transport
        h.adapter.rest.transport = lambda m, u, hd, b, to: ok(accounts) if u.endswith("/v3/accounts") else t(m, u, hd, b, to)
        with pytest.raises(AdapterError, match="OANDA_ACCOUNT_ID"):
            h.adapter.connect()

    def test_the_account_currency_is_the_session_currency(self):
        h = adapter_for()
        assert h.adapter.currency == "CHF"
        assert h.adapter.snapshot().currency == "CHF"

    def test_a_hedging_account_is_flagged(self):
        h = OandaHarness()
        h.venue.summary["account"]["hedgingEnabled"] = True
        h.adapter.connect()
        assert any("hedging" in m.message for m in of_type(h.adapter.drain(), Notice))

    def test_every_request_carries_a_bearer_token_and_rfc3339(self):
        seen = []
        h = OandaHarness()
        t = h.venue.transport
        h.adapter.rest.transport = lambda m, u, hd, b, to: (seen.append(hd), t(m, u, hd, b, to))[1]
        h.adapter.connect()
        assert seen and all(hd["Authorization"] == f"Bearer {TOKEN}" and hd["Accept-Datetime-Format"] == "RFC3339"
                            for hd in seen)

    def test_a_revoked_token_stops_the_session_after_one_request(self):
        h = adapter_for()
        h.adapter.rest.auth.secrets.update("token", "revoked")
        n = len(h.venue.requests)
        snap = h.adapter.snapshot()
        assert snap.cash is None and len(h.venue.requests) == n + 1
        msgs = of_type(h.adapter.drain(), Connection)
        assert len(msgs) == 1 and not msgs[0].connected and "401" in msgs[0].message
        assert not h.adapter.is_connected()
        h.adapter.drain()
        assert len(h.venue.requests) == n + 1
        for text in [m.message for m in msgs]:
            assert TOKEN not in text and "revoked" not in text


# --------------------------------------------------------------------------------------------- #
# the order body                                                                                #
# --------------------------------------------------------------------------------------------- #
class TestUnitsAndPrices:
    def test_units_are_signed_and_plain(self):
        assert units_text(100, EURUSD) == "100"
        assert units_text(-100, EURUSD) == "-100"
        assert units_text(1e6, EURUSD) == "1000000"
        assert units_text(-12345678.0, EURUSD) == "-12345678"

    def test_units_are_cut_toward_zero_to_the_instrument_precision(self):
        assert units_text(100.9, EURUSD) == "100" and units_text(-100.9, EURUSD) == "-100"
        assert units_text(99.99999999999999, EURUSD) == "100"          # float noise is not a missing unit
        assert units_text(1.26, GOLD) == "1.2" and units_text(-1.26, GOLD) == "-1.2"

    def test_a_quantity_below_the_minimum_or_above_the_maximum_is_refused(self):
        with pytest.raises(ValueError, match="minimum"):
            units_text(0.4, EURUSD)
        with pytest.raises(ValueError, match="minimum"):
            units_text(0.05, GOLD)
        with pytest.raises(ValueError, match="maximum"):
            units_text(200_000_000, EURUSD)

    def test_no_exponent_ever(self):
        for q in (1e-9, 5e-05, 1e22):
            try:
                text = units_text(q, InstrumentInfo("X_Y", units_precision=9, minimum_units=__import__("decimal").Decimal("0.000000001")))
            except ValueError:
                continue
            assert "e" not in text.lower()

    def test_buy_limit_rounds_down_sell_limit_up_stop_to_nearest(self):
        assert price_text(1.123456, EURUSD, "p", "buy") == "1.12345"
        assert price_text(1.123456, EURUSD, "p", "sell") == "1.12346"
        assert price_text(1.123454, EURUSD, "p", None) == "1.12345"
        assert price_text(1.123456, EURUSD, "p", None) == "1.12346"
        assert price_text(150.1239, USDJPY, "p", "buy") == "150.123"
        assert price_text(150.1231, USDJPY, "p", "sell") == "150.124"

    def test_an_exact_price_and_float_noise_are_kept(self):
        assert price_text(1.1, EURUSD, "p", "buy") == "1.1"
        assert price_text(1.1000000000000001, EURUSD, "p", "sell") == "1.1"
        assert price_text(150.29999999999998, USDJPY, "p", "buy") == "150.3"
        assert price_text(0.00001, EURUSD, "p", "buy") == "0.00001"

    def test_a_price_that_rounds_to_nothing_or_is_not_a_price_is_refused(self):
        for bad in (0.0, -1.0, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                price_text(bad, EURUSD, "limit price", "buy")
        with pytest.raises(ValueError, match="rounds to nothing"):
            price_text(0.000001, EURUSD, "limit price", "buy")


class TestOrderBody:
    def test_market_order_is_fill_or_kill_with_the_client_id(self):
        b = order_body(req(order_type="MKT", limit_price=None, tif="DAY"), EURUSD, "c-1")
        assert b == {"order": {"type": "MARKET", "instrument": "EUR_USD", "units": "1000", "timeInForce": "FOK",
                               "positionFill": "DEFAULT", "clientExtensions": {"id": "c-1"}}}

    def test_a_sale_has_negative_units(self):
        assert order_body(req(quantity=-250.0), EURUSD, "x")["order"]["units"] == "-250"

    def test_limit_order(self):
        o = order_body(req(quantity=-1000.0, limit_price=1.123456), EURUSD, "x")["order"]
        assert o["type"] == "LIMIT" and o["price"] == "1.12346" and o["timeInForce"] == "GTC"
        assert o["triggerCondition"] == "DEFAULT" and "priceBound" not in o

    def test_day_is_good_for_day(self):
        assert order_body(req(tif="DAY"), EURUSD, "x")["order"]["timeInForce"] == "GFD"

    def test_stop_and_stop_limit(self):
        s = order_body(req(order_type="STP", limit_price=None, stop_price=1.2), EURUSD, "x")["order"]
        assert s["type"] == "STOP" and s["price"] == "1.2" and "priceBound" not in s
        sl = order_body(req(order_type="STP LMT", stop_price=1.2, limit_price=1.2005, quantity=-5), EURUSD, "x")["order"]
        assert sl["type"] == "STOP" and sl["price"] == "1.2" and sl["priceBound"] == "1.20050"[:-1]

    def test_good_till_date(self):
        o = order_body(req(tif="GTD", good_till=1_796_900_000 * 10**9), EURUSD, "x")["order"]
        assert o["timeInForce"] == "GTD" and o["gtdTime"] == "2026-12-10T10:53:20.000000000Z"
        with pytest.raises(ValueError, match="good_till"):
            order_body(req(tif="GTD"), EURUSD, "x")

    def test_what_oanda_cannot_do_is_refused(self):
        with pytest.raises(ValueError, match="no OANDA counterpart"):
            order_body(req(order_type="MOC"), EURUSD, "x")
        with pytest.raises(ValueError, match="limit price"):
            order_body(req(limit_price=None), EURUSD, "x")
        with pytest.raises(ValueError, match="time in force"):
            order_body(req(tif="OPG"), EURUSD, "x")

    def test_symbols_are_found_whatever_their_separator(self):
        h = adapter_for()
        for s in ("EURUSD", "EUR/USD", "EUR_USD", "eurusd"):
            assert h.adapter.instrument_of(s).name == "EUR_USD"
        with pytest.raises(ValueError, match="no instrument"):
            h.adapter.instrument_of("AAPL")
        assert norm("XAU_USD") == "XAUUSD"

    def test_an_unsafe_client_id_is_hashed_a_safe_one_is_kept(self):
        a = adapter_for().adapter
        assert a.token_of("twa-2026-12-11-3") == "twa-2026-12-11-3"
        hashed = a.token_of("a/b c@d" + "x" * 100)
        assert hashed.startswith("tw") and len(hashed) == 26 and a.token_of("a/b c@d" + "x" * 100) == hashed
        assert a.client_of(hashed) == hashed


# --------------------------------------------------------------------------------------------- #
# orders                                                                                        #
# --------------------------------------------------------------------------------------------- #
class TestOrders:
    def test_a_market_order_is_filled_at_once_and_reported_once(self):
        h = adapter_for()
        h.adapter.place(req(order_type="MKT", limit_price=None, quantity=-100.0, tif="DAY"))
        out = drain_all(h.adapter)
        assert [a.client_id for a in of_type(out, Ack)] == ["c-1"]
        execs = of_type(out, Execution)
        assert len(execs) == 1 and execs[0].quantity == -100 and execs[0].price == pytest.approx(1.13027)
        assert execs[0].symbol == "EURUSD" and execs[0].exec_id
        assert of_type(drain_all(h.adapter), Execution) == []
        assert "c-1" not in h.adapter._working

    def test_the_rejection_reason_is_in_the_message(self):
        h = adapter_for()
        h.venue._reject = "insufficient margin"
        h.adapter.place(req())
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and "insufficient margin" in rej[0].reason and "INSUFFICIENT_MARGIN" in rej[0].reason

    def test_an_order_that_is_cancelled_at_once_is_reported_cancelled(self):
        h = adapter_for()
        t = h.venue.transport

        def cancelled(method, url, headers, body, timeout):
            r = t(method, url, headers, body, timeout)
            if method == "POST" and url.endswith("/orders"):
                d = json.loads(r.text)
                o = h.venue.orders[d["orderCreateTransaction"]["id"]]
                d["orderCancelTransaction"] = h.venue._cancel(o, "MARKET_HALTED")
                return ok(d, 201)
            return r

        h.adapter.rest.transport = cancelled
        h.adapter.place(req())
        out = drain_all(h.adapter)
        c = of_type(out, Canceled)
        assert len(c) == 1 and c[0].client_id == "c-1" and "MARKET_HALTED" in c[0].reason

    def test_a_good_till_date_that_passed_is_expired(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h.venue._cancel(h.venue.by_ext("c-1"), "TIME_IN_FORCE_EXPIRED")
        c = of_type(drain_all(h.adapter), Canceled)
        assert len(c) == 1 and c[0].expired

    def test_a_resting_order_filled_in_two_pieces(self):
        h = adapter_for()
        h.adapter.place(req(quantity=1000.0))
        drain_all(h.adapter)
        h.venue.fill("c-1", 0.4, 1.1)
        first = of_type(h.adapter.drain(), Execution)
        h.venue.fill("c-1", 1.0, 1.1)
        second = of_type(h.adapter.drain(), Execution)
        assert [e.quantity for e in first] == [400.0] and [e.quantity for e in second] == [600.0]
        assert "c-1" not in h.adapter._working

    def test_an_order_filled_for_less_than_asked_has_its_remainder_cancelled(self):
        h2 = adapter_for()
        h2.adapter.place(req(quantity=1000.0))
        drain_all(h2.adapter)
        o = h2.venue.by_ext("c-1")
        h2.venue._fill_tx(o, 300, 1.1)
        o.update(state="FILLED", fillingTransactionID=max(h2.venue.tx, key=int))        # a partial IOC: filled, the rest cancelled
        out = drain_all(h2.adapter)
        assert [e.quantity for e in of_type(out, Execution)] == [300.0]
        c = of_type(out, Canceled)
        assert len(c) == 1 and "remainder" in c[0].reason

    def test_the_same_client_id_sent_again_adopts_the_held_order(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h2 = OandaHarness()
        h2.venue = h.venue                                   # a restart: a new adapter on the same account
        h2.adapter = h2.make_adapter(PAPER_URL)
        h2.adapter.connect()
        h2.adapter.place(req())
        out = drain_all(h2.adapter)
        assert [a.client_id for a in of_type(out, Ack)] == ["c-1"] and of_type(out, Rejected) == []
        assert len(h.venue.orders) == 1

    def test_the_same_id_on_another_order_is_a_refusal_not_an_adoption(self):
        h = adapter_for()
        h.adapter.place(req(quantity=1000.0))
        drain_all(h.adapter)
        h2 = OandaHarness()
        h2.venue = h.venue
        h2.adapter = h2.make_adapter(PAPER_URL)
        h2.adapter.connect()
        h2.adapter.place(req(quantity=500.0))                # a new session counting from 1 again
        out = drain_all(h2.adapter)
        assert len(of_type(out, Rejected)) == 1 and "CLIENT_ORDER_ID_ALREADY_EXISTS" in of_type(out, Rejected)[0].reason
        assert len(h.venue.orders) == 1

    def test_a_lost_answer_is_found_by_its_client_id_and_not_resent(self):
        h = adapter_for()
        h.venue._net = True
        h.adapter.place(req())
        out = drain_all(h.adapter)
        assert [a.client_id for a in of_type(out, Ack)] == ["c-1"] and len(h.venue.posted) == 1
        assert any(u.endswith("/orders/@c-1") for _m, u in h.requests)

    def test_a_network_failure_with_no_order_at_the_broker_is_unconfirmed_and_not_resent(self):
        h = adapter_for()
        h.venue._net = False
        h.adapter.place(req())
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and "UNCONFIRMED" in rej[0].reason and len(h.venue.posted) == 1

    def test_cancel_uses_put_and_the_order_id(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h.adapter.cancel("c-1")
        assert any(m == "PUT" and u.endswith("/cancel") for m, u in h.requests)
        out = of_type(drain_all(h.adapter), Canceled)
        assert [c.client_id for c in out] == ["c-1"]

    def test_cancel_of_an_order_already_gone_is_quiet(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h.venue.orders.clear()
        h.adapter.cancel("c-1")
        assert [n for n in of_type(h.adapter.drain(), Notice) if "cancel" in n.message] == []

    def test_replace_cancels_and_creates_and_keeps_following_the_order(self):
        h = adapter_for()
        h.adapter.place(req(quantity=1000.0, limit_price=1.1))
        drain_all(h.adapter)
        new_id = h.adapter.replace("c-1", limit_price=1.0995)
        old = h.venue.by_ext("c-1")
        assert old["state"] == "CANCELLED" and new_id in h.venue.orders
        assert h.venue.orders[new_id]["price"] == "1.0995"
        assert h.venue.orders[new_id]["clientExtensions"]["id"] != "c-1"
        h.venue.fill(h.venue.orders[new_id]["clientExtensions"]["id"], 1.0, 1.0995)
        execs = of_type(drain_all(h.adapter), Execution)
        assert [e.client_id for e in execs] == ["c-1"] and execs[0].quantity == 1000
        with pytest.raises(ValueError):
            h.adapter.replace("never-sent", limit_price=1.0)

    def test_risk_limits_see_the_signed_quantity(self):
        h = adapter_for(limits=RiskLimits(allow_short=False))
        h.adapter.place(req(symbol="USDCAD", quantity=-1.0))   # not an instrument of the fixture
        assert of_type(drain_all(h.adapter), Rejected)

    def test_an_unknown_instrument_sends_nothing(self):
        h = adapter_for()
        h.adapter.place(req(symbol="AAPL"))
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and "no instrument" in rej[0].reason and h.venue.posted == []

    def test_a_quantity_under_the_minimum_sends_nothing(self):
        h = adapter_for()
        h.adapter.place(req(quantity=0.4))
        rej = of_type(drain_all(h.adapter), Rejected)
        assert len(rej) == 1 and h.venue.posted == []


# --------------------------------------------------------------------------------------------- #
# the account                                                                                   #
# --------------------------------------------------------------------------------------------- #
class TestAccount:
    def test_cash_is_the_balance_and_equity_the_nav(self):
        snap = adapter_for().adapter.snapshot()
        assert snap.cash == pytest.approx(43650.78835) and snap.net_liquidation == pytest.approx(43650.78835)

    def test_positions_are_net_signed_units_under_the_strategy_names(self):
        snap = adapter_for().adapter.snapshot()
        assert snap.positions == (("EURUSD", 350.0, 1.13032), ("USDCAD", -600.0, 1.28241))

    def test_a_flat_position_is_not_reported(self):
        h = adapter_for()
        h.venue.positions["positions"][0]["long"]["units"] = "0"
        assert [p[0] for p in h.adapter.snapshot().positions] == ["USDCAD"]

    def test_positions_come_back_under_the_symbols_the_strategy_gave(self):
        h = OandaHarness(symbols=["EUR/USD"])
        h.adapter.connect()
        assert [p[0] for p in h.adapter.snapshot().positions] == ["EUR/USD", "USDCAD"]

    def test_open_orders_are_ours_only(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h.venue.orders["9999"] = {**fixture("pending_orders.json")["orders"][0], "id": "9999"}    # another client's
        snap = h.adapter.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["c-1"]

    def test_a_restart_follows_its_working_orders_again(self):
        h = adapter_for()
        h.adapter.place(req(client_id="twa-1"))
        drain_all(h.adapter)
        h2 = restarted(h)
        snap = h2.adapter.snapshot(full_sync=True)
        assert [o.client_id for o in snap.open_orders] == ["twa-1"] and "twa-1" in h2.adapter._working
        h.venue.fill("twa-1", 1.0, 1.1)
        assert [e.quantity for e in of_type(drain_all(h2.adapter), Execution)] == [1000.0]

    def test_restart_after_a_partial_fill_counts_nothing_twice(self):
        h = adapter_for()
        h.adapter.place(req(client_id="twa-1", quantity=1000.0))
        drain_all(h.adapter)
        h.venue.fill("twa-1", 0.4, 1.1)
        first = of_type(h.adapter.drain(), Execution)
        assert [e.quantity for e in first] == [400.0]
        h2 = restarted(h)
        snap = h2.adapter.snapshot(full_sync=True)
        assert [e.quantity for e in snap.executions] == [400.0]               # the resync sees the first piece
        assert [e.exec_id for e in snap.executions] == [e.exec_id for e in first]
        h.venue.fill("twa-1", 1.0, 1.1)
        later = of_type(drain_all(h2.adapter), Execution)
        assert [e.quantity for e in later] == [600.0]                         # and the first is not counted again

    def test_prices_are_the_closeout_bid_and_ask(self):
        h = adapter_for()
        assert h.adapter.prices(["EURUSD"]) == {"EURUSD": (1.13011, 1.13032, True)}

    def test_instruments_carry_pip_and_precisions(self):
        h = adapter_for()
        ins = h.adapter.instruments["USD_JPY"]
        assert (ins.pip_location, ins.display_precision, ins.units_precision) == (-2, 3, 0)
        assert str(ins.pip) == "0.01"
        assert h.adapter.instruments["XAU_USD"].units_precision == 1


# --------------------------------------------------------------------------------------------- #
# production                                                                                    #
# --------------------------------------------------------------------------------------------- #
class TestProduction:
    def test_the_production_url_is_refused_unarmed_and_accepted_armed(self):
        for live, env in ((False, {}), (True, {}), (False, {"TRADEWIND_OANDA_LIVE": "1"})):
            with pytest.raises(AdapterError):
                OandaHarness().production(live, env).connect()
        a = OandaHarness().production(True, {"TRADEWIND_OANDA_LIVE": "1"})
        a.connect()
        assert a.mode == "LIVE"

    def test_an_unarmed_adapter_never_sends_to_production(self):
        h = OandaHarness()
        a = h.production(True, {})
        with pytest.raises(AdapterError):
            a.connect()
        assert h.venue.requests == []

    def test_the_error_of_a_refused_unarmed_start_names_the_variable(self):
        with pytest.raises(AdapterError, match="TRADEWIND_OANDA_LIVE"):
            OandaHarness().production(False, {}).connect()


def test_a_rest_error_message_never_holds_the_token_or_the_account():
    h = adapter_for()
    h.venue._echo = True
    snap = h.adapter.snapshot()
    assert snap.cash is None
    texts = [repr(m) for m in h.adapter.drain()]
    assert texts and all(TOKEN not in t and ACCOUNT not in t for t in texts)
    with pytest.raises(RestError) as ei:
        h.adapter.rest.get("/v3/accounts/" + ACCOUNT + "/summary")
    assert TOKEN not in str(ei.value) and ACCOUNT not in str(ei.value)


def _lose_the_answer_of_the_replacement(h, taken):
    """The PUT that replaces an order: the venue takes it (or not) and the connection resets."""
    t = h.venue.transport

    def transport(m, u, hd, b, to):
        if m == "PUT" and not u.endswith("/cancel"):
            if taken:
                t(m, u, hd, b, to)
            raise OSError("connection reset by peer")
        return t(m, u, hd, b, to)

    h.adapter.rest.transport = transport


class TestTriggeredAndReplace:
    def test_a_triggered_order_is_still_working_not_filled_or_cancelled(self):
        h = adapter_for()
        h.adapter.place(req())
        drain_all(h.adapter)
        h.venue.by_ext("c-1")["state"] = "TRIGGERED"
        out = drain_all(h.adapter, 9)                          # past the polls a FILLED order without fills waits
        assert not of_type(out, Execution) and not of_type(out, Canceled) and not of_type(out, Rejected)
        assert "c-1" in h.adapter._working

    def test_replace_after_a_lost_answer_follows_the_new_order(self):
        h = adapter_for()
        h.adapter.place(req(quantity=1000.0))
        drain_all(h.adapter)
        _lose_the_answer_of_the_replacement(h, taken=True)
        new_id = h.adapter.replace("c-1", limit_price=1.0995)
        assert h.adapter._working["c-1"].broker_id == new_id and h.venue.orders[new_id]["state"] == "PENDING"
        assert len(h.venue.posted) == 2                       # the order, then the PUT once: never again

    def test_replace_that_was_not_taken_says_unconfirmed(self):
        h = adapter_for()
        h.adapter.place(req(quantity=1000.0))
        drain_all(h.adapter)
        _lose_the_answer_of_the_replacement(h, taken=False)
        with pytest.raises(RestError, match="UNCONFIRMED"):
            h.adapter.replace("c-1", limit_price=1.0995)
        assert h.venue.orders[h.adapter._working["c-1"].broker_id]["state"] == "PENDING"

    def test_a_new_session_never_reuses_a_replacement_id(self):
        import time

        h = adapter_for()
        h.adapter.place(req(client_id="twa-1"))
        drain_all(h.adapter)
        h.adapter.replace("twa-1", limit_price=1.05)
        h.adapter._replaced = 0                               # a new session: the counter restarts at 1
        h.adapter._clock_ns = lambda: time.time_ns() + 5 * 10**9
        h.adapter.replace("twa-1", limit_price=1.06)
        ids = [o["clientExtensions"]["id"] for o in h.venue.orders.values()]
        assert len(ids) == 3 and len(set(ids)) == 3
