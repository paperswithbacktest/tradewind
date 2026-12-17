# Binance (spot)

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.binance.BinanceAdapter` was written from Binance's public Spot API
    documentation and tested **only** on answers written by hand from it
    (`tests/fixtures/binance`, an in-memory venue in `tests/test_live_binance.py` that also
    checks every signature). Nobody at Papers With Backtest holds a Binance account, and the
    adapter has never sent a request to Binance or to its testnet. The signing is checked against
    the example printed in the documentation; everything else is unproven. Run it on **your own
    testnet account** first, and tell us what differs from this page.

Crypto **spot** only (no margin, futures or options; not Binance.US). REST polling; no
WebSocket. Testnet by default.

## Setting up

```bash
export BINANCE_API_KEY=...        # a TESTNET key (testnet and production keys are separate)
export BINANCE_API_SECRET=...
```

```python
from tradewind.live.binance import BinanceAdapter

adapter = BinanceAdapter(quote="USDT", symbols=["BTC/USDT", "ETH/USDT"])   # https://testnet.binance.vision
adapter.connect()
```

The key and secret are read from the environment only, shown nowhere (`repr`, logs and errors
carry `***`) and cannot be pickled. The secret never leaves the process: only the signature
does.

**Production.** `https://api.binance.com` is refused unless **both** `live=True` and
`TRADEWIND_BINANCE_LIVE=1` are set, and the client you hand the adapter points at it
(`make_client(creds, base_url=LIVE_URL)`). Either alone leaves the adapter on the testnet and
says so. There is no `--broker binance` in the daily run.

**Clock.** Signed requests carry `timestamp` and `recvWindow=5000`. If your computer's clock is
more than five seconds off, Binance answers -1021 and the adapter says "synchronise it".

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP` (`STOP_LOSS`), `STP LMT` (`STOP_LOSS_LIMIT`); limit orders need `GTC`, `IOC` or `FOK` (there is no day order) |
| Rounding | the quantity is rounded **down** to the symbol's lot step and the price to its tick (a buy down, a sale up), from `exchangeInfo`; a notice says so. Below the minimum quantity the order is refused. Other filters (minimum notional, percent price) are left to Binance, which refuses with -1013 |
| Client id | `newClientOrderId` (36 characters of `[.A-Za-z0-9:/_-]`: the engine's id when it fits, else a hash); an ambiguous failure is looked up with `origClientOrderId` |
| Positions | spot has none: a position is the free plus locked balance of an asset, quoted against `quote`; the average cost does not exist and is 0. A sale larger than the balance is refused before it is sent (no shorting) |
| Account | cash = the quote asset's balance; equity adds each other asset at the all-symbols price ticker. An asset with no `<asset><quote>` pair (a `LD…` savings token, a delisted coin) is left out of the equity and **named in a notice** |
| Executions | `myTrades` of each working order, named `<symbol>:<trade id>`; the commission is converted to the quote asset (in the base asset at the trade price; in any other asset at its ticker price, or 0 with a notice if it cannot be priced) |
| Full sync | the last 1000 trades of the symbols the adapter knows (`symbols=`, the ones ordered this session, the assets held), of our orders only |
| Rate limit | 300 calls a minute by default (`rate_limit=` overrides); Binance's real limit is a weight per IP, so the 429 and its `Retry-After` are what is obeyed |

## Errors

Every failure ends in a typed `RestError` (`status`, scrubbed `body`, Binance's `code`), a
`Rejected` message or a `Notice`; there is no silent fallback.

| Situation | What you get |
|---|---|
| 401 or -2015 on connect | `RestError` naming the likely causes (wrong key, IP or permission restriction, key of the other environment); no secret in it |
| -1021 | `RestError` saying the clock is off |
| 429 | waited out with `Retry-After`, up to `retries` times, then `RestError(429)` |
| 403 (a web application firewall rule: a rate or security block, per the general information page) | not retried: `RestError(403)`; on an order, a refusal |
| **418** (IP ban) | **never retried**: `RestError(418)` with Binance's text, which says until when |
| a refusal such as -2010 (insufficient balance) | `Rejected` with Binance's text |
| time-out or network error on a read | retried, then `RestError(status=0)` |
| time-out, 5xx (including "send status unknown", -1007) or unreadable answer on an order | **never resent**: the order is looked up by `origClientOrderId`; found: acknowledged; -2013 "does not exist": `Rejected` marked `UNCONFIRMED` (check the account, do not resend) |
| JSON that is not the documented shape (`BinanceFormatError`) | on a read, a `Notice` (poll) or a down `Connection` with no figures (snapshot); on an order, as above |
| unknown order status | `BinanceFormatError`; the order stays working and a notice says why |

## Corrections after reading the documentation (2026-12-13)

The first version was written from memory. The pages were re-read on 2026-12-13 (URLs in
`CLEANROOM.md`). Confirmed as written: the testnet base `https://testnet.binance.vision/api`
and production `https://api.binance.com`; the `X-MBX-APIKEY` header; HMAC SHA256 of the query
string (concatenated with the body, empty here), hex, and the documented example signature;
`recvWindow` 5000 (the default; maximum 60000); `Retry-After` on 429 and 418; a 5XX means
"execution status UNKNOWN" (so an order is looked up, never resent); -1007, -1021, -1022, -1121,
-2010, -2013, -2015 as read; `newOrderRespType` `ACK`/`RESULT`/`FULL`; `timeInForce` required
for `LIMIT` and `STOP_LOSS_LIMIT`; `DELETE /api/v3/order` by `orderId`. Nothing in the code had
to change. Two points were **not** found on the pages and are listed below: the allowed
characters and length of `newClientOrderId` (the adapter's 36 characters of `[.A-Za-z0-9:/_-]`
are unconfirmed), and the HTTP 403 of the firewall (now in the error table).

## What to check on your testnet

- the allowed characters and maximum length of `newClientOrderId` (not on the pages read; a
  `-1100` "Illegal characters found in parameter" would say so);
- the exact text and headers of the 429 and 418 answers (`Retry-After` in seconds?);
- whether `newOrderRespType=RESULT` returns the fields read here (`executedQty`, `status`,
  `transactTime`);
- the testnet's `exchangeInfo` for the symbols you trade (filters can differ from production);
- how `myTrades` behaves with `limit=1000` and no start time (the full sync relies on it);
- whether the testnet resets balances and orders (not on the pages read; if it does, a state
  file that remembers client ids then refers to orders that no longer exist);
- the commission asset on your account (BNB discount on or off).

## What it does not cover

- Margin, isolated margin, futures, options, Simple Earn; Binance.US; sub-accounts.
- OCO and other order lists, iceberg, trailing stops, take-profit orders.
- WebSocket streams (user data, market data): the adapter polls.
- Market data (prices come from the PWB data API), RSA and Ed25519 keys (HMAC only).
- Several quote assets at once: positions are quoted against `quote`; a pair quoted otherwise can
  be ordered but its holding appears as the base asset's position only.
- The daily run (`--broker binance`).
