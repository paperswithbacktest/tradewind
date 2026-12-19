"""A local MCP server with one read-only tool, ``get_broker_positions`` (docs/mcp.md).

``pip install 'tradewind[mcp]'``, then ``python -m tradewind.mcp``. stdio only: no port is
opened. The MCP SDK is imported by ``build_server`` alone.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from .reader import ReadError, ReadOnly, ReadOnlyViolation, Settings, mask, read_ibkr

TOOL = "get_broker_positions"


def _read_from_env() -> dict:
    return read_ibkr(Settings.from_env())


def _quiet_broker_logs() -> None:
    """ib_async logs positions and account values with the account id: none of it goes out."""
    for name in ("ib_async", "eventkit"):
        logger = logging.getLogger(name)
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False


def build_server(read: Callable[[], dict] | None = None):
    """The ``MCPServer``. ``read`` returns one reading (default: IBKR paper, from the environment)."""
    try:
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise ImportError("tradewind.mcp needs the MCP SDK (Python 3.11+): "
                          "pip install 'tradewind[mcp]'") from exc
    from .. import __version__

    read = read or _read_from_env
    lock = threading.Lock()                     # two readings at once would share a client id
    _quiet_broker_logs()
    server = MCPServer("tradewind", version=__version__, log_level="WARNING",
                       instructions="Reads an Interactive Brokers paper account. It cannot place, "
                                    "change or cancel orders.")

    @server.tool(name=TOOL, annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                                        open_world_hint=True))
    def get_broker_positions() -> dict[str, Any]:
        """Positions, cash and net liquidation value of the configured paper account, read now.
        Read-only. Amounts are in the account currency; a position's average cost is in its own."""
        try:
            with lock:
                reading = read()
        except ReadError as exc:
            raise ToolError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - its text may name the account
            raise ToolError(f"read_failed: the account could not be read ({type(exc).__name__})") from None
        reading["source"]["tradewind_version"] = __version__
        return reading

    return server


__all__ = ["TOOL", "ReadError", "ReadOnly", "ReadOnlyViolation", "Settings", "build_server", "mask",
           "read_ibkr"]
