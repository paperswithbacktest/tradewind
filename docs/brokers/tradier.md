# Tradier

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.tradier.TradierAdapter` was written from Tradier's public documentation and
    tested **only** on answers written by hand from it (`tests/fixtures/tradier`, an in-memory
    venue in `tests/test_live_tradier.py`). Nobody at Papers With Backtest holds a Tradier
    account, and the adapter has never sent a request to Tradier or to its sandbox. Run it on
    **your own sandbox account** first, and tell us what differs from this page.

It trades **US stocks and ETFs** through the REST Brokerage API. No options, no futures, no
streaming (the adapter polls). Sandbox by default.

## Setting up

```bash
export TRADIER_ACCESS_TOKEN=...      # your SANDBOX token (a production token gets a 401 on the sandbox)
export TRADIER_ACCOUNT_ID=VA...      # only if the login has several accounts
```

```python
from tradewind.live.tradier import TradierAdapter

adapter = TradierAdapter()           # sandbox: https://sandbox.tradier.com/v1
adapter.connect()                    # reads the profile, checks the account, says it is experimental
```

The token is read from the environment only (never a file, never an argument), shown nowhere
(`repr`, logs and errors carry `***`), and cannot be pickled.

**Production.** `https://api.tradier.com/v1` is refused unless **both** `live=True` and
`TRADEWIND_TRADIER_LIVE=1` are set, and the client you hand the adapter points at it
(`make_client(creds, base_url=LIVE_URL)`). Either alone leaves the adapter on the sandbox and
says so. A token belongs to one environment: a 401 on connect says "wrong token, or the token of
the other environment". There is no `--broker tradier` in the daily run (see below).

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP`, `STP LMT`; `DAY` and `GTC`; whole shares |
| Side | chosen from the position read just before: `buy`, `sell`, `sell_short`, `buy_to_cover`; an order that would cross zero is refused (send two) |
| Client id | the order's `tag` (letters, digits, hyphens: the engine's id when it fits, else a hash) |
| Account | `total_cash` and `total_equity` of the balances; positions with `cost_basis / quantity` as the average cost (a short is negative) |
| Executions | see below |
| Rate limit | 60 calls a minute by default (the sandbox figure; `make_client(rate_limit=(120, 60.0))` for production) |

**Executions.** Tradier reports an order's cumulative executed quantity and average fill price,
not a list of fills. An execution is the change in the cumulative quantity since the last poll,
priced from the change in the average, and named `<order id>@<cumulative quantity>`. Two partial
fills between two polls are one execution at their average price. A full sync repeats the
executions already reported (same ids) and adds the rest, so an order is counted once.
Commissions are reported as 0: the order object carries none.

**Rate limit.** Tradier answers an excess with HTTP **400** and a plain-text body
"Quota Violation: Expires <epoch milliseconds>" (rate limits page). For a read the transport
rewrites it to a 429 (`Retry-After` from the `X-Ratelimit-Expiry` header, else from the body's
expiry, else 60 s) so the shared client waits it out. For an order it does not: an order is
never retried, so it is reported as a refusal.

## Errors

Every failure ends in a typed `RestError` (with `status`, a scrubbed `body`, and the broker's
`code` when it gives one), a `Rejected` message or a `Notice`; there is no silent fallback.

| Situation | What you get |
|---|---|
| 401 | `RestError(401)` naming the two likely causes; the token is not in the message |
| 429 | waited out with `Retry-After`, up to `retries` times, then `RestError(429)` |
| 400 "Quota Violation" on a read | waited out; on an order a `Rejected` (not `UNCONFIRMED`) |
| HTTP 200 whose body is `errors` (an order refused downstream: the error responses page says the place order API answers 200 for those) | the orders are searched for our `tag`; not found: `Rejected` with Tradier's text (a refusal, not `UNCONFIRMED`) |
| time-out or network error on a read | retried, then `RestError(status=0)` |
| time-out, 5xx or unreadable answer on an order | **never resent**: the orders are searched for our `tag`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` (check the account, do not resend) |
| JSON that is not the documented shape (`TradierFormatError`) | on a read, a `Notice` (poll) or a down `Connection` with no figures (snapshot); on an order, as above |
| unknown order status | `TradierFormatError`; the order stays working and a notice says why |

## Corrections after reading the documentation (2026-12-13)

The first version was written from memory. The pages were re-read on 2026-12-13 (URLs in
`CLEANROOM.md`) and the adapter changed where they differ:

- the orders listing returns **25 orders by default**: the adapter now asks `limit=1000` and
  reads the following pages (at most ten);
- `pending_cancel` is a documented status (working); the status filter spells `cancelled`, the
  response `canceled`: both are read;
- the quota answer is **plain text** ("Quota Violation: Expires <epoch ms>", content type
  `plain/text`), not JSON: its expiry is read from the body when the header is missing;
- an order refused downstream comes back as HTTP **200** with an `errors` body: it is now a
  refusal (after a lookup by `tag`), no longer an `UNCONFIRMED`.

Confirmed as written: base URLs, separate sandbox token, form-encoded order body with `class`,
`symbol`, `side` (`buy`, `sell`, `sell_short`, `buy_to_cover`), `quantity` in whole shares,
`type`, `duration`, `price`, `stop`, `tag`; `DELETE /accounts/{id}/orders/{id}` answering
`{"order": {"id", "status": "ok"}}`; the profile's `account` list; `total_cash` and
`total_equity`; positions with a negative quantity for a short.

## What to check on your sandbox

The documentation is silent on these points. Tell us:

- **the `tag`**: the pages call it "user-defined" and give **no allowed characters and no
  maximum length**; the adapter sends letters, digits and hyphens (else a 26-character hash).
  The order schema of "Get Account Orders" does **not** list `tag` in the answer (only the
  `includeTags` parameter): recovery after an ambiguous failure and the restart of an open order
  depend on it being echoed; without it an ambiguous order stays `UNCONFIRMED`;
- how far back the orders listing goes (the full sync only sees what it lists);
- whether a rejected order carries a reason field (`reason_description` is not in the schema);
- the shape of `positions` when the account holds one position or none (the page is ambiguous);
- the answer of a `DELETE` on an order already filled.

## What it does not cover

- Options and multi-leg orders, bracket/OCO, extended hours (`pre`, `post`), trailing stops.
- Market data (prices come from the PWB data API), account streaming, margin-call handling.
- The daily run: it sends market-on-open orders and Tradier has no opening-auction duration, so
  `--broker tradier` is not offered. Use the adapter from Python with `day` or `gtc` orders.
- Several accounts at once; accounts not in USD (Tradier is US only).
