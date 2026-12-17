"""The daily run on Alpaca paper (AlpacaAccount, ``--broker alpaca``), on the in-memory venue of
``test_live_alpaca``: no network, no key."""

from __future__ import annotations

import json

import pytest
from test_live_alpaca import KEY, SECRET, AlpacaHarness

from tradewind.live.adapter import AdapterError
from tradewind.live.alpaca import AlpacaAdapter, make_client
from tradewind.live.daily.__main__ import make_account, parser
from tradewind.live.daily.aggregate import ProposedOrder
from tradewind.live.daily.alpaca_account import AlpacaAccount
from tradewind.live.rest import SecretSet


def order(symbol, quantity, price=100.0):
    return ProposedOrder(symbol, quantity, price, 0.0, quantity, quantity)


def account(send=True, **kw):
    h = AlpacaHarness()
    return h, AlpacaAccount(send=send, adapter=h.adapter, **kw)


class TestAccount:
    def test_snapshot_in_book_names(self):
        _h, acc = account(crypto=["BTC"])
        snap = acc.snapshot({"AAPL": 120.0, "TSLA": 210.0, "BTC": 62000.0})
        assert snap.positions == {"AAPL": 5.0, "TSLA": -3.0, "BTC": 0.5}
        assert snap.cash == 122086.5 and snap.nav == 123346.11 and snap.currency == "USD"

    def test_orders_sells_first_whole_shares_market_on_open(self):
        h, acc = account()
        rows = acc.place([order("AAPL", 10), order("TSLA", -4)], "2026-12-10")
        assert [r["status"] for r in rows] == ["sent", "sent"]
        sent = [json.loads(b) for b in h.orders_sent()]
        assert [(s["symbol"], s["side"]) for s in sent] == [("TSLA", "sell"), ("AAPL", "buy")]
        assert all(s["type"] == "market" and s["time_in_force"] == "opg" for s in sent)
        assert sent[0]["client_order_id"] == "twa-20261210-0002"

    def test_fractional_is_a_day_order_and_crypto_is_gtc(self):
        h, acc = account(crypto=["BTC"])
        acc.place([order("AAPL", 1.5), order("BTC", 0.1, 60000)], "2026-12-10")
        by = {json.loads(b)["symbol"]: json.loads(b) for b in h.orders_sent()}
        assert by["AAPL"]["time_in_force"] == "day"
        assert by["BTC/USD"]["time_in_force"] == "gtc"

    def test_guards_refuse_before_sending(self):
        h, acc = account(allowed=["AAPL"], max_order_notional=500.0)
        rows = acc.place([order("MSFT", 1), order("AAPL", 10, 100.0), order("AAPL", 1, 100.0)], "2026-12-10")
        assert [r["status"] for r in rows] == ["refused", "refused", "sent"]
        assert len(h.orders_sent()) == 1

    def test_broker_refusal_is_rejected_not_an_exception(self):
        h, acc = account()
        h.reject_next("insufficient buying power")
        rows = acc.place([order("AAPL", 10)], "2026-12-10")
        assert rows[0]["status"] == "rejected" and "insufficient buying power" in rows[0]["reason"]

    def test_propose_mode_never_posts(self):
        h, acc = account(send=False)
        with pytest.raises(AdapterError):
            acc.place([order("AAPL", 1)], "2026-12-10")
        acc.snapshot({})
        assert h.orders_sent() == []

    def test_settle_lists_our_fills_in_book_names(self):
        h, acc = account()
        acc.place([order("AAPL", 10)], "2026-12-10")
        h.fill("twa-20261210-0001", 1.0, 101.0)
        fills = acc.settle("2026-12-11", {"AAPL": 100.5}, {})
        assert [(f.symbol, f.quantity, f.price, f.reference) for f in fills] == [("AAPL", 10.0, 101.0, 100.5)]

    def test_commission_estimate(self):
        _h, acc = account(crypto=["BTC"])
        assert acc.estimated_commission(order("AAPL", 10)) == 0.0
        assert acc.estimated_commission(order("BTC", 1, 60000)) == pytest.approx(150.0)

    def test_an_armed_adapter_is_refused(self):
        h = AlpacaHarness()
        armed = AlpacaAdapter(make_client(SecretSet(key=KEY, secret=SECRET), transport=h.venue.transport),
                              live=True, environ={"TRADEWIND_ALPACA_LIVE": "1"})
        with pytest.raises(AdapterError):
            AlpacaAccount(adapter=armed)
        assert h.venue.requests == []

    def test_the_command_line_has_no_live_option(self):
        args = parser().parse_args(["--meta", "m.yaml", "--broker", "alpaca"])
        assert args.broker == "alpaca" and not any("live" in a for a in vars(args) if a.startswith("alpaca"))
        with pytest.raises(SystemExit):
            parser().parse_args(["--meta", "m.yaml", "--broker", "alpaca", "--alpaca-live"])

    def test_make_account_reads_the_key_from_the_environment_only(self, monkeypatch, tmp_path):
        monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)
        monkeypatch.delenv("ALPACA_API_SECRET_KEY", raising=False)
        args = parser().parse_args(["--meta", "m.yaml", "--broker", "alpaca"])
        with pytest.raises(AdapterError) as err:
            make_account(args, str(tmp_path), False)
        assert "ALPACA_API_KEY_ID" in str(err.value)
