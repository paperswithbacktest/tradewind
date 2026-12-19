"""``python -m tradewind.mcp``: serve ``get_broker_positions`` on stdio."""

from __future__ import annotations

import sys

from . import build_server


def main() -> int:
    if len(sys.argv) > 1:
        print("usage: python -m tradewind.mcp   (settings come from the environment, docs/mcp.md)",
              file=sys.stderr)
        return 2
    try:
        server = build_server()
    except ImportError as exc:
        print(exc, file=sys.stderr)
        return 1
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
