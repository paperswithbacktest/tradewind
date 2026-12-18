# OANDA (fxTrade Practice)

!!! warning "Experimental: validated against the published description, never run on a real account"
    `tradewind.live.oanda.OandaAdapter` was written from OANDA's public v20 documentation and its
    published OpenAPI (Swagger) file (read on 2026-12-18, URLs in `CLEANROOM.md`). It is tested on
    answers written by hand from those pages (`tests/fixtures/oanda`), against that file (every
    request it builds and every answer of its tests is validated by it) and against a simulated
    server built from it. Nobody at Papers With Backtest holds an OANDA account, and the adapter has
    never sent a request to OANDA. Run it on **your own fxTrade Practice account** first (a practice
    account is free) and tell us what differs from this page.

**Forex, metals and CFDs** by REST polling. Units are signed (a negative number sells).

## Setting up

Generate a personal access token in the account management portal (**Manage API Access**) of your
practice account, and note its account id (`101-001-1234567-001`).

```bash
export OANDA_API_TOKEN=...            # sent as a Bearer token, never written or printed
export OANDA_ACCOUNT_ID=...           # optional when the token sees one account only
```

```python
from tradewind.live.oanda import OandaAdapter

adapter = OandaAdapter()              # practice: https://api-fxpractice.oanda.com
adapter.connect()
```

**Production** (`https://api-fxtrade.oanda.com`) needs both `live=True` and
`TRADEWIND_OANDA_LIVE=1` in the environment; any other combination is refused before a request is
sent. The token of one environment does not work on the other.

## What it does

| | |
|---|---|
| Orders | `MKT` (`MARKET`, fill-or-kill, or `IOC`), `LMT` (`LIMIT`), `STP` (`STOP`), `STP LMT` (a `STOP` with `priceBound`: the worst price it may fill at); `DAY` is `GFD`, `GTC`, `GTD` with `gtdTime`; `positionFill` `DEFAULT` |
| Units and prices | units cut toward zero to the instrument's `tradeUnitsPrecision` and checked against its minimum and maximum; prices on its `displayPrecision`, a buy limit rounded down, a sell limit up, a stop to the nearest; plain decimals, never `5e-05` |
| Client id | `clientExtensions.id` (the engine's id when it is plain, up to 64 characters, else a hash). OANDA refuses a second order with the same id (`CLIENT_ORDER_ID_ALREADY_EXISTS`): the adapter reads the order back by `@<id>` and adopts it when it is the same order |
| Symbols | `EURUSD`, `EUR/USD` and `EUR_USD` are one instrument; positions come back under the names the strategy gave |
| Account | `balance` as cash and `NAV` as equity, in the account's currency (the session currency is that one); open positions net (`long.units + short.units`), cost `averagePrice` of the side held |
| Executions | the `ORDER_FILL` transactions of the order, named by their transaction id (the same from a poll and from a full sync); the commission field is reported |
| Replace | `adapter.replace(client_id, limit_price=...)` cancels and recreates a pending `LIMIT` or `STOP` (the new order has its own client id and takes the place of the old one) |
| Prices | `adapter.prices(["EURUSD"])`: the closeout bid and ask |
| Rate limit | 100 calls a second (the documented limit is 120 a second per IP); a 429 is waited out |

## Errors

| Situation | What you get |
|---|---|
| 401 or 403 on connect | `RestError`, no secret in it, one request |
| 401 or 403 in the middle of a session | one `Connection(False)` message, the session stops until `connect()` succeeds again |
| 400 on an order | `Rejected` with OANDA's `errorMessage` and the `rejectReason` (`INSUFFICIENT_MARGIN`, `UNITS_PRECISION_EXCEEDED`...) |
| time-out, 5xx or cut answer on an order | **never resent**: the order is read back by its client id; found: acknowledged; not found: `Rejected` marked `UNCONFIRMED` |
| 429 | waited out (`Retry-After` when sent, else the backoff) |

## What to check on your practice account

- how OANDA reports the partial fill of a resting order (the pages read do not say; the adapter
  reads every `ORDER_FILL` of the order from the transaction log, and treats an order that is
  `FILLED` for fewer units than asked as cancelled for the rest);
- the length and characters allowed in `clientExtensions.id` (no limit is stated in the pages read;
  64 characters of `A-Z a-z 0-9 _ . -` are used);
- whether a filled or cancelled order is still found by `@<id>` a moment later (recovery depends on it);
- hedging accounts: positions are reported net and an order may open a trade instead of reducing
  one, the adapter says so at connect;
- the real wording and timing of rejections, the margin rules, the weekend and rollover behaviour.

## What it does not cover

- Trades, take profit and stop loss on fill, trailing stops, guaranteed stops, `MARKET_IF_TOUCHED`.
- The pricing and transaction streams (the adapter polls); candles (prices come from the PWB data API).
- The daily run (`--broker oanda`).
