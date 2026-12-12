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

**Rate limit.** Tradier answers an excess with HTTP **400** and "Quota Violation" in the body.
For a read the transport rewrites it to a 429 (`Retry-After` from the `X-Ratelimit-Expiry`
header, else 60 s) so the shared client waits it out. For an order it does not: an order is
never retried, so it is reported as a refusal.

## Errors

Every failure ends in a typed `RestError` (with `status`, a scrubbed `body`, and the broker's
`code` when it gives one), a `Rejected` message or a `Notice`; there is no silent fallback.

| Situation | What you get |
|---|---|
| 401 | `RestError(401)` naming the two likely causes; the token is not in the message |
| 429 | waited out with `Retry-After`, up to `retries` times, then `RestError(429)` |
| 400 "Quota Violation" on a read | waited out; on an order a `Rejected` (not `UNCONFIRMED`) |
| time-out or network error on a read | retried, then `RestError(status=0)` |
| time-out, 5xx or unreadable answer on an order | **never resent**: the orders are searched for our `tag`; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` (check the account, do not resend) |
| JSON that is not the documented shape (`TradierFormatError`) | on a read, a `Notice` (poll) or a down `Connection` with no figures (snapshot); on an order, as above |
| unknown order status | `TradierFormatError`; the order stays working and a notice says why |

## What to check on your sandbox

The shapes below were written from the documentation and may differ. Tell us:

- whether `GET /accounts/{id}/orders?includeTags=true` returns `tag` (recovery and the restart
  of an open order depend on it; without it an ambiguous order stays `UNCONFIRMED`);
- how far back the orders listing goes (the full sync only sees what it lists);
- the exact text and headers of the quota answer (`X-Ratelimit-Expiry` in milliseconds?);
- whether a rejected order carries `reason_description`;
- the answer of a `DELETE` on an order already filled;
- whether placing an order accepts a form body (as sent here) in the sandbox.

## What it does not cover

- Options and multi-leg orders, bracket/OCO, extended hours (`pre`, `post`), trailing stops.
- Market data (prices come from the PWB data API), account streaming, margin-call handling.
- The daily run: it sends market-on-open orders and Tradier has no opening-auction duration, so
  `--broker tradier` is not offered. Use the adapter from Python with `day` or `gtc` orders.
- Several accounts at once; accounts not in USD (Tradier is US only).
