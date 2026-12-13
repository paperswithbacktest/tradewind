"""dYdX v4 (tradewind.live.dydx), without the network, without a wallet.

The indexer below answers the shapes of the documentation's type pages (orders, fills,
subaccount, positions: hand-written, not recorded), and a fake ``OrderNode`` stands where your
wallet's signer would: it records the orders it is asked to place and makes them appear in the
indexer, as a validator would.
"""

from __future__ import annotations

import urllib.parse

import pytest
from broker_contract import BrokerContract, drain_all, of_type
from rest_venue import BaseHarness, BaseVenue, Script, ok

from tradewind.live.adapter import AdapterError
from tradewind.live.dydx import (
    LIVE_URL,
    PAPER_URL,
    DydxAdapter,
    DydxFormatError,
    DydxOrder,
    client_id_of,
    make_client,
    parse_order,
)
from tradewind.live.messages import Ack, Execution, Notice, OrderRequest, Rejected

ADDRESS = "dydx14zzueazeh0hj67cghhf9jypslcf9sh2n5k6art"


class Venue(BaseVenue):
    def __init__(self):
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.fills: list[dict] = []
        self.sub = {"address": ADDRESS, "subaccountNumber": 0, "equity": "12000.5", "freeCollateral": "9000",
                    "marginEnabled": True, "latestProcessedBlockHeight": "100",
                    "assetPositions": {"USDC": {"symbol": "USDC", "side": "LONG", "size": "10000", "assetId": "0",
                                                "subaccountNumber": 0}},
                    "openPerpetualPositions": {"BTC-USD": {"market": "BTC-USD", "status": "OPEN", "side": "LONG",
                                                           "size": "0.04", "entryPrice": "50000"},
                                               "ETH-USD": {"market": "ETH-USD", "status": "OPEN", "side": "SHORT",
                                                           "size": "-1", "entryPrice": "3000"}}}

    def transport(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        retry = self.take_throttle()
        if retry is not None:
            return ok({"errors": [{"msg": "rate"}]}, 429, {"Retry-After": str(retry)})
        if parts.path == f"/v4/addresses/{ADDRESS}/subaccountNumber/0":
            return ok({"subaccount": self.sub})
        if parts.path == "/v4/orders":
            assert q["address"] == ADDRESS
            return ok(list(self.orders.values()))
        if parts.path.startswith("/v4/orders/"):
            o = self.orders.get(parts.path.rsplit("/", 1)[1])
            return ok(o) if o else ok({"errors": [{"msg": "not found"}]}, 404)
        if parts.path == "/v4/fills":
            return ok({"fills": self.fills})
        return ok({"errors": [{"msg": "no route"}]}, 404)

    def place(self, order: DydxOrder):
        self.posted.append(f"{order.client_id} {order.ticker} {order.side} {order.size}")
        if self._net is not None:
            accepted, self._net = self._net, None
            if accepted:
                self._make(order)
            raise ConnectionError("node unreachable")
        if self._reject is not None:
            msg, self._reject = self._reject, None
            raise ValueError(f"broadcast refused: {msg}")
        self._make(order)

    def _make(self, order):
        oid = f"id-{len(self.orders)}"
        self.orders[oid] = {"id": oid, "clientId": str(order.client_id), "ticker": order.ticker, "side": order.side,
                            "size": f"{order.size:g}", "price": f"{order.price:g}", "status": "Open", "totalFilled": "0",
                            "orderFlags": "64", "timeInForce": "GTT", "goodTilBlockTime": "2027-01-01T00:00:00Z",
                            "updatedAt": "2026-12-11T14:30:00.000Z"}

    def by_cid(self, cid):
        return next(o for o in self.orders.values() if o["clientId"] == str(cid))

    def fill(self, cid, fraction, price):
        o = self.by_cid(cid)
        total, done = float(o["size"]), float(o["totalFilled"])
        cum = round(total * fraction, 8)
        if cum <= done:
            return
        o.update(totalFilled=f"{cum:g}", status="Filled" if cum >= total else "Open")
        self.fills.append({"id": f"fill-{len(self.fills)}", "side": o["side"], "liquidity": "TAKER", "type": "LIMIT",
                           "market": o["ticker"], "marketType": "PERPETUAL", "price": f"{price:g}",
                           "size": f"{cum - done:g}", "fee": "0.25", "createdAt": f"2026-12-11T14:31:0{len(self.fills)}Z",
                           "createdAtHeight": "101", "orderId": o["id"], "subaccountNumber": 0})


class FakeNode:
    def __init__(self, venue, network="testnet"):
        self.venue, self.network, self.cancelled = venue, network, []

    def place_order(self, order):
        self.venue.place(order)
        return "TXHASH"

    def cancel_order(self, order):
        self.cancelled.append(order.client_id)
        return "TXHASH"


class DydxHarness(BaseHarness):
    secrets = ()                     # no key: the wallet lives in your OrderNode, never in the adapter
    real_hosts = ("//indexer.dydx.trade",)
    paper_url, live_url, host = PAPER_URL, LIVE_URL, "dydx."
    symbol = "BTC-USD"

    def make_venue(self):
        return Venue()

    def make_adapter(self, base_url):
        network = "testnet" if base_url == PAPER_URL else "mainnet"
        self.node = FakeNode(self.venue, network)
        return DydxAdapter(make_client(base_url=base_url, transport=self.venue.transport, sleep=self.slept.append),
                           node=self.node, address=ADDRESS, live=self.live, limits=self.limits, environ=self.environ,
                           sleep=self.slept.append, **self.kw)

    def request(self, client_id, quantity, **fields):
        fields.setdefault("order_type", "LMT")
        fields.setdefault("limit_price", 50000.0)
        fields.setdefault("tif", "GTC")
        return OrderRequest(client_id, fields.pop("symbol", self.symbol), float(quantity), **fields)

    def orders_sent(self):
        names = {str(client_id_of(c)): c for c in ("c-1", "c-2", "c-3")}
        return [" ".join(names.get(w, w) for w in s.split()) for s in self.venue.posted]

    def fill(self, client_id, fraction, price):
        self.venue.fill(client_id_of(client_id), fraction, price)

    def cancel_at_venue(self, client_id):
        self.venue.by_cid(client_id_of(client_id))["status"] = "Canceled"


class TestDydxContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return DydxHarness

    def test_secrets_are_not_serialisable(self, h):
        assert h.adapter.rest.auth is None, "the indexer is public; the wallet stays in the OrderNode"


def harness():
    h = DydxHarness()
    h.adapter.connect()
    return h


class TestDydx:
    def test_the_order_handed_to_the_node(self):
        h = harness()
        h.adapter._clock_ns = lambda: 1_765_470_000 * 10**9
        h.adapter.place(h.request("c-1", -0.5, limit_price=51000.0))
        drain_all(h.adapter)
        assert h.venue.posted == [f"{client_id_of('c-1')} BTC-USD SELL 0.5"]
        order = h.adapter._orders["c-1"]
        assert order.order_flags == 64 and order.good_til_block_time == 1_765_470_000 + 28 * 86_400
        assert 0 <= order.client_id < 2**32

    @pytest.mark.parametrize("kw,match", [({"order_type": "MKT", "limit_price": None}, "no dydx counterpart"),
                                          ({"tif": "DAY"}, "GTC")])
    def test_refused_before_the_node(self, kw, match):
        h = harness()
        h.adapter.place(h.request("c-1", 1, **kw))
        (rej,) = of_type(drain_all(h.adapter), Rejected)
        assert match in rej.reason and h.venue.posted == []

    def test_without_a_node_nothing_is_sent(self):
        h = DydxHarness()
        h.adapter.node = None
        h.adapter.connect()
        h.adapter.place(h.request("c-1", 1))
        (rej,) = of_type(drain_all(h.adapter), Rejected)
        assert "OrderNode" in rej.reason

    def test_a_node_of_the_other_network_is_refused(self):
        h = DydxHarness()
        h.adapter.node.network = "mainnet"
        with pytest.raises(AdapterError, match="network"):
            h.adapter.connect()

    def test_the_address_is_required(self):
        a = DydxAdapter(make_client(transport=Script(ok({}))), environ={})
        with pytest.raises(AdapterError, match="DYDX_ADDRESS"):
            a.connect()

    def test_snapshot(self):
        snap = harness().adapter.snapshot()
        assert (snap.cash, snap.net_liquidation) == (10000.0, 12000.5)
        assert snap.positions == (("BTC-USD", 0.04, 50000.0), ("ETH-USD", -1.0, 3000.0))

    def test_cancel_goes_through_the_node(self):
        h = harness()
        h.adapter.place(h.request("c-1", 1))
        drain_all(h.adapter)
        h.adapter.cancel("c-1")
        assert h.node.cancelled == [client_id_of("c-1")]

    def test_an_order_the_indexer_does_not_show_yet_is_unconfirmed(self):
        h = harness()
        h.node.place_order = lambda order: "TXHASH"            # broadcast, never indexed
        h.adapter.place(h.request("c-1", 1))
        (rej,) = of_type(drain_all(h.adapter), Rejected)
        assert "UNCONFIRMED" in rej.reason

    def test_fills_and_full_sync(self):
        h = DydxHarness(since=0)
        h.adapter.connect()
        h.adapter.place(h.request("twa-1", 0.1))
        drain_all(h.adapter)
        h.fill("twa-1", 1.0, 50100.0)
        (e,) = of_type(drain_all(h.adapter), Execution)
        assert (e.quantity, e.price, e.commission) == (pytest.approx(0.1), 50100.0, 0.25)
        assert [x.exec_id for x in h.adapter.snapshot(full_sync=True).executions] == [e.exec_id]

    def test_parse_order_reads_both_casings(self):
        o = {"id": "x", "client_id": "1", "ticker": "BTC-USD", "side": "BUY", "size": "2", "status": "Open",
             "total_filled": "1", "updated_at": "2026-12-11T14:30:00Z"}
        v = parse_order(o, "c")
        assert (v.status, v.filled, v.quantity) == ("partial", 1.0, 2.0)
        for bad in ({**o, "status": "Teleported"}, {**o, "id": ""}, {**o, "size": "?"}):
            with pytest.raises(DydxFormatError):
                parse_order(bad, "c")

    def test_the_mainnet_indexer_needs_both_keys(self):
        a = DydxAdapter(make_client(base_url=LIVE_URL, transport=Script(ok({}))), address=ADDRESS, live=True, environ={})
        with pytest.raises(AdapterError, match="production endpoint"):
            a.connect()

    def test_connect_says_experimental(self):
        h = DydxHarness()
        h.adapter.connect()
        assert any("not validated" in n.message for n in of_type(h.adapter.drain(), Notice))

    def test_ack_has_the_indexer_id(self):
        h = harness()
        h.adapter.place(h.request("c-1", 1))
        (ack,) = of_type(drain_all(h.adapter), Ack)
        assert ack.broker_id == "id-0"
