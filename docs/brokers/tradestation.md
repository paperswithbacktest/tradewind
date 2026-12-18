# TradeStation

!!! warning "Experimental: tested on fixtures, not proven on a real account"
    `tradewind.live.tradestation.TradeStationAdapter` was written from TradeStation's public
    documentation and tested **only** on answers written by hand from it
    (`tests/fixtures/tradestation`, an in-memory venue in `tests/test_live_tradestation.py`).
    Nobody at Papers With Backtest holds a TradeStation account, and the adapter has never sent
    a request to TradeStation or to its simulator. Run it on **your own SIM account** first, and
    tell us what differs from this page.

It trades **US stocks and ETFs** through the v3 REST API. No options, no futures, no streaming
(the adapter polls). The **simulator** is the default.

## Setting up

You need an API key from TradeStation and a refresh token obtained through the Auth Code flow
described in their documentation (a browser step this package does not perform). Then:

```bash
export TRADESTATION_CLIENT_ID=...        # the API key
export TRADESTATION_REFRESH_TOKEN=...
export TRADESTATION_CLIENT_SECRET=...    # a standard (Auth Code) application has one; a PKCE one does not
export TRADESTATION_ACCOUNT_ID=...       # only if the login has several cash or margin accounts
```

```python
from tradewind.live.tradestation import TradeStationAdapter

adapter = TradeStationAdapter()          # SIM: https://sim-api.tradestation.com/v3
adapter.connect()                        # refreshes the token, lists the accounts, says it is experimental
```

The secrets are read from the environment only (never a file, never an argument), shown nowhere
(`repr`, logs and errors carry `***`), and cannot be pickled. The 20-minute access token lives
in memory and is renewed before it expires; nothing is written to disk.

**Production.** `https://api.tradestation.com/v3` is refused unless **both** `live=True` and
`TRADEWIND_TRADESTATION_LIVE=1` are set, and the client you hand the adapter points at it
(`make_client(creds, base_url=LIVE_URL)`). Either alone leaves the adapter on the simulator and
says so. There is no `--broker tradestation` in the daily run.

## What it does

| | |
|---|---|
| Orders | `MKT`, `LMT`, `STP` (`StopMarket`), `STP LMT` (`StopLimit`); `DAY`, `GTC`, `IOC`, `FOK`; whole shares; route `Intelligent` |
| Side | chosen from the position read just before: `BUY`, `SELL`, `SELLSHORT`, `BUYTOCOVER`; an order that would cross zero is refused (send two) |
| Client id | the `OrderConfirmID` (22 characters at most): a deterministic hash of the engine's id. It is **not** returned by the order queries (see below) |
| Account | `CashBalance` and `Equity` of the balances; positions (stocks only) with `AveragePrice`, a short is negative (the documentation says so) |
| Executions | see below |
| Rate limit | 60 calls a minute by default: our own ceiling, under the documented 320 requests per 5 minutes for accounts, orders, balances and positions (a 429 is waited out; `X-RateLimit-Reset` is read as seconds) |

**The order has no client id in the answer.** `OrderConfirmID` "prevents duplicates", but the
order schema of "Get Orders" does not list it. The adapter therefore keeps the broker's
`OrderID` against our id in its state file (**keep `state_path`**) as soon as it has the answer
to the order; an order is "ours" only through that file. After an *ambiguous* failure (a time-out,
a 5xx, an unreadable answer) it looks, in today's orders, for **exactly one** order of an id it
does not know with the same symbol, side, quantity, type and prices, opened in the previous two
minutes: found, the order is acknowledged and remembered; none or several, the order is reported
`UNCONFIRMED` (check the account, do not resend). An order is never sent twice.

**Executions.** The order reports a cumulative executed quantity (`ExecQuantity`) and an average
price (`FilledPrice`), not a list of executions. An execution is the change since the last poll,
priced from the change in the average, named `<order id>@<cumulative quantity>`. Two partial
fills between two polls are one execution at their average. Commissions are reported as 0.

**Statuses.** The documentation groups the codes in four categories; they map as: open codes
(`ACK`, `OPN`, `DON`, `RJC`, ...) working, `FPR` partially filled, `FLL` filled, `CAN`, `OUT`,
`RJR`, `SCN`, `TSC`, `UCH` cancelled, `EXP` expired, `REJ` rejected. `FLP` ("Partial Fill
(UROut)") is filed under *Filled* by the documentation, but its remainder is gone: the adapter
closes it as cancelled, with the quantity executed. An unknown code is an error, never a guess.

## Errors

Every failure ends in a typed `RestError` (with `status`, a scrubbed `body`), a `Rejected`
message or a `Notice`; there is no silent fallback. The error body is
`{"Error": ..., "Message": ...}`: the broker's `Message` is in ours.

| Situation | What you get |
|---|---|
| 401 | the token is renewed once; a second 401 is `RestError(401)`; on connect, a message naming the likely causes |
| 429 | waited out with `Retry-After`, up to `retries` times, then `RestError(429)` (on an order: a `Rejected`, not `UNCONFIRMED`: the broker took nothing) |
| HTTP 200 with `Errors` and no order ("Order failed. Reason: ...") | `Rejected` with TradeStation's text |
| time-out, 5xx or unreadable answer on an order, or an answer with several `OrderID`s | **never resent**: the match above; found: acknowledged; else `Rejected` marked `UNCONFIRMED` |
| JSON that is not the documented shape (`TradeStationFormatError`) | on a read, a `Notice` or a down `Connection` with no figures; on an order, as above |
| unknown order status | `TradeStationFormatError` |

## What to check on your SIM account

The documentation is silent on these points. Tell us:

- **whether the order queries ever echo the `OrderConfirmID`** (no field is documented): if they
  do, recovery after an ambiguous failure can become exact;
- **what a repeated `OrderConfirmID` answers** (the documentation says it prevents duplicates,
  not how it answers): a replay of an order this state file already knows is followed (never
  reported as a rejection); an error that says "duplicate" is matched against today's orders as
  after an ambiguous failure. The wording "duplicate" is an assumption: tell us the real one;
- the quota of your key (`X-RateLimit-Limit` and `-Remaining` headers) against `make_client(rate_limit=...)`;
- whether whole shares are the only quantity accepted (fractional orders are not written here);
- how long the SIM keeps orders in `historicalorders` (the documentation warns that SIM history
  is shorter than live), which bounds a full sync;
- whether `Equity` and `CashBalance` mean on a margin account what the snapshot assumes (cash and
  net liquidation value);
- the order `Status` codes you see in practice against the table above (`FLP`, `RJC`).

## Known limits (found in review)

- **A restart mid-fill.** The running totals that price executions are kept in memory, not in the
  state file. If an order fills further while the process is down, the full sync re-reports it at its
  new cumulative quantity and the engine can count the shares already reported twice: after a restart,
  reconcile against the account before trusting the executions of a partly filled order.
- **An order that is no longer returned** (a day order of a previous day, or one the broker has
  dropped) stays working until you close it: the adapter does not search older history for it.

## What it does not cover

- Options and multi-leg orders, brackets/OCO/OSO, activation rules, trailing stops, extended
  hours (the `Plus` durations), futures and futures accounts (refused at connect).
- Market data (prices come from the PWB data API), the order and position streams, margin calls.
- The daily run (`--broker tradestation` is not offered).
- Several accounts at once; accounts not in USD.
