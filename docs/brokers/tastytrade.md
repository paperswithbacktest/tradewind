# Tastytrade

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.tastytrade.TastytradeAdapter` was written from Tastytrade's public
    documentation (read on 2026-12-13, pages listed in `CLEANROOM.md`) and tested **only** on
    answers written by hand from it (`tests/fixtures/tastytrade`, an in-memory venue in
    `tests/test_live_tastytrade.py`). Nobody at Papers With Backtest holds a Tastytrade account,
    and the adapter has never sent a request to Tastytrade or its sandbox. Run it on **your own
    sandbox account** first and tell us what differs from this page.

**US stocks and ETFs** (single-leg equity orders) by REST polling. No options, futures or crypto.

## Setting up

Create a personal OAuth application and grant **in the sandbox** (sandbox and production are
separate applications; a token of one fails on the other with `invalid_credentials`).

```bash
export TASTYTRADE_CLIENT_SECRET=...
export TASTYTRADE_REFRESH_TOKEN=...      # does not expire, is not rotated
export TASTYTRADE_CLIENT_ID=...          # optional
export TASTYTRADE_ACCOUNT_NUMBER=...     # only if the login has several accounts
```

```python
from tradewind.live.tastytrade import TastytradeAdapter

adapter = TastytradeAdapter()            # sandbox: https://api.cert.tastyworks.com
adapter.connect()
```

The adapter asks `POST /oauth/token` (a JSON body) for a 15-minute access token and renews it a
minute before it expires (and once after a 401). Every request carries `User-Agent:
tradewind/<version>`: the API requires one in `product/version` form. **Production**
(`https://api.tastyworks.com`) needs both `live=True` and `TRADEWIND_TASTYTRADE_LIVE=1`.

The sandbox routes orders to a market simulator (fills at the quote's mid price during market
hours; IOC orders cancelled when they cannot fill; day orders expire at the close) and is reset
every 24 hours: positions and orders vanish overnight, so do not expect a full sync across days
there.

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP`, `STP LMT` (`Market`, `Limit`, `Stop`, `Stop Limit`); `DAY`, `GTC`, `IOC`; whole shares; `price-effect` `Debit` for a buy, `Credit` for a sale; `stop-trigger` for stops |
| Action | chosen from the position read just before: `Buy to Open`, `Sell to Close`, `Sell to Open`, `Buy to Close`; an order that would cross zero is refused (send two) |
| Client id | `external-identifier` (the engine's id when plain, else a hash). It is **not** an idempotency key: the API does not deduplicate. After an ambiguous failure the adapter searches today's orders (`/orders/live`) for it and never resends |
| Account | `cash-balance` and `net-liquidating-value`; positions with `quantity-direction` giving the sign and `average-open-price` the cost |
| Executions | the `fills` of the order's leg, named `<order id>:<fill-id>`; commissions are reported as 0 (fees are in the transactions, not read) |
| Full sync | the orders since `since` (`start-date`, 200 a page), ours by `external-identifier` |
| Rate limit | no REST quota is published; 120 calls a minute by default; a 429 (no `Retry-After` documented) is waited out with the client's backoff |

## Errors

Errors come as `{"error": {"code", "message", "errors": [...]}}`; the message and the
preflight errors are put in the `RestError` and in `Rejected` reasons.

| Situation | What you get |
|---|---|
| 401, 403 or 400 on connect | `RestError` naming the likely causes (wrong grant, the other environment, an IP blocked after failed logins); no secret in it |
| 422 (preflight failed) | `Rejected` with Tastytrade's messages |
| 429 | waited out, then `RestError(429)` |
| time-out, 5xx or unreadable answer on an order | **never resent**: today's orders searched for our `external-identifier`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` |
| an answer that is not the documented shape (`TastytradeFormatError`) | a `Notice` (poll), a down `Connection` (snapshot), or on an order as above |

## What to check on your sandbox

- the full list of order statuses (the OpenAPI file leaves `status` a plain string; the adapter
  knows the thirteen of "Order Lifecycle" and treats any other as an error);
- the values of `quantity-direction` (only `Long` appears in the schema; `Short` and `Zero` are
  assumed);
- the characters and length allowed in `external-identifier`;
- the answer of `DELETE /accounts/{n}/orders/{id}` (not printed on the pages read);
- whether `/orders/live` lists an order placed a second ago (recovery depends on it);
- the `expires_in` of the token answer (15 minutes is assumed when absent).

## What it does not cover

- Options, futures, crypto (disabled through the API per the release notes), multi-leg and
  complex orders (OTO, OCO), notional orders, extended hours (`Ext`), `GTD`.
- The account streamer (the adapter polls); market data (prices come from the PWB data API).
- The daily run (`--broker tastytrade`).
