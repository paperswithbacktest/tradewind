"""Read a paper account at Interactive Brokers, and nothing else (docs/mcp.md).

No method that sends, cancels or replaces an order can be reached from here. Two
``ReadOnly`` proxies, each with an explicit list of the names it lets through, stand in front
of the library's ``IB`` object (which the adapter therefore only sees through the list) and
in front of the ``IBAdapter``. The connection also asks for IB's read-only flag, and there is
no option for anything but a paper account.

This module does not need the MCP SDK.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass

from ..live.adapter import AdapterError
from ..live.ibkr import PAPER_PORTS, PAPER_PREFIXES, IBAdapter, contract_name

#: what may be called on, or read from, the library's ``IB``
IB_READS = ("connect", "disconnect", "isConnected", "managedAccounts", "accountValues", "positions",
            "reqPositions", "orderStatusEvent", "execDetailsEvent", "commissionReportEvent",
            "errorEvent", "disconnectedEvent", "requestTimeoutEvent")
#: what may be called on, or read from, the adapter
ADAPTER_READS = ("connect", "disconnect", "account_values", "account", "base_currency",
                 "base_detected", "nav_base", "balances")

LOOPBACK = ("127.0.0.1", "localhost", "::1")
#: client ids of Tradewind's own connections (daily runner 31, price connection 957) and 0,
#: which IB binds manual TWS orders to
RESERVED_CLIENT_IDS = frozenset({0, 31, 957})
DEFAULT_PORT = 4002
DEFAULT_CLIENT_ID = 973
DEFAULT_TIMEOUT = 10.0


class ReadOnlyViolation(AdapterError, AttributeError):
    """Something outside the read list was asked of a read-only proxy."""


class ReadError(RuntimeError):
    """A reading that failed. The message is written here, never taken from the broker or
    the library: theirs can name the account."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class ReadOnly:
    """``target`` seen through a list of names; any other name, and any assignment, raises."""

    __slots__ = ("_get",)

    def __init__(self, target, allowed):
        names = frozenset(allowed)

        def get(name):
            if name not in names:
                raise ReadOnlyViolation(f"{name!r} is not available: this connection is read-only")
            value = getattr(target, name)
            if name.endswith("Event") or not callable(value):
                return value
            return lambda *args, **kwargs: value(*args, **kwargs)   # no __self__ to climb back

        object.__setattr__(self, "_get", get)

    def __getattr__(self, name):
        return self._get(name)

    def __setattr__(self, name, value):
        raise ReadOnlyViolation(f"{name!r} cannot be set: this connection is read-only")

    __delattr__ = __setattr__


@dataclass(frozen=True)
class Settings:
    """Where to read, from the environment only (docs/mcp.md)."""

    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    client_id: int = DEFAULT_CLIENT_ID
    account: str = ""
    timeout: float = DEFAULT_TIMEOUT

    def __repr__(self) -> str:
        return (f"Settings(host={self.host!r}, port={self.port}, client_id={self.client_id}, "
                f"account={mask(self.account)!r}, timeout={self.timeout})")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def number(name, default, cast):
            text = env.get(name, "").strip()
            try:
                return cast(text) if text else default
            except ValueError:
                raise ReadError("bad_config", f"{name} is not a number") from None

        return cls(host=env.get("TRADEWIND_MCP_IB_HOST", "").strip() or "127.0.0.1",
                   port=number("TRADEWIND_MCP_IB_PORT", DEFAULT_PORT, int),
                   client_id=number("TRADEWIND_MCP_IB_CLIENT_ID", DEFAULT_CLIENT_ID, int),
                   account=env.get("TRADEWIND_MCP_IB_ACCOUNT", "").strip(),
                   timeout=number("TRADEWIND_MCP_IB_TIMEOUT", DEFAULT_TIMEOUT, float))

    def check(self) -> None:
        """Refuse anything but a paper account on this machine, before a connection is tried."""
        if self.host not in LOOPBACK:
            raise ReadError("bad_config", "the host must be this machine (127.0.0.1, localhost or ::1)")
        if self.port not in PAPER_PORTS:
            raise ReadError("account_not_paper", f"the port is not a paper port {sorted(PAPER_PORTS)}: "
                                                 "live accounts are refused")
        if self.account and not self.account.startswith(PAPER_PREFIXES):
            raise ReadError("account_not_paper", "TRADEWIND_MCP_IB_ACCOUNT is not a paper account id (DU...)")
        if self.client_id in RESERVED_CLIENT_IDS or self.client_id < 0:
            raise ReadError("bad_config", "TRADEWIND_MCP_IB_CLIENT_ID must be positive and not used by "
                                          f"another connection (reserved: {sorted(RESERVED_CLIENT_IDS)})")
        if not 0 < self.timeout <= 60:
            raise ReadError("bad_config", "TRADEWIND_MCP_IB_TIMEOUT must be in (0, 60] seconds")


def mask(account: str) -> str:
    """``DU1234567`` -> ``DU…4567``; an id too short to hide anything keeps only its prefix."""
    if not account:
        return ""
    return account[:2] + "…" + (account[-4:] if len(account) >= 7 else "")


def _finite(value) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def read_ibkr(settings: Settings, *, ib=None, ib_module=None) -> dict:
    """One reading: connect, read, disconnect. ``ib`` / ``ib_module``: stubs for tests.

    Blocking, and to be called from a thread with no running event loop."""
    settings.check()
    if ib_module is None:
        try:
            import ib_async as ib_module
        except ImportError:
            raise ReadError("dependency_missing", "ib_async is not installed: pip install 'tradewind[mcp]'") from None
    loop = asyncio.new_event_loop()         # ib_async runs on the calling thread's loop
    asyncio.set_event_loop(loop)
    try:
        return _read(settings, ib, ib_module)
    except ReadError:
        raise
    except (OSError, asyncio.TimeoutError):
        raise ReadError("broker_unreachable",
                        f"no answer from TWS / IB Gateway on {settings.host}:{settings.port} within "
                        f"{settings.timeout:g} s. Is it running and logged in, with the API enabled? "
                        "Is the client id free?") from None
    except Exception as exc:  # noqa: BLE001 - its text may name the account: only the type goes out
        raise ReadError("read_failed", f"the account could not be read ({type(exc).__name__})") from None
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def _read(settings: Settings, ib, ib_module) -> dict:
    raw = ib if ib is not None else ib_module.IB()
    raw.RequestTimeout = settings.timeout
    gateway = ReadOnly(raw, IB_READS)
    adapter = IBAdapter(settings.host, settings.port, settings.client_id, account=settings.account,
                        require_paper=True, readonly=True, reconnect=False,
                        ib=_Bounded(gateway, settings.timeout), ib_module=ib_module)
    broker = ReadOnly(adapter, ADAPTER_READS)
    late: list[str] = []                        # ib_async swallows a startup request that timed out

    def timed_out(request):
        late.append(str(getattr(request, "name", "")))

    event = getattr(raw, "requestTimeoutEvent", None)
    if event is not None:
        event.connect(timed_out)
    try:
        try:
            broker.connect()
        except ReadOnlyViolation:
            raise
        except AdapterError:
            raise ReadError("account_not_paper", "the session holds an account that is not a paper "
                                                 "account (DU...): nothing was read") from None
        account = broker.account
        if not account:
            raise ReadError("account_ambiguous", "the session holds several accounts: set "
                                                 "TRADEWIND_MCP_IB_ACCOUNT")
        if account not in gateway.managedAccounts():
            raise ReadError("account_unknown", "TRADEWIND_MCP_IB_ACCOUNT is not an account of this session")
        gateway.reqPositions()                  # raises on timeout: never an empty book by silence
        if "positions" in late or "account updates" in late:
            raise ReadError("read_timeout", "TWS / IB Gateway did not send the whole account in time")
        broker.account_values()
        currency, nav = broker.base_currency, _finite(broker.nav_base)
        if not broker.base_detected or nav is None:
            raise ReadError("account_data_unavailable", "TWS / IB Gateway sent no net liquidation value")
        cash = None
        for value in gateway.accountValues(account):
            if value.tag.removeprefix("$LEDGER-") == "TotalCashValue" and value.currency == currency:
                cash = _finite(value.value)
                break
        positions = sorted(
            ({"symbol": contract_name(p.contract), "quantity": float(p.position),
              "average_cost": _finite(p.avgCost), "currency": getattr(p.contract, "currency", "") or None,
              "security_type": getattr(p.contract, "secType", "") or None}
             for p in gateway.positions(account) if p.position),
            key=lambda row: (row["symbol"], row["currency"] or ""))
        balances = {cur: v for cur, v in sorted(broker.balances.items()) if _finite(v) is not None}
        return {
            "as_of": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "source": {"broker": "ibkr", "environment": "paper", "port": settings.port,
                       "account": mask(account)},
            "account_currency": currency,
            "nav": nav,
            "cash": cash,
            "cash_by_currency": balances,
            "positions": positions,
        }
    finally:
        broker.disconnect()
        if raw.isConnected():                   # a connect refused half way
            raw.disconnect()


class _Bounded(ReadOnly):
    """The gateway as the adapter sees it, its ``connect`` given this reading's time limit."""

    __slots__ = ()

    def __init__(self, gateway: ReadOnly, timeout: float):
        def get(name):
            value = getattr(gateway, name)
            if name != "connect":
                return value
            return lambda *args, **kwargs: value(*args, timeout=timeout, **kwargs)

        object.__setattr__(self, "_get", get)
