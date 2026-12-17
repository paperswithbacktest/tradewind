# Public

!!! warning "Experimental: tested on fixtures, not proven on a real account, and no paper environment"
    `tradewind.live.public.PublicAdapter` was written from Public's public documentation (and the
    models of the official Python SDK, for the fields the pages leave collapsed) and tested
    **only** on answers written by hand from them (`tests/fixtures/publiccom`, an in-memory venue
    in `tests/test_live_public.py`). Nobody at Papers With Backtest holds a Public account, and the
    adapter has never sent a request to Public. **Public documents no paper or sandbox
    environment: every account on `api.public.com` is a real brokerage account.** Read the
    section on preview before you give it a key.

It trades **US stocks and ETFs** through the Public API: whole shares, long positions only (short
selling exists at Public but is not written here). No options, bonds, crypto,
event contracts, no streaming (the adapter polls).

## Preview by default

With no paper environment, the "paper by default" rule of `docs/brokers.md` becomes **preview by
default** (its rule 2):

| `live=True` and `TRADEWIND_PUBLIC_LIVE=1` | What the adapter does |
|---|---|
| not both | **reads** (accounts, portfolio, orders) and **previews**: `preview(request)` sends the order to Public's *preflight* endpoint (estimated commission, order value, buying power requirement, regulatory fees: "without placing anything") and returns its answer. `place` is refused, and says why. |
| both | places orders **for real** |

Reading is allowed unarmed because it moves nothing, and an unarmed `cancel` is refused too; the key you give it can still trade, so
keep it for this use (generate a key per tool on the API settings page, and revoke it when you
stop). Either switch alone leaves the adapter on preview, and says so.

## Setting up

```bash
export PUBLIC_SECRET_KEY=...          # the secret key generated on the API settings page
export PUBLIC_ACCOUNT_ID=...          # only if the login has several stock accounts
```

```python
from tradewind.live.public import PublicAdapter
from tradewind.live.messages import OrderRequest

adapter = PublicAdapter()             # preview: reads, previews, refuses to place
adapter.connect()                     # exchanges the key for a token, lists the accounts
print(adapter.preview(OrderRequest("check-1", "AAPL", 1)))
```

The key is read from the environment only (never a file, never an argument), shown nowhere
(`repr`, logs and errors carry `***`), and cannot be pickled. It is exchanged at
`POST /userapiauthservice/personal/access-tokens` for an access token valid 15 minutes (the SDK
accepts 5 to 1440; `make_client(creds, validity_minutes=...)`), which is renewed before it
expires and kept in memory only.

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP`, `STP LMT`; `DAY`, or `GTD` with a date; whole shares |
| Side | `BUY` / `SELL`; a sale of more than is held (a short sale) and a buy while short are refused |
| Client id | `orderId`, a UUID version 4 derived from the engine's id by a hash; Public says it is the deduplication key ("if reused on the same account, the operation is idempotent"). The pair is kept in the state file (**keep `state_path`**: an order is "ours" only through it) |
| Account | the portfolio's `cash` and `totalAccountValue` when it has them (the page's example shows neither), else the `CASH` entry and the sum of the `equity` entries; positions with `costBasis.unitCost` as the average cost |
| Executions | the order's `trades` (quantity, price, `tradeId`, time): one execution each, named `<orderId>:<tradeId>`; commissions reported as 0 |
| Rate limit | 10 calls a second ("per account, across all endpoints"); a 429 is waited out |

**Asynchronous.** "Order placement is asynchronous": the answer carries the `orderId` only; the
order is acknowledged as working and its status is polled by `GET /order/{orderId}`. A freshly
placed order briefly answers 404 (a comment of the official SDK): that is not an error, the order
stays working until it is seen.

## Errors

Every failure ends in a typed `RestError` (with `status` and a scrubbed `body`), a `Rejected`
message or a `Notice`; there is no silent fallback.

| Situation | What you get |
|---|---|
| unarmed `place` | `Rejected`: "needs live=True and TRADEWIND_PUBLIC_LIVE=1"; nothing is sent |
| 401 on connect | `RestError(401)`; the key is not in the message |
| 400 on an order | `Rejected` with Public's `message` (a refusal, not `UNCONFIRMED`) |
| 429 | waited out with `Retry-After`, up to `retries` times (on an order, then a `Rejected`) |
| time-out, 5xx or unreadable answer on an order, or an answer with another `orderId` | **never resent**: the order is asked by its `orderId`; found: acknowledged; not found (404): `Rejected` marked `UNCONFIRMED` (check the account, do not resend; a resend with the same `orderId` would be idempotent, but this adapter does not rely on it) |
| JSON that is not the documented shape (`PublicFormatError`) | on a read, a `Notice` or a down `Connection` with no figures; on an order, as above |
| unknown order status | `PublicFormatError` |

## What to check

The documentation is silent or incomplete on these points. Tell us:

- the **order statuses**: they come from the SDK's enumeration (`NEW`, `PARTIALLY_FILLED`,
  `FILLED`, `CANCELLED`, `QUEUED_CANCELLED`, `REJECTED`, `PENDING_REPLACE`, `PENDING_CANCEL`,
  `EXPIRED`, `REPLACED`), not from a documentation page; `QUEUED_CANCELLED` is read as still
  working, `REPLACED` as closed;
- whether `trades` is always present on a filled order (a filled order without trades is
  reported, by the shared base, as executions missing, never invented);
- whether the portfolio carries `cash` and `totalAccountValue` (the page's example does not);
  without them the adapter sums the `equity` entries, which assumes they partition the account;
- the **sign of a short position's `quantity`**. Public's FAQ says shorting is possible from a margin account (with `openCloseIndicator` on short-sale orders); this adapter does not write it;
- what a reused `orderId` answers, and how long a placed order takes to be readable (404);
- the `/order/search` window (the SDK says 500 orders, 30 days): the full sync reads only that.

## Known limits (found in review)

- **An order the API no longer returns** (`GET /order` answers 404 for orders older than 30 days,
  and a `GTD` order can live 90) stays working until you close it; read the portfolio's orders.

## What it does not cover

- Options, multi-leg orders, bracket/OCO/OTO, trailing stops, extended hours and 24-hour
  sessions, fractional and amount-based orders, short selling, order replacement, tax lots.
- Bonds, crypto, treasuries, event contracts and the cash-management accounts (skipped at connect).
- Market data (prices come from the PWB data API), the WebSocket order and trade streams.
- The daily run (`--broker public` is not offered).
- Several accounts at once; accounts not in USD.
