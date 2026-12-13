# Bitfinex (exchange wallet)

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.bitfinex.BitfinexAdapter` was written from Bitfinex's public documentation
    (read on 2026-12-13, pages listed in `CLEANROOM.md`) and tested **only** on answers written
    by hand from it (`tests/fixtures/bitfinex`, an in-memory venue in
    `tests/test_live_bitfinex.py` that checks every signature and nonce). Nobody at Papers With
    Backtest holds a Bitfinex account, and the adapter has never sent a request to Bitfinex.
    Run it on **your own paper-trading sub-account** first and tell us what differs.

Crypto **spot** on the exchange wallet, REST v2, by polling. No margin, no derivatives, no funding.

## Paper trading is a key, not a host

Bitfinex's paper trading is a **sub-account** marked "Paper Trading account", with its own API
keys, on the production host `https://api.bitfinex.com/v2`. There is no separate URL to guard,
so the adapter guards the **key**: `connect` reads the user info (`/auth/r/info/user`) and only a
key whose `PPT_ENABLED` (field 21) is 1 trades without arming. Any other key needs both
`live=True` and `TRADEWIND_BITFINEX_LIVE=1`; without them `connect` refuses and nothing is
written. A paper account's currencies have test names (pass `quote="TESTUSD"` and symbols such
as `TESTBTC/TESTUSD` if that is what your sub-account holds).

## Setting up

```bash
export BITFINEX_API_KEY=...       # made while logged in to the PAPER sub-account
export BITFINEX_API_SECRET=...
```

```python
from tradewind.live.bitfinex import BitfinexAdapter

adapter = BitfinexAdapter(state_path="bitfinex-state.json")   # keep the state file: see "Client id"
adapter.connect()
```

Each authenticated request carries `bfx-apikey`, `bfx-nonce` and `bfx-signature`, the hex HMAC
SHA384 of `/api/v2/<endpoint>` + nonce + JSON body. The nonce (milliseconds) must strictly
increase **per key**: do not share a key between two processes. The key and secret never appear in
`repr`, logs or errors.

## What it does

| | |
|---|---|
| Orders | `MKT` (`EXCHANGE MARKET`), `LMT` (`EXCHANGE LIMIT` for GTC, `EXCHANGE IOC`, `EXCHANGE FOK`), `STP` and `STP LMT` (`EXCHANGE STOP`, `EXCHANGE STOP LIMIT` with `price_aux_limit`), GTC; the amount is signed (positive buys) |
| Symbols | `BTC/USD` is `tBTCUSD`; a side longer than three letters gives `tTESTBTC:TESTUSD`; `t...` symbols pass through |
| Client id | `cid`, an integer unique per UTC day, derived from the engine's id and kept in the state file: **an order is known as ours only through that file**. After an ambiguous failure the active orders are searched by `cid` and `cid_date`, then the day's order history |
| Statuses | read from the status text of the glossary: `ACTIVE`, `EXECUTED @ ...`, `PARTIALLY FILLED @ ...` (working while active, its rest cancelled once in the history), `... CANCELED`, `INSUFFICIENT BALANCE (...)`, `RSN_...`; any other text is an error |
| Account | the `exchange` wallets: cash is the `quote` currency's balance, the others are positions valued at the public tickers' last price (another host, `api-pub.bitfinex.com`, unsigned) |
| Executions | the trades of each working order (`/auth/r/order/{symbol}:{id}/trades`, kept ten days), named `<symbol>:<trade id>`; the fee (its absolute value) converted to the quote currency |
| Full sync | the order history since `since` (kept two weeks) and the active orders, then their trades |
| Rate limit | 10 calls a minute by default, the documented floor (endpoints allow 10 to 90); `ERR_RATE_LIMIT` (the IP is blocked 60 seconds) is waited out on a read |

## Errors

| Situation | What you get |
|---|---|
| a refused key on connect | `RestError` naming the likely causes (key, permission, a nonce already used) |
| a real account's key without both keys | `AdapterError`, nothing sent but the user-info read |
| `ERR_RATE_LIMIT` on a read | waited 60 s (or the `Retry-After` given), then `RestError(429)` |
| `ERR_RATE_LIMIT` on an order, or an `ERROR`/`FAILURE` notification | `Rejected` with Bitfinex's text |
| time-out, 5xx or unreadable answer on an order | **never resent**: looked up by `cid`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` |
| an answer that is not the documented array (`BitfinexFormatError`) | a `Notice` (poll), a down `Connection` (snapshot), or on an order as above |

## What to check on your paper sub-account

- that `/auth/r/info/user` returns `PPT_ENABLED` = 1 at field 21 for your paper key (the guard
  rests on it);
- the HTTP status of `ERR_RATE_LIMIT` and of an error array (not documented);
- the `price` a market order needs (the reference marks it required; the adapter sends `"0"`);
- the shape of `DATA` in the submit notification (an order, or a list holding one);
- the sign of `FEE` in an order's trades (the adapter takes its absolute value);
- the test currencies' names on your sub-account.

## What it does not cover

- Margin and derivatives orders (no `EXCHANGE` prefix), funding, hidden, post-only, OCO, trailing stops.
- The WebSocket API (the adapter polls); market data (prices come from the PWB data API).
- The daily run (`--broker bitfinex`).
