# Coinbase Advanced Trade

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.coinbase.CoinbaseAdapter` was written from Coinbase's public documentation
    (read on 2026-12-13, pages listed in `CLEANROOM.md`) and tested **only** on answers written
    by hand from it (`tests/fixtures/coinbase`, an in-memory venue in
    `tests/test_live_coinbase.py`). Nobody at Papers With Backtest holds a Coinbase key, and the
    adapter has never sent a request to Coinbase. Run it with **your own key** and tell us what
    differs from this page.

Crypto **spot** on the Advanced Trade REST API (`/api/v3/brokerage`). No perpetuals, no
derivatives, no equities. The adapter polls (no WebSocket).

## No paper trading: the static sandbox, then two keys

Coinbase has no paper account. Its sandbox, `https://api-sandbox.coinbase.com/api/v3/brokerage`,
answers "static and pre-defined" responses for the accounts and orders endpoints: nothing is
matched or filled. It is the adapter's default, so a run without arming sends nothing real (a
notice says the sandbox executes nothing). The production URL needs **both** `live=True` and
`TRADEWIND_COINBASE_LIVE=1`, and a client pointed at it:

```python
from tradewind.live.coinbase import CoinbaseAdapter, LIVE_URL, credentials, make_client

adapter = CoinbaseAdapter(make_client(credentials(), base_url=LIVE_URL), live=True)   # and TRADEWIND_COINBASE_LIVE=1
```

## Setting up

```bash
pip install 'tradewind[coinbase]'                 # the cryptography package: ES256 signatures
export COINBASE_API_KEY_NAME=organizations/.../apiKeys/...
export COINBASE_API_PRIVATE_KEY="$(cat cdp_api_key.pem)"   # an ECDSA key (Ed25519 is not supported)
```

Each request carries a new ES256 JWT valid two minutes (`kid` and `sub` the key name, `iss`
`cdp`, `nbf`, `exp`, `uri` "METHOD host/path", a random `nonce`): keep the computer's clock in
sync. The key name and the private key come from the environment only, never appear in `repr`,
logs or errors, and cannot be pickled.

## What it does

| | |
|---|---|
| Orders | `MKT` (`market_market_ioc`, `DAY` or `IOC`), `LMT` (`limit_limit_gtc`, `sor_limit_ioc`, `limit_limit_fok`), `STP LMT` (`stop_limit_stop_limit_gtc`, the stop direction from the side); sizes in the base currency |
| Rounding | the size is rounded down to the product's `base_increment` (a notice says so) and refused under `base_min_size`; prices to `quote_increment`, on the passive side |
| Client id | `client_order_id` (the engine's id when it is letters, digits, `-`, `_`, up to 64; else a hash). Coinbase documents it as unique: a repeated id returns the existing order instead of a new one. The adapter still never resends: an ambiguous failure lists the product's orders of the last day and matches it |
| Positions | spot has none: a position is the available plus held balance of a currency, quoted against `quote` (default `USD`) at the product's `price`; no average cost (0). A sale larger than the balance is refused before it is sent |
| Account | cash = the quote currency's balance; a currency with no `<currency>-<quote>` product is left out of the equity and named in a notice |
| Executions | List Fills of each working order, named by `entry_id`, with Coinbase's `commission`. A fill whose `trade_type` is not `FILL` (`REVERSAL`, `CORRECTION`, `SYNTHETIC`) is not applied: a notice asks you to reconcile |
| Full sync | the orders and fills since `since` (paged with `cursor`), of our orders only |
| Rate limit | 300 calls a minute by default, a guess: the rate-limit page could not be read (HTTP 404); a 429 is waited out with `Retry-After` |

## Errors

| Situation | What you get |
|---|---|
| 401 on connect | `RestError(401)` naming the likely causes (key name, private key, clock, permission); no secret in it |
| 429 | waited out with `Retry-After`, then `RestError(429)` |
| `success: false` with an `error_response` | `Rejected` with `new_order_failure_reason` and the message |
| time-out, 5xx or unreadable answer on an order | **never resent**: the orders are searched for our `client_order_id`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` |
| an answer that is not the documented shape (`CoinbaseFormatError`) | a `Notice` (poll) or a down `Connection` with no figures (snapshot); on an order, as above |
| cancel refused (`ORDER_IS_FULLY_FILLED`, ...) | a `Notice` with the reason |

## What to check with your key

- the REST rate limits and the headers of a 429 (the page was not found);
- the characters and length allowed in `client_order_id` (not on the pages read);
- whether List Orders without a status returns every status (recovery relies on it), and how far
  back it goes;
- the `price` field of Get Product (used to value the balances) for every currency you hold;
- whether the `commission` of a fill is always in the quote currency;
- the answer of the sandbox to the orders sent (it should be static).

## What it does not cover

- Perpetuals, futures, equities, Global Derivatives (JSON-RPC), portfolios other than the default.
- GTD orders, brackets, TWAP, post-only, quote-size orders.
- WebSocket channels; market data (prices come from the PWB data API).
- The daily run (`--broker coinbase`).
