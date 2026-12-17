# Bybit (spot)

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.bybit.BybitAdapter` was written from Bybit's V5 documentation (read on
    2026-12-13, pages listed in `CLEANROOM.md`) and tested **only** on answers written by hand
    from it (`tests/fixtures/bybit`, an in-memory venue in `tests/test_live_bybit.py` that checks
    every signature). Nobody at Papers With Backtest holds a Bybit account, and the adapter has
    never sent a request to Bybit, its testnet or demo trading. Run it on **your own testnet or
    demo account** first and tell us what differs from this page.

Crypto **spot** on a unified trading account, V5 REST API, by polling. No derivatives, no margin.
Bybit refuses US addresses (HTTP 403): checking that you may use it is yours to do.

## Setting up

```bash
export BYBIT_API_KEY=...         # a TESTNET key (or a demo-trading key: see below)
export BYBIT_API_SECRET=...
```

```python
from tradewind.live.bybit import BybitAdapter, DEMO_URL, credentials, make_client

adapter = BybitAdapter()                                                  # testnet: https://api-testnet.bybit.com
demo = BybitAdapter(make_client(credentials(), base_url=DEMO_URL))         # demo trading: https://api-demo.bybit.com
```

Mainnet, testnet and demo keys are separate (`retCode` 10003 says so). Demo trading keeps orders
seven days and lacks some endpoints; the page advises against keys made in testnet demo trading.
**Production** (`https://api.bybit.com`, `https://api.bytick.com`) needs both `live=True` and
`TRADEWIND_BYBIT_LIVE=1`. The key and secret come from the environment only and never appear in
`repr`, logs or errors (Bybit's own error text is scrubbed too).

Each private request carries `X-BAPI-API-KEY`, `X-BAPI-TIMESTAMP` (milliseconds: keep the clock in
sync, `retCode` 10002 otherwise), `X-BAPI-RECV-WINDOW` 5000 and `X-BAPI-SIGN`, the lower-case hex
HMAC SHA256 of timestamp, key, receive window and the query string (GET) or JSON body (POST).

## What it does

| | |
|---|---|
| Orders | `MKT` (market, quantity in the base coin: `marketUnit=baseCoin`, `DAY` or `IOC`), `LMT` (`GTC`, `IOC`, `FOK`), `STP` and `STP LMT` (a conditional `StopOrder` with `triggerPrice`) |
| Rounding | quantity down to `basePrecision`, price to `tickSize` on the passive side; a limit order under `minOrderAmt` is refused before it is sent |
| Client id | `orderLinkId`: 36 characters of letters, digits, `-`, `_` (the engine's id when it fits, else a hash); an ambiguous failure is looked up by it in the open and recent closed orders |
| Positions | the coins' `walletBalance`, valued against `quote` (default `USDT`) at the spot tickers' `lastPrice`; no average cost (0); a coin with no pair is named in a notice, not valued at zero |
| Executions | `/v5/execution/list` of each working order (`execType` `Trade` only), named by `execId`; the fee converted to the quote coin |
| Full sync | the executions since `since`, in windows of seven days (the endpoint's maximum) |
| Rate limit | 300 calls a minute by default; `retCode` 10006 on a read is waited out until `X-Bapi-Limit-Reset-Timestamp` |

## Errors

Bybit answers HTTP 200 with a `retCode`; the adapter reads it (`BybitError` carries it in `code`).

| Situation | What you get |
|---|---|
| 10003, 10004, 10005, 10010, 401 or 403 on connect | `RestError` naming the likely causes (key of another environment, IP, permission, a US address) |
| 10002 | `RestError` saying the clock is off |
| 10006 on a read, or HTTP 429 | waited out, then `RestError` |
| HTTP 403 (IP ban of at least ten minutes) | **not retried**: `RestError(403)` |
| a non-zero `retCode` on an order (170131 insufficient balance, 10006, ...) | `Rejected` with Bybit's code and text |
| 10016 (server error), time-out, 5xx or unreadable answer on an order | **never resent**: looked up by `orderLinkId`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` |
| an answer outside the V5 envelope (`BybitFormatError`) | a `Notice` (poll), a down `Connection` (snapshot), or on an order as above |

## What to check on your testnet or demo account

- that `GET /v5/order/realtime?openOnly=1&orderLinkId=` finds an order just placed, and a closed one
  (recovery depends on it; Bybit keeps the last 500 closed orders there, and clears them on a
  restart of its service);
- the spot per-UID limits (the rate-limit table read could not be tied to spot without doubt);
- whether a spot `StopOrder` reports `Untriggered` then a new status once triggered;
- the fee currency of your fills (`feeCurrency`) and that `execFee` is positive;
- whether `walletBalance` includes the coins locked by open orders (the page lists `locked`
  separately).

## What it does not cover

- Derivatives (`linear`, `inverse`, `option`), spot margin (`isLeverage`), TP/SL orders, OCO.
- WebSocket streams (the documentation recommends them to confirm an order; the adapter polls).
- The funding account; several quote coins at once; market data (prices come from the PWB data API).
- The daily run (`--broker bybit`).
