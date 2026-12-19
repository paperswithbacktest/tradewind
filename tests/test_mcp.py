"""The read-only MCP server (docs/mcp.md): a stand-in ``IB``, no broker and no gateway."""

from __future__ import annotations

import json
import logging
import socket
import subprocess
import sys
import threading
import types

import pytest

from tradewind.live import FakeIB, FakeMarket, IBAdapter, ibkr
from tradewind.mcp import (
    ReadError,
    ReadOnly,
    ReadOnlyViolation,
    Settings,
    build_server,
    mask,
    read_ibkr,
    reader,
)

V = types.SimpleNamespace
ACCOUNT = "DU1234567"
ORDER_NAMES = ("placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions", "client", "wrapper",
               "whatIfOrder", "bracketOrder", "oneCancelsAll")


class _Event:
    def __init__(self):
        self.handlers = []

    def connect(self, handler):
        self.handlers.append(handler)

    def emit(self, *args):
        for handler in self.handlers:
            handler(*args)


class StubIB:
    """ib_async's ``IB``, order methods included: each one records that it was reached."""

    def __init__(self, accounts=(ACCOUNT,), fail=None, late=None, values=None):
        for name in ("orderStatusEvent", "execDetailsEvent", "commissionReportEvent", "errorEvent",
                     "disconnectedEvent", "requestTimeoutEvent"):
            setattr(self, name, _Event())
        self.accounts, self.fail, self.late = list(accounts), fail, late
        self.values = values
        self.connected = False
        self.connections, self.sent = [], []

    def connect(self, host, port, clientId, readonly=False, account="", timeout=4):
        self.connections.append(V(host=host, port=port, clientId=clientId, readonly=readonly,
                                  timeout=timeout))
        if self.fail:
            raise self.fail
        self.connected = True
        if self.late:
            self.requestTimeoutEvent.emit(V(name=self.late))

    def disconnect(self):
        self.connected = False

    def isConnected(self):
        return self.connected

    def managedAccounts(self):
        return self.accounts

    def reqPositions(self):
        return self.positions()

    def accountValues(self, account=""):
        if self.values is not None:
            return self.values
        rows = [("NetLiquidation", "100000", "EUR"), ("TotalCashValue", "25000", "EUR"),
                ("$LEDGER-CashBalance", "20000", "EUR"), ("$LEDGER-CashBalance", "5400", "USD"),
                ("$LEDGER-ExchangeRate", "0.92", "USD"), ("$LEDGER-CashBalance", "24968", "BASE")]
        return [V(tag=t, value=v, currency=c) for t, v, c in rows]

    def positions(self, account=""):
        def contract(symbol, sec, currency):
            return V(symbol=symbol, secType=sec, currency=currency)

        return [V(contract=contract("SPY", "STK", "USD"), position=10.0, avgCost=500.0),
                V(contract=contract("EUR", "CASH", "USD"), position=-3.0, avgCost=1.1),
                V(contract=contract("GONE", "STK", "USD"), position=0.0, avgCost=1.0)]

    def placeOrder(self, contract, order):
        self.sent.append(order)

    def cancelOrder(self, order):
        self.sent.append(order)

    def reqGlobalCancel(self):
        self.sent.append("all")


def read(stub, **settings):
    return read_ibkr(Settings(**settings), ib=stub, ib_module=V())


def test_a_reading():
    stub = StubIB()
    out = read(stub)
    assert out["source"] == {"broker": "ibkr", "environment": "paper", "port": 4002, "account": "DU…4567"}
    assert (out["account_currency"], out["nav"], out["cash"]) == ("EUR", 100000.0, 25000.0)
    assert out["cash_by_currency"] == {"EUR": 20000.0, "USD": 5400.0}
    assert out["positions"] == [
        {"symbol": "EUR.USD", "quantity": -3.0, "average_cost": 1.1, "currency": "USD", "security_type": "CASH"},
        {"symbol": "SPY", "quantity": 10.0, "average_cost": 500.0, "currency": "USD", "security_type": "STK"}]
    assert out["as_of"].endswith("+00:00")
    (conn,) = stub.connections
    assert (conn.host, conn.port, conn.clientId, conn.readonly, conn.timeout) == ("127.0.0.1", 4002, 973, True, 10.0)
    assert conn.clientId not in (0, 31, 957)
    assert not stub.connected and not stub.sent
    assert ACCOUNT not in json.dumps(out, ensure_ascii=False)


@pytest.mark.parametrize("name", ORDER_NAMES)
def test_the_gateway_proxy_lets_no_order_method_through(name):
    proxy = ReadOnly(StubIB(), reader.IB_READS)
    with pytest.raises(ReadOnlyViolation):
        getattr(proxy, name)
    with pytest.raises(ReadOnlyViolation):
        setattr(proxy, name, None)


@pytest.mark.parametrize("name", ("place", "cancel", "ib", "_get_contract", "contract", "idle", "snapshot"))
def test_the_adapter_proxy_lets_no_order_method_through(name):
    broker = ReadOnly(FakeIB(FakeMarket({}, "2026-01-05")), reader.ADAPTER_READS)
    with pytest.raises(ReadOnlyViolation):
        getattr(broker, name)
    broker.connect()
    assert not hasattr(broker.connect, "__self__")


def test_even_the_adapter_cannot_send_through_the_gateway_proxy():
    stub = StubIB()
    adapter = IBAdapter(port=4002, readonly=False, ib=ReadOnly(stub, reader.IB_READS), ib_module=V())
    with pytest.raises(ReadOnlyViolation):
        adapter.ib.placeOrder(None, None)
    stub.openTrades = lambda: [V(order=V(orderRef="x"))]
    with pytest.raises(ReadOnlyViolation):
        adapter.cancel("x")
    assert not stub.sent


def test_the_names_let_through_are_these():
    """A change to either list is a change to what the server can do: look at it."""
    assert set(reader.IB_READS) == {
        "connect", "disconnect", "isConnected", "managedAccounts", "accountValues", "positions",
        "reqPositions", "orderStatusEvent", "execDetailsEvent", "commissionReportEvent", "errorEvent",
        "disconnectedEvent", "requestTimeoutEvent"}
    assert set(reader.ADAPTER_READS) == {"connect", "disconnect", "account_values", "account",
                                         "base_currency", "base_detected", "nav_base", "balances"}
    assert ibkr.IBAdapter is reader.IBAdapter


@pytest.mark.parametrize("settings", [{"port": 4001}, {"port": 7496}, {"port": 5000},
                                      {"account": "U7654321"}])
def test_production_is_refused_before_connecting(settings):
    stub = StubIB()
    with pytest.raises(ReadError) as err:
        read(stub, **settings)
    assert err.value.code == "account_not_paper" and not stub.connections
    assert "U7654321" not in str(err.value)


@pytest.mark.parametrize("settings", [{"host": "10.0.0.2"}, {"client_id": 0}, {"client_id": 31},
                                      {"client_id": 957}, {"timeout": 0}, {"timeout": 600}])
def test_bad_settings_are_refused_before_connecting(settings):
    stub = StubIB()
    with pytest.raises(ReadError) as err:
        read(stub, **settings)
    assert err.value.code == "bad_config" and not stub.connections


@pytest.mark.parametrize(("stub", "settings", "code"), [
    (StubIB(accounts=("U7654321",)), {}, "account_not_paper"),
    (StubIB(accounts=("DU1111111", "DU2222222")), {}, "account_ambiguous"),
    (StubIB(), {"account": "DU9999999"}, "account_unknown"),
    (StubIB(values=[]), {}, "account_data_unavailable"),
    (StubIB(late="positions"), {}, "read_timeout"),
    (StubIB(late="account updates"), {}, "read_timeout"),
    (StubIB(fail=ConnectionRefusedError("refused")), {}, "broker_unreachable"),
    (StubIB(fail=TimeoutError()), {}, "broker_unreachable"),
    (StubIB(fail=ValueError(f"secret {ACCOUNT}")), {}, "read_failed"),
])
def test_failures(stub, settings, code):
    with pytest.raises(ReadError) as err:
        read(stub, **settings)
    assert err.value.code == code
    text = str(err.value)
    assert not any(a in text for a in (ACCOUNT, "U7654321", "DU1111111", "DU9999999", "secret"))
    assert err.value.__cause__ is None
    assert not stub.connected and not stub.sent


def test_a_positions_request_that_times_out_is_not_an_empty_book():
    stub = StubIB()

    def silent():
        raise TimeoutError

    stub.reqPositions = silent
    with pytest.raises(ReadError, match="broker_unreachable"):
        read(stub)
    assert not stub.connected


def test_settings_from_the_environment():
    env = {"TRADEWIND_MCP_IB_PORT": "7497", "TRADEWIND_MCP_IB_CLIENT_ID": "12",
           "TRADEWIND_MCP_IB_ACCOUNT": ACCOUNT, "TRADEWIND_MCP_IB_TIMEOUT": "3"}
    s = Settings.from_env(env)
    assert (s.port, s.client_id, s.account, s.timeout) == (7497, 12, ACCOUNT, 3.0)
    assert ACCOUNT not in repr(s)
    assert Settings.from_env({}) == Settings()
    with pytest.raises(ReadError) as err:
        Settings.from_env({"TRADEWIND_MCP_IB_PORT": ACCOUNT})
    assert ACCOUNT not in str(err.value)


def test_mask():
    assert mask(ACCOUNT) == "DU…4567"
    assert mask("DU1") == "DU…" and mask("") == ""


def test_importing_tradewind_mcp_needs_neither_the_sdk_nor_ib_async():
    code = ("import sys; sys.modules['mcp'] = None; sys.modules['ib_async'] = None\n"
            "import tradewind.mcp as m\n"
            "try: m.build_server()\n"
            "except ImportError as e: print(e)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "tradewind[mcp]" in done.stdout


def call(server, *names):
    anyio = pytest.importorskip("anyio")
    from mcp.client import Client

    async def go():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            return tools, [await client.call_tool(name, {}) for name in names]

    return anyio.run(go)


def test_the_tool_over_mcp():
    pytest.importorskip("mcp")
    stub = StubIB()
    tools, (result,) = call(build_server(lambda: read(stub)), "get_broker_positions")
    assert [t.name for t in tools] == ["get_broker_positions"]
    assert tools[0].annotations.read_only_hint and not tools[0].annotations.destructive_hint
    assert not tools[0].input_schema.get("properties")
    assert not result.is_error
    out = result.structured_content
    assert out["nav"] == 100000.0 and out["source"]["account"] == "DU…4567"
    assert out["source"]["tradewind_version"]
    assert ACCOUNT not in result.model_dump_json()
    assert not stub.sent


@pytest.mark.parametrize("failure", [ReadError("broker_unreachable", "no answer"),
                                     RuntimeError(f"account {ACCOUNT}")])
def test_errors_over_mcp_and_in_the_logs_name_no_account(failure, caplog, capfd):
    pytest.importorskip("mcp")

    def fail():
        logging.getLogger("ib_async.wrapper").error("position: account=%s", ACCOUNT)
        raise failure

    with caplog.at_level(logging.DEBUG):
        _, (result,) = call(build_server(fail), "get_broker_positions")
    assert result.is_error
    assert ("broker_unreachable" in result.content[0].text) or ("read_failed" in result.content[0].text)
    output = capfd.readouterr()
    assert ACCOUNT not in result.model_dump_json() + caplog.text + output.out + output.err


def test_an_order_tool_does_not_exist():
    pytest.importorskip("mcp")
    from mcp import MCPError

    server = build_server(dict)
    try:
        _, (result,) = call(server, "place_order")
    except Exception as exc:  # noqa: BLE001 - a protocol error, maybe inside an exception group
        errors = getattr(exc, "exceptions", [exc])
        assert all(isinstance(e, MCPError) for e in errors)
    else:
        assert result.is_error


@pytest.mark.parametrize("silent", [False, True])
def test_the_real_library_against_a_dead_port(silent, monkeypatch):
    """ib_async itself, against a port of this test: one that refuses, one that never answers.
    The port is added to the paper ports for the test only; no gateway port is touched."""
    pytest.importorskip("ib_async")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    if silent:
        server.listen()
    else:
        server.close()
    monkeypatch.setattr(reader, "PAPER_PORTS", frozenset({port}))
    outcome = []

    def go():                                   # a thread without a loop, as under the server
        try:
            read_ibkr(Settings(port=port, timeout=1))
        except ReadError as exc:
            outcome.append(exc.code)

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(15)
    server.close()
    assert not thread.is_alive() and outcome == ["broker_unreachable"]
