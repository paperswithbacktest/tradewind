# Positions over MCP (read-only)

A small local [MCP](https://modelcontextprotocol.io) server with one tool,
`get_broker_positions`, so that an assistant such as Claude Code or Claude Desktop can read an
Interactive Brokers **paper** account. It cannot place, change or cancel an order.

## Install

Python 3.11 or later.

```bash
pip install 'tradewind[mcp]'
```

The extra brings the official MCP Python SDK and `ib_async`. Without it, Tradewind's
dependencies are unchanged.

TWS or IB Gateway must be running on the same machine, logged in to the paper account, with
the API enabled ([Keeping IB Gateway running](keeping-ib-gateway-running.md)). Its "Read-Only
API" setting can stay as you have it.

## Configure

Claude Code:

```bash
claude mcp add tradewind -- /path/to/venv/bin/python -m tradewind.mcp
```

Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "tradewind": {
      "command": "/path/to/venv/bin/python",
      "args": ["-m", "tradewind.mcp"],
      "env": {"TRADEWIND_MCP_IB_PORT": "4002"}
    }
  }
}
```

Settings come from the environment only; the tool takes no argument.

| Variable | Default | Meaning |
|---|---|---|
| `TRADEWIND_MCP_IB_HOST` | `127.0.0.1` | this machine only (`127.0.0.1`, `localhost`, `::1`) |
| `TRADEWIND_MCP_IB_PORT` | `4002` | `4002` (Gateway paper) or `7497` (TWS paper); any other port is refused |
| `TRADEWIND_MCP_IB_CLIENT_ID` | `973` | an API client id no other connection uses; `0`, `31` and `957` are refused |
| `TRADEWIND_MCP_IB_ACCOUNT` | the only account | `DU...`, needed when the session holds several |
| `TRADEWIND_MCP_IB_TIMEOUT` | `10` | seconds allowed to each request (at most 60) |

If a scheduled run of yours uses `--client-id 973`, give the server another one: two
connections cannot share a client id.

## What it returns

```json
{
  "as_of": "2026-01-05T21:00:00+00:00",
  "source": {"broker": "ibkr", "environment": "paper", "port": 4002,
             "account": "DU…4567", "tradewind_version": "..."},
  "account_currency": "EUR",
  "nav": 100000.0,
  "cash": 25000.0,
  "cash_by_currency": {"EUR": 20000.0, "USD": 5400.0},
  "positions": [{"symbol": "SPY", "quantity": 10.0, "average_cost": 500.0,
                 "currency": "USD", "security_type": "STK"}]
}
```

`nav` and `cash` are in the account currency. `average_cost` is IB's, in the position's own
currency (for a future it includes the multiplier). The account id is masked.

An error is a short code and a sentence: `broker_unreachable`, `account_not_paper`,
`account_ambiguous`, `account_unknown`, `account_data_unavailable`, `read_timeout`,
`bad_config`, `dependency_missing`, `read_failed`. Text from the broker or the library is not
passed on, and `ib_async`'s own logs are switched off, because both can name the account.

## Read-only, how

The connection is opened with IB's read-only flag, and both the library's `IB` object and
Tradewind's adapter are used through a proxy that lets through a short list of reading names:
any other name raises. There is no option for a live account and no environment variable that
would add one. The server speaks over stdio and opens no port.

## Limits

- **Never run against a live gateway in tests**: they use a stand-in `IB` object, and a
  local socket that refuses or stays silent. No reading of a real account, paper or live, has
  been made with this server yet.
- Interactive Brokers only. The other adapters are not wired in.
- No prices, market values, open orders or executions.
- One connection per call, one call at a time.
- What a tool returns goes to your MCP client, hence to the model it uses: positions and
  balances leave your machine that way.
