# Webull

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.webull.WebullAdapter` was written from Webull's public documentation and
    tested **only** on answers written by hand from it (`tests/fixtures/webull`, an in-memory
    venue in `tests/test_live_webull.py` that also checks the signature of every request).
    Nobody at Papers With Backtest holds a Webull account or API key, and the adapter has never
    sent a request to Webull or to its test environment. Run it on **your own test-environment
    account** first, and tell us what differs from this page.

It trades **US stocks and ETFs** through the OpenAPI Trading API. No options, futures, crypto or
event contracts, no streaming (the adapter polls). The **test environment** is the default.

## Setting up

You apply for an App Key and App Secret in Webull's OpenAPI management (an individual or an
institutional application; the test environment has its own). Then:

```bash
export WEBULL_APP_KEY=...            # the test-environment key (production keys do not work there)
export WEBULL_APP_SECRET=...
export WEBULL_ACCESS_TOKEN=...       # only if two-factor authentication is on for the key
export WEBULL_ACCOUNT_ID=...         # the account_id of the account list; only if there are several stock accounts
```

```python
from tradewind.live.webull import WebullAdapter

adapter = WebullAdapter()            # test environment: https://api.sandbox.webull.com
adapter.connect()                    # lists the accounts, checks the account, says it is experimental
```

The secrets are read from the environment only (never a file, never an argument), shown nowhere
(`repr`, logs and errors carry `***`), and cannot be pickled. **The App Secret never leaves
your machine**: it only computes the signature (HMAC-SHA256 over the path, the query, the signing
headers and the SHA-256 of the body, as the "Signature" page describes; the implementation is
checked against that page's worked example).

**The token.** With two-factor authentication on, Webull wants an `x-access-token` that you
have verified in the Webull app (menu, messages, OpenAPI notifications). This adapter does not
create tokens: create and verify one with Webull's own SDK or the "Create Token" API, then put
it in `WEBULL_ACCESS_TOKEN`. In the test environment tokens are valid without verification.

**Production.** `https://api.webull.com` is refused unless **both** `live=True` and
`TRADEWIND_WEBULL_LIVE=1` are set, and the client you hand the adapter points at it
(`make_client(creds, base_url=LIVE_URL)`). Either alone leaves the adapter on the test
environment and says so. There is no `--broker webull` in the daily run.

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP` (`STOP_LOSS`), `STP LMT` (`STOP_LOSS_LIMIT`); `DAY` and `GTC`; whole shares; regular hours (`CORE`); `combo_type` `NORMAL` |
| Side | chosen from the position read just before: `BUY`, `SELL`, `SHORT`; an order that would cross zero is refused (send two) |
| Client id | `client_order_id`: `tw` and 24 hex digits, a deterministic hash of the engine's id (the pages give no allowed characters, 32 at most). It is also the broker id here: detail and cancellation are by it |
| Account | `total_cash_balance` and `total_net_liquidation_value`; equity positions with `cost_price` read as the average cost per share |
| Executions | see below |
| Rate limit | 2 calls every 2 seconds, the tightest documented limit, applied to every call (so polling many working orders takes about a second each) |

**Executions.** Webull reports an order's cumulative `filled_quantity` and average
`filled_price`, not a list of fills. An execution is the change since the last poll, priced from
the change in the average, named `<client order id>@<cumulative quantity>`. Two partial fills
between two polls are one execution at their average. Commissions are reported as 0 (the detail
carries a `commission` object this adapter does not read yet).

**Placing is not confirming.** The answer to a placement carries the `order_id` and no status:
the order is acknowledged as working, then read through *Order Detail* by `client_order_id` (the
open-orders list "may not return the most recent order data" and is used only to find our open
orders after a restart).

## Errors

Every failure ends in a typed `RestError` (with `status`, a scrubbed `body`; the broker's
`error_code` is put in front of its `message`), a `Rejected` message or a `Notice`.

| Situation | What you get |
|---|---|
| 401 on connect | `RestError(401)` naming the likely causes (the key of the other environment, a missing 2FA token); no secret in the message |
| 403 `ACCOUNT_ACCESS_DENIED` | `RestError(403)`; use the `account_id` of the account list, not the number shown in the app |
| 417 on an order (`INVALID_PARAMETER`, `OPENAPI_NO_NIGHT_TRADING_TIME`, ...) | `Rejected` with the code and Webull's words (a refusal, not `UNCONFIRMED`) |
| 429 | waited out with `Retry-After`, up to `retries` times |
| time-out, 5xx or unreadable answer on an order | **never resent**: the order is asked by `client_order_id`; found: acknowledged; 417 "Order not present": `Rejected` marked `UNCONFIRMED` (the order was probably never created: check the account) |
| JSON that is not the documented shape (`WebullFormatError`) | on a read, a `Notice` or a down `Connection` with no figures; on an order, as above |
| unknown order status | `WebullFormatError` |

## What to check on your test account

The documentation is silent or inconsistent on these points. Tell us:

- **`x-app-secret`**: the OpenAPI definition of every reference page lists it as a required
  header, while the "Authentication Overview" and "Signature" pages say the secret is **not**
  sent. The adapter follows the prose and the worked example. If Webull rejects every call with
  a signature error, this is the first suspect;
- the **sign of a short position** (`quantity` has no direction field in the positions
  schema) and whether `cost_price` is a per-share cost or a total (the page's example is
  ambiguous): the adapter reads a negative quantity as short and `cost_price` as per share;
- whether `filled_price` is the average price of the filled quantity on a partial fill (the
  schema says so);
- the allowed characters of `client_order_id` (hex digits are used) and whether a reused id is
  refused or returns the existing order;
- the status of an order refused after acceptance (`FAILED`: no reason field is documented);
- how far back *Order History* goes and whether it lists today's orders (the full sync reads
  both history and open orders);
- the shape of `positions` when the account holds none (the page shows a bare list).

## Known limits (found in review)

- **A restart mid-fill.** The running totals that price executions are kept in memory, not in the
  state file. If an order fills further while the process is down, the full sync re-reports it at its
  new cumulative quantity and the engine can count the shares already reported twice: after a restart,
  reconcile against the account before trusting the executions of a partly filled order.
- **An order that is no longer returned** (a day order of a previous day, or one the broker has
  dropped) stays working until you close it: the adapter does not search older history for it.

## What it does not cover

- Options and multi-leg orders, combo orders (OTO, OCO, OTOCO), take-profit and stop-loss
  groups, trailing stops, algorithmic orders, extended hours and overnight sessions, fractional
  and amount-based orders, order replacement.
- Futures, crypto and event contracts (their accounts are skipped at connect).
- Market data (prices come from the PWB data API), the trade-events gRPC stream, token creation.
- The daily run (`--broker webull` is not offered).
- Several accounts at once; accounts not in USD.
