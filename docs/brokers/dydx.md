# dYdX v4

!!! warning "Experimental: tested on fixtures, not proven on a real account, and it does not sign"
    `tradewind.live.dydx.DydxAdapter` was written from dYdX's public documentation (read on
    2026-12-13, pages listed in `CLEANROOM.md`) and tested **only** on answers written by hand
    from it (`tests/test_live_dydx.py`). It has never read the real indexer or placed an order.

dYdX v4 has **no API key**: an order is a transaction signed by your wallet and broadcast to a
validator node; reading is done on the indexer, a public REST service. The pages read describe the
signed transaction only through dYdX's own client (`node.place_order(wallet, order)`), not its
message and signing format, and that signing would need the chain's protobuf encoding and a
secp256k1 key: a heavy dependency and your wallet's secret. So **the signing stays outside
Tradewind**, behind an interface you implement:

```python
from tradewind.live.dydx import DydxAdapter, DydxOrder

class MyNode:                         # built on dYdX's own client and your wallet, in your code
    network = "testnet"
    def place_order(self, order: DydxOrder) -> str: ...   # sign and broadcast; return the tx hash
    def cancel_order(self, order: DydxOrder) -> str: ...

adapter = DydxAdapter(node=MyNode(), address="dydx1...")   # indexer: https://indexer.v4testnet.dydx.exchange
adapter.connect()
```

The adapter never sees a mnemonic or a private key. It builds the `DydxOrder` (ticker, side,
size, price, a 32-bit client id, `order_flags` 64, `good_til_block_time`), applies the guards and
risk limits, hands it to your node, and reads everything back from the indexer. Converting size and
price to the market's quantums and subticks is your node's job.

**Testnet by default.** The mainnet indexer (`https://indexer.dydx.trade`) needs `live=True` and
`TRADEWIND_DYDX_LIVE=1`; the node's `network` must match the indexer's (`"testnet"` or
`"mainnet"`), or `connect` refuses.

## What it does

| | |
|---|---|
| Orders | **limit orders only, long-term** (flags 64, GTC: valid `days=28` by default, at most the documented 95). Short-term orders (flags 0, market orders) are valid 40 blocks and need the current block height, which no page read says how to obtain: not offered |
| Client id | a 32-bit integer derived from the engine's id, kept in the state file; an order is found again among the subaccount's orders on the indexer (`clientId`) |
| Account | the subaccount's `equity`; cash is the USDC asset position; positions are the open perpetual positions (`side` gives the sign) with `entryPrice` |
| Executions | the indexer's fills of our orders, with their `fee` |
| After placing | the order must appear on the indexer: if it does not yet, the order is `UNCONFIRMED` (check the account, do not resend) |

## What to check on the testnet

- the JSON field names: the type pages print orders and fills in snake_case (`client_id`,
  `total_filled`) and subaccounts in camelCase (`openPerpetualPositions`); the adapter reads both;
- the shape of `GET /v4/addresses/{address}/subaccountNumber/{n}` (wrapped in `subaccount` or not:
  both are read) and of `/v4/fills` (wrapped in `fills` or not);
- the sign of `size` in a short perpetual position (the adapter takes `side`);
- how long the indexer takes to show an order your node broadcast;
- the indexer's rate limits (not found; 120 calls a minute by default).

## What it does not cover

- Signing and broadcasting (yours, through `OrderNode`), short-term and conditional orders, TWAP,
  permissioned keys, transfers.
- WebSocket feeds; market data (prices come from the PWB data API).
- The daily run (`--broker dydx`).
