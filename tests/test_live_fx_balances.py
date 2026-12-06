"""Forex positions read from the cash balances, the forex guard and the orders journal
(spec/07 § 7.4-7.5), against a fake IB paper account that behaves as the one of 1-3 Dec. 2026:
an IDEALPRO trade fills when sent and shows only in the cash balance of each currency (no
``CASH`` position), the gateway restarts every night (its executions and completed orders are
gone), and at the next connection it replays the statuses of the orders done since."""

from __future__ import annotations

import json
import types

import pytest

from tradewind.live.daily import DailyRunner, IBPaperAccount, MetaPortfolio, Sleeve
from tradewind.live.daily.aggregate import ProposedOrder
from tradewind.live.daily.books import SleeveBook
from tradewind.live.daily.orders_journal import OrdersJournal
from tradewind.live.daily.session import check_day
from tradewind.live.ibkr import IBAdapter

ns = types.SimpleNamespace

#: USD per unit of each currency (fixed over the three sessions)
USD_PER = {"USD": 1.0, "EUR": 1.16, "AUD": 0.66, "CHF": 1.25, "NOK": 0.10, "PLN": 0.27}
#: the forex targets of 1-3 Dec. (books' units)
TARGET = {"AUDUSD": 24_506.0, "CHFUSD": -31_813.0, "NOKUSD": 62_631.0, "PLNUSD": -26_105.0}
DAYS = ["2026-12-01", "2026-12-02", "2026-12-03"]


class _Event:
    def __init__(self):
        self.handlers = []

    def connect(self, h):
        self.handlers.append(h)

    def emit(self, *args):
        for h in list(self.handlers):
            h(*args)


class _Broker:
    """The paper account behind the gateway: balances by currency, the orders, and what the
    gateway still remembers since its last restart."""

    def __init__(self, base="EUR", capital=1_000_000.0):
        self.base = base
        self.balances = {base: capital}
        self.stocks: dict[str, float] = {}
        self.next_id = 370
        self.exec_seq = 0
        self.done: list = []              # done trades the gateway remembers (cleared at restart)
        self.fills: list = []             # executions of the gateway's day (cleared at restart)
        self.replay: list = []            # statuses replayed at the next connection
        self.cancel_stocks: dict[str, str] = {}   # stock -> the text IB gives when it cancels it
        self.placed: list = []
        self.reject_cash = ""                     # a text: IDEALPRO rejects every forex order with it

    def restart(self):
        """The gateway's nightly restart: executions and completed orders are forgotten."""
        self.fills, self.done = [], []

    def nav_base(self) -> float:
        usd = sum(q * USD_PER[c] for c, q in self.balances.items()) + sum(q * 100.0 for q in self.stocks.values())
        return usd / USD_PER[self.base]


class _PaperIB:
    """A stub of ib_async's ``IB`` over a ``_Broker`` (one per connection)."""

    def __init__(self, broker: _Broker, client_id_seen=None):
        self.broker = broker
        for name in ("orderStatusEvent", "execDetailsEvent", "commissionReportEvent", "errorEvent",
                     "disconnectedEvent"):
            setattr(self, name, _Event())
        self.wrapper = ns(orderStatus=lambda *a, **kw: None)   # the library's own callback (drops unknowns)
        self.connected = False
        self.readonly = None
        self.client_id = None

    def connect(self, host, port, clientId, readonly=False, account=""):
        self.connected, self.readonly, self.client_id = True, readonly, clientId
        for st in self.broker.replay:          # IB replays the done orders' statuses at the connection
            self.wrapper.orderStatus(st["orderId"], st["status"], st["filled"], 0.0, st["avg"], 0, 0, 0.0,
                                     clientId, "", None)

    def disconnect(self):
        self.connected = False

    def isConnected(self):
        return self.connected

    def managedAccounts(self):
        return ["DU1234567"]

    def qualifyContracts(self, contract):
        return [contract]

    def openTrades(self):
        return []

    def trades(self):
        return list(self.broker.done)

    def reqCompletedOrders(self, api_only):
        return list(self.broker.done)

    def accountValues(self, account=""):
        b = self.broker
        rows = [("NetLiquidation", b.nav_base(), b.base), ("TotalCashValue", b.balances[b.base], b.base)]
        rows += [("CashBalance", q, c) for c, q in b.balances.items()]
        rows += [("ExchangeRate", USD_PER[c] / USD_PER[b.base], c) for c in USD_PER]
        return [ns(tag=t, value=str(v), currency=c) for t, v, c in rows]

    def positions(self, account=""):
        # the paper account: stocks only, never a CASH position for an IDEALPRO pair
        return [ns(contract=ns(symbol=s, currency="USD", secType="STK"), position=q, avgCost=100.0)
                for s, q in self.broker.stocks.items() if q]

    def fills(self):
        return list(self.broker.fills)

    def sleep(self, seconds):
        pass

    def placeOrder(self, contract, order):
        b = self.broker
        b.next_id += 2
        oid = b.next_id
        order.orderId, order.permId = oid, 0
        b.placed.append((contract, order))
        sign = 1.0 if order.action == "BUY" else -1.0
        q = sign * order.totalQuantity
        status = ns(status="Submitted", filled=0.0, avgFillPrice=0.0)
        trade = ns(contract=contract, order=order, orderStatus=status, log=[])
        if contract.secType == "CASH" and b.reject_cash:      # IDEALPRO refuses it before any ack
            status.status = "Cancelled"
            trade.log.append(ns(message=b.reject_cash, errorCode=201))
            self.orderStatusEvent.emit(trade)
            b.replay.append({"orderId": oid, "status": "Cancelled", "filled": 0.0, "avg": 0.0})
            return trade
        self.orderStatusEvent.emit(trade)                       # acknowledged
        if contract.secType == "CASH":                          # IDEALPRO: filled when sent
            base, quote = contract.symbol, contract.currency
            px = USD_PER[base] / USD_PER[quote]
            b.balances[base] = b.balances.get(base, 0.0) + q
            b.balances[quote] = b.balances.get(quote, 0.0) - q * px
            b.exec_seq += 1
            fill = ns(contract=contract, time=0,
                      execution=ns(orderRef=order.orderRef, execId=f"e{b.exec_seq}", side="BOT" if q > 0 else "SLD",
                                   shares=abs(q), price=px),
                      commissionReport=ns(commission=2.0))
            b.fills.append(fill)
            self.execDetailsEvent.emit(trade, fill)
            self.commissionReportEvent.emit(trade, fill, ns(commission=2.0))
            status.status, status.filled, status.avgFillPrice = "Filled", abs(q), px
            b.done.append(trade)
            b.replay.append({"orderId": oid, "status": "Filled", "filled": abs(q), "avg": px})
        elif contract.symbol in b.cancel_stocks:                # an OPG order IB will cancel at the open
            done = ns(contract=contract, order=order, orderStatus=ns(status="Cancelled", filled=0.0, avgFillPrice=0.0),
                      log=[ns(message=b.cancel_stocks[contract.symbol], errorCode=202)])
            b.done.append(done)
            b.replay.append({"orderId": oid, "status": "Cancelled", "filled": 0.0, "avg": 0.0})
        return trade


def _ibm():
    return ns(Order=lambda **kw: ns(**kw),
              Stock=lambda s, e, c: ns(symbol=s, exchange=e, currency=c, secType="STK"),
              Forex=lambda pair, exchange: ns(symbol=pair[:3], currency=pair[3:], exchange=exchange, secType="CASH"))


def _account(broker, journal, send=True):
    adapter = IBAdapter("127.0.0.1", 4002, 951, ib=_PaperIB(broker), ib_module=_ibm(), readonly=not send)
    return IBPaperAccount(port=4002, adapter=adapter, send=send, ack_wait=2.0, journal=journal)


def _books(target, day):
    close = {s: USD_PER[s[:3]] for s in target if s.endswith("USD") and s[:3] in USD_PER}
    close.update({s: 100.0 for s in target if s not in close})
    return SleeveBook(date=day, nav=100_000.0, positions=dict(target), target=dict(target), open=dict(close),
                      close=dict(close))


class _Fixed:
    def __init__(self, target):
        self.target = target

    def books(self, as_of=None, last_n=2):
        return {"fx": {d: _books(self.target, d) for d in DAYS if as_of is None or d <= as_of}}


def _meta(**kw):
    # the capital of the sleeve is its book's NAV: the units are 1, the target is the book's
    return MetaPortfolio([Sleeve("fx", 1.0)], capital=100_000.0, capital_currency="USD", lot=1.0, **kw)


def _session(broker, run_dir, day, target, journal, **meta):
    """One evening: the gateway restarted since the last one, a new connection, the day run and sent."""
    account = _account(broker, journal)
    try:
        runner = DailyRunner(_meta(**meta), _Fixed(target), account, str(run_dir), today=day, log=lambda *a: None)
        return runner.run_day(day, send=True)
    finally:
        account.close()


# -- 1. the scenario of 1-3 Dec.: three sessions, a stable target ----------------------------------------
def test_three_sessions_with_a_stable_forex_target_send_it_once(tmp_path):
    broker = _Broker()
    journal = str(tmp_path / "run" / "ib_orders.jsonl")
    sent_per_day = []
    for day in DAYS:
        before = len(broker.placed)
        report = _session(broker, tmp_path / "run", day, TARGET, journal)
        sent_per_day.append(len(broker.placed) - before)
        broker.restart()
        if day == DAYS[0]:
            assert {r["symbol"] for r in report.sent} == set(TARGET)
            assert all(r["status"] == "filled" for r in report.sent)
    # one execution per pair on the first evening, then nothing: no second layer
    assert sent_per_day == [4, 0, 0]
    for sym, q in TARGET.items():
        assert broker.balances[sym[:3]] == pytest.approx(q, abs=2.0)
    # the account read the balances as the positions: the reconciliation finds what was sent
    state = json.loads((tmp_path / "run" / "state.json").read_text())
    held = state["days"][DAYS[-1]]["held"]
    assert held == pytest.approx(TARGET, abs=2.0)
    assert any("AUDUSD (AUD cash balance)" in w for w in report.warnings)
    # the executions were journalled while sending
    recs = OrdersJournal(journal).of_kind("exec")
    assert sorted(r["symbol"] for r in recs) == sorted(TARGET)


def test_the_old_reading_would_have_piled_up_three_layers(tmp_path):
    """The defect itself, kept as a regression check: a reading from the positions alone (no
    CASH position at IB) sees 0 every evening."""
    broker = _Broker()
    account = _account(broker, None, send=False)
    raw = account.adapter.snapshot(full_sync=True)
    assert not [p for p in raw.positions if "." in p[0]]
    broker.balances["AUD"] = 73_153.0                       # three layers of 24 506 (less the rounding)
    snap = account.snapshot({"AUDUSD": 0.66})
    assert snap.positions["AUDUSD"] == pytest.approx(73_153.0)  # read now, so the next order sells the excess


def test_an_inverted_pair_is_read_in_the_foreign_currency_and_unpriced_balances_are_left_out():
    broker = _Broker()
    broker.balances.update({"CHF": -95_423.0, "NOK": 188_073.0, "PLN": -78_355.0, "USD": 12_345.0})
    account = _account(broker, None, send=False)
    snap = account.snapshot({"CHFUSD": 1.25, "NOKUSD": 0.1})
    assert snap.positions == pytest.approx({"CHFUSD": -95_423.0, "NOKUSD": 188_073.0})
    assert any("PLN -78,355.00 held, no book prices PLNUSD" in n for n in account.notes)
    assert "USDUSD" not in snap.positions and "EURUSD" not in snap.positions


def test_a_cash_position_ib_reports_wins_over_the_balance():
    broker = _Broker()
    broker.balances["AUD"] = 30_000.0
    account = _account(broker, None, send=False)
    account.adapter.ib.positions = lambda account="": [
        ns(contract=ns(symbol="AUD", currency="USD", secType="CASH"), position=29_000.0, avgCost=0.66)]
    snap = account.snapshot({"AUDUSD": 0.66})
    assert snap.positions == {"AUDUSD": 29_000.0}


# -- 2. the base currency's pair on an account in that currency --------------------------------------------
def test_eurusd_on_an_eur_account_is_read_from_the_orders_journal(tmp_path):
    broker = _Broker(base="EUR")
    run = tmp_path / "run"
    journal = str(run / "ib_orders.jsonl")
    target = {"EURUSD": 20_272.0, "AUDUSD": 24_506.0}
    # day 1: the journal knows nothing of EURUSD -> refused, AUDUSD sent all the same
    report = _session(broker, run, DAYS[0], target, journal)
    status = {r["symbol"]: r for r in report.sent}
    assert status["EURUSD"]["status"] == "refused"
    assert status["EURUSD"]["reason"].startswith("fx_position_unreadable")
    assert "base currency pair" in status["EURUSD"]["reason"] and status["AUDUSD"]["status"] == "filled"
    alerts = check_day(report.row, report.sent, _alerts())
    assert [a.code for a in alerts if a.code in ("fx_position_unreadable", "orders_rejected")] == [
        "fx_position_unreadable"]
    assert broker.balances["EUR"] == 1_000_000.0           # nothing bought
    broker.restart()
    # the operator checked the account: no EURUSD holding of the runner's -> one opening line
    with open(journal, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "opening", "symbol": "EURUSD", "quantity": 0.0}) + "\n")
    report = _session(broker, run, DAYS[1], target, journal)
    assert [r["symbol"] for r in report.sent] == ["EURUSD"] and report.sent[0]["status"] == "filled"
    assert broker.balances["EUR"] == pytest.approx(1_020_272.0)
    broker.restart()
    # day 3: the EUR balance holds the capital and the pair; the journal gives the pair alone
    before = len(broker.placed)
    report = _session(broker, run, DAYS[2], target, journal)
    assert len(broker.placed) == before and report.sent == []
    held = json.loads((run / "state.json").read_text())["days"][DAYS[2]]["held"]
    assert held["EURUSD"] == pytest.approx(20_272.0) and held["AUDUSD"] == pytest.approx(24_506.0)


def test_a_base_pair_order_with_no_known_outcome_blocks_the_next_one(tmp_path):
    j = OrdersJournal(str(tmp_path / "ib_orders.jsonl"))
    j.append({"kind": "opening", "symbol": "EURUSD", "quantity": 0.0})
    j.append({"kind": "sent", "id": "twd-20261201-0001", "symbol": "EURUSD", "ib_symbol": "EUR.USD",
              "ib_order_id": 0, "ib_quantity": 20_272.0, "quantity": 20_272.0, "price": 1.16})
    view = j.fx_position("EURUSD")
    assert view.known and view.unresolved == ["twd-20261201-0001"] and view.quantity == 0.0
    # IB reports it done and filled (a status replayed at the connection): resolved
    j.append({"kind": "done", "id": "twd-20261201-0001", "symbol": "EURUSD", "status": "Filled",
              "filled": 20_272.0, "avg_price": 1.16, "ib_quantity": 20_272.0})
    view = OrdersJournal(str(tmp_path / "ib_orders.jsonl")).fx_position("EURUSD")
    assert view.unresolved == [] and view.quantity == pytest.approx(20_272.0)


# -- 3. the guard -----------------------------------------------------------------------------------------
def _alerts():
    from tradewind.live.daily.session import AlertConfig

    return AlertConfig()


def test_the_guard_refuses_a_forex_order_whose_position_reads_zero_and_sends_the_rest():
    broker = _Broker(base="USD")
    broker.balances["AUD"] = 24_506.0                       # held, but the reading missed it
    account = _account(broker, None)
    account.snapshot({"SPY": 100.0, "CHFUSD": 1.25})        # a reading that did not price AUDUSD
    out = account.place([ProposedOrder("AUDUSD", 24_506.0, 0.66, 0.0, 24_506.0, 24_506.0),
                         ProposedOrder("CHFUSD", -1_000.0, 1.25, 0.0, -1_000.0, -1_000.0),
                         ProposedOrder("SPY", 5.0, 100.0, 0.0, 5.0, 5.0)], "2026-12-07")
    status = {r["symbol"]: r for r in out}
    assert status["AUDUSD"]["status"] == "refused"
    assert "holds +24,506.00 AUD but the position read for AUDUSD is 0" in status["AUDUSD"]["reason"]
    assert status["CHFUSD"]["status"] == "filled" and status["SPY"]["status"] == "acknowledged"
    assert [c.symbol for c, _o in broker.placed] == ["USD", "SPY"]      # USD.CHF and SPY, no AUD.USD
    assert broker.balances["AUD"] == 24_506.0
    alerts = check_day({}, out, _alerts())
    assert [a.code for a in alerts] == ["fx_position_unreadable"]
    assert "AUDUSD +24506" in alerts[0].message


# -- 4. the orders done since the last session ----------------------------------------------------------------
def test_an_unfilled_order_is_journalled_with_ibs_reason_at_the_next_start(tmp_path):
    broker = _Broker(base="USD")
    broker.cancel_stocks["C"] = "Order Canceled - reason: not allowed at the auction"
    journal = str(tmp_path / "ib_orders.jsonl")
    account = _account(broker, journal)
    account.snapshot({"C": 100.0})
    account.place([ProposedOrder("C", -5.0, 100.0, 0.0, -5.0, -5.0)], "2026-12-03")
    account.close()
    # the next session, before the gateway's restart: IB still lists the completed order
    account = _account(broker, journal, send=False)
    done = OrdersJournal(journal).of_kind("done")
    assert len(done) == 1 and done[0]["id"] == "twd-20261203-0001" and done[0]["status"] == "Cancelled"
    assert done[0]["reason"] == "Order Canceled - reason: not allowed at the auction (code 202)"
    assert done[0]["ib_order_id"] == 372 and done[0]["symbol"] == "C"
    note = [n for n in account.notes if n.startswith("unfilled: ")]
    assert len(note) == 1 and "C -5 Cancelled" in note[0] and "not allowed at the auction" in note[0]
    account.close()
    # a later start does not journal it again
    _account(broker, journal, send=False).close()
    assert len(OrdersJournal(journal).of_kind("done")) == 1


def test_after_the_nightly_restart_the_replayed_status_is_journalled_without_a_reason(tmp_path):
    broker = _Broker(base="USD")
    broker.cancel_stocks["CVX"] = "whatever IB said"
    journal = str(tmp_path / "ib_orders.jsonl")
    account = _account(broker, journal)
    account.snapshot({"CVX": 100.0})
    account.place([ProposedOrder("CVX", 3.0, 100.0, 0.0, 3.0, 3.0)], "2026-12-03")
    account.close()
    broker.restart()                                        # the completed orders are gone
    account = _account(broker, journal, send=False)
    done = OrdersJournal(journal).of_kind("done")
    assert len(done) == 1 and done[0]["status"] == "Cancelled" and done[0]["filled"] == 0.0
    assert done[0]["reason"] == "not given by IB" and done[0]["source"] == "status replayed at the connection"
    assert any(n.startswith("unfilled: twd-20261203-0001 CVX +3 Cancelled") for n in account.notes)


def test_the_session_raises_orders_unfilled_from_the_accounts_note(tmp_path):
    broker = _Broker(base="USD")
    broker.cancel_stocks["T"] = "no reason"
    run = tmp_path / "run"
    journal = str(run / "ib_orders.jsonl")
    target = {"T": 50.0}
    _session(broker, run, DAYS[0], target, journal)
    broker.restart()
    report = _session(broker, run, DAYS[1], target, journal)
    assert any(w.startswith("unfilled: twd-20261201-0001 T +50 Cancelled") for w in report.warnings)


# -- 5. the journal's file: a last line without its line feed, an unreadable line ------------------------------
def test_a_last_line_without_its_line_feed_is_read_and_the_next_record_starts_a_new_line(tmp_path):
    path = tmp_path / "ib_orders.jsonl"
    path.write_text('{"kind": "opening", "symbol": "EURUSD", "quantity": 20272}')   # typed by hand, no \n
    j = OrdersJournal(str(path))
    assert j.corrupt == [] and j.fx_position("EURUSD").quantity == 20_272.0
    j.append({"kind": "opening", "symbol": "EURUSD", "quantity": 1.0})
    lines = path.read_text().splitlines()
    assert len(lines) == 2 and all(json.loads(x)["kind"] == "opening" for x in lines)
    assert OrdersJournal(str(path)).fx_position("EURUSD").quantity == 20_273.0


def test_a_truncated_line_is_isolated_alerted_and_refuses_the_pair_until_a_reset(tmp_path):
    from tradewind.live.daily.session import Alert  # noqa: F401 - the alert is raised by the session's mapping

    path = tmp_path / "ib_orders.jsonl"
    path.write_text('{"kind": "opening", "symbol": "EURUSD", "quantity": 0}\n'
                    '{"kind": "exec", "id": "twd-20261201-0001", "symbol": "EURUSD", "quan')   # a torn write
    broker = _Broker(base="EUR")
    account = _account(broker, str(path))                   # the session starts: no exception
    note = [n for n in account.notes if n.startswith("journal_corrupt: ")]
    assert len(note) == 1 and "line 2" in note[0] and "EURUSD cannot be read" in note[0]
    out = account.place([ProposedOrder("EURUSD", 20_272.0, 1.16, 0.0, 20_272.0, 20_272.0),
                         ProposedOrder("AUDUSD", 1_000.0, 0.66, 0.0, 1_000.0, 1_000.0)], "2026-12-07")
    status = {r["symbol"]: r for r in out}
    assert status["EURUSD"]["status"] == "refused" and "unreadable line(s) 2" in status["EURUSD"]["reason"]
    assert status["AUDUSD"]["status"] == "filled"           # the other pair is sent
    # the appends after the torn line start on their own line: the torn one stays line 2, isolated
    j = OrdersJournal(str(path))
    assert [c["line"] for c in j.corrupt] == [2] and len(j.of_kind("sent")) == 1
    # the operator checks the account and writes a reset: the pair is read again
    j.append({"kind": "reset", "symbol": "EURUSD", "quantity": 0.0})
    view = OrdersJournal(str(path)).fx_position("EURUSD")
    assert view.corrupt == [] and view.known and view.quantity == 0.0
    # the session turns the note into the alert orders_journal_corrupt
    run = tmp_path / "run"
    bad = run / "ib_orders.jsonl"
    run.mkdir()
    bad.write_text('{"kind": "opening", "symbol": "EURUSD", "quantity": 0}\nnot json\n')
    report = _session(_Broker(base="EUR"), run, DAYS[0], {"EURUSD": 1_000.0}, str(bad))
    assert any(w.startswith("journal_corrupt: ") and "line 2" in w for w in report.warnings)
    assert report.sent[0]["status"] == "refused"


# -- 6. dust: interest or fees of a few units never make an order ---------------------------------------------
def test_a_currency_balance_under_the_dust_threshold_is_no_position_and_makes_no_order(tmp_path):
    broker = _Broker(base="USD")
    broker.balances.update({"AUD": 3.5, "CHF": -2.0})      # interest, fees
    account = _account(broker, None, send=False)
    snap = account.snapshot({"AUDUSD": 0.66, "CHFUSD": 1.25})
    assert "AUDUSD" not in snap.positions and "CHFUSD" not in snap.positions
    assert account.fx_unreadable("AUDUSD") == "" and any("dust" in n for n in account.notes)
    # a session whose books hold no AUD: no order to close 3.5 AUD
    before = len(broker.placed)
    report = _session(broker, tmp_path / "run", DAYS[0], {"AUDUSD": 0.0, "CHFUSD": 0.0}, None)
    assert len(broker.placed) == before and report.sent == []
    # the threshold follows min_order_notional when it is larger: 400 AUD = 264 USD is dust under 500
    broker.balances["AUD"] = 400.0
    report = _session(broker, tmp_path / "run2", DAYS[0], {"AUDUSD": 0.0}, None, min_order_notional=500.0)
    assert len(broker.placed) == before
    report = _session(broker, tmp_path / "run3", DAYS[0], {"AUDUSD": 0.0}, None)    # 264 USD > 100: closed
    assert [r["symbol"] for r in report.sent] == ["AUDUSD"] and broker.balances["AUD"] == pytest.approx(0.0)


# -- 7. a rejected order on the base pair; the operator's reset ----------------------------------------------
def test_a_rejected_eurusd_order_is_done_in_the_journal_and_does_not_block_the_pair(tmp_path):
    broker = _Broker(base="EUR")
    broker.reject_cash = "Order rejected - reason: IDEALPRO size"
    path = tmp_path / "ib_orders.jsonl"
    path.write_text('{"kind": "opening", "symbol": "EURUSD", "quantity": 0}\n')
    account = _account(broker, str(path))
    account.snapshot({"EURUSD": 1.16})
    out = account.place([ProposedOrder("EURUSD", 20_272.0, 1.16, 0.0, 20_272.0, 20_272.0)], "2026-12-07")
    assert out[0]["status"] == "rejected"
    done = OrdersJournal(str(path)).of_kind("done")
    assert len(done) == 1 and done[0]["status"] == "Rejected" and "IDEALPRO size" in done[0]["reason"]
    view = OrdersJournal(str(path)).fx_position("EURUSD")
    assert view.unresolved == [] and view.quantity == 0.0
    broker.reject_cash = ""
    account = _account(broker, str(path))
    account.snapshot({"EURUSD": 1.16})
    assert account.fx_unreadable("EURUSD") == ""            # not blocked: sent again, filled
    out = account.place([ProposedOrder("EURUSD", 20_272.0, 1.16, 0.0, 20_272.0, 20_272.0)], "2026-12-08")
    assert out[0]["status"] == "filled"
    assert OrdersJournal(str(path)).fx_position("EURUSD").quantity == pytest.approx(20_272.0)


def test_a_reset_line_sets_the_position_and_clears_what_came_before(tmp_path):
    j = OrdersJournal(str(tmp_path / "ib_orders.jsonl"))
    j.append({"kind": "opening", "symbol": "EURUSD", "quantity": 0.0})
    j.append({"kind": "sent", "id": "twd-20261201-0008", "symbol": "EURUSD", "ib_symbol": "EUR.USD",
              "ib_order_id": 0, "ib_quantity": 20_272.0, "quantity": 20_272.0, "price": 1.16})
    assert OrdersJournal(j.path).fx_position("EURUSD").unresolved == ["twd-20261201-0008"]
    # the operator checked the account: the runner holds three layers
    j.append({"kind": "reset", "symbol": "EURUSD", "quantity": 60_816.0})
    view = OrdersJournal(j.path).fx_position("EURUSD")
    assert view.known and view.unresolved == [] and view.quantity == 60_816.0
    # what comes after the reset counts again
    j.append({"kind": "exec", "id": "twd-20261208-0001", "exec_id": "x1", "symbol": "EURUSD", "ib_symbol": "EUR.USD",
              "ib_quantity": -40_544.0, "ib_price": 1.16, "quantity": -40_544.0, "price": 1.16})
    assert OrdersJournal(j.path).fx_position("EURUSD").quantity == pytest.approx(20_272.0)
