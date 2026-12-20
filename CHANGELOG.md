# Changelog

Tradewind follows strict semantic versioning from 1.0; before 1.0 a minor version may break the
compatible API, and every such break is listed here and in `docs/migrating-from-backtrader.md`.

## 0.3.0 (2026-12-20)

Gaps with QuantConnect Lean that the PWB catalogue needs. Everything is opt-in: a run that
asks for none of it is unchanged.

**Honest label: the new features are validated by the test suite (trailing stops also against
behaviour observed on the oracle). No catalogue strategy has been ported to them yet. Existing
runs are unchanged: six catalogue cards, end to end.**

### Added

- `broker.set_cash_interest(rate)`: interest on idle cash from a rate series (or a constant),
  per currency.
- `broker.set_leverage` (margin and lot sizes), `set_financing` (carry / rollover) and
  `set_funding` (perpetual funding), for forex and crypto perpetuals.
- `adddata` (and `add_options`) during a run: universe members and option contracts loaded
  when needed.
- American options: `self.exercise(data)`, an opt-in `EarlyAssignment` rule for short
  contracts, and `options.american_price` (binomial tree).
- `LSE`, `XETRA` and `EURONEXT` calendars.
- `optstrategy`: a parameter grid, run sequentially.
- `StopTrail` and `StopTrailLimit` orders fill, with `trailamount` / `trailpercent`, as observed
  on the oracle (spec/02, "Trailing stops"); they used to raise at the fill.

## 0.2.2 (2026-12-19)

OANDA joins; Kraken is checked without an account.

**Honest label: adapters validated against public specifications and simulated servers only; no
live broker session.** No account, no key, no order and no authenticated call to any broker was
involved. Interactive Brokers (paper, daily) is still the only broker proven in real.

### Added

- OANDA v20 (forex, metals, CFDs): `tradewind.live.oanda.OandaAdapter`. Practice by default;
  production needs `live=True` **and** `TRADEWIND_OANDA_LIVE=1` (double lock). Experimental.
- Kraken and OANDA checked against OANDA's Swagger file and Kraken's OpenAPI file, and against
  simulated servers (`tests/test_spec_*`, `tests/test_sim_*`, `tests/test_property_*`). The OANDA
  and Kraken specifications are part of the weekly `broker-specs` CI job.

### Fixed

- Kraken: a 5xx or 408 answer is ambiguous whatever its body; an order whose answer did not
  arrive, or whose `cl_ord_id` Kraken already holds, is looked up by that id (open, then closed
  orders) instead of being reported rejected, and is never sent again.
- Kraken: `W...` entries of an answer are warnings, not refusals; a key refused (`EAPI:Invalid
  key`, `Invalid signature`, HTTP 401/403) stops the session once; `EService: Throttled`, 429,
  408 and 5xx on reads are waited out and asked again (`Retry-After` honoured); the resync reads
  every page of the trade history; redirects are never followed (the key would go with them); a
  failed balance check is a local refusal, not an exception out of `place`; a missing limit or
  stop price is a `ValueError`; float noise no longer costs a satoshi.
- Alpaca: a quantity or price too large for a decimal is refused instead of raising
  `decimal.InvalidOperation` out of `place`.
- The shared contract validator is strict: it fails on any undeclared query parameter (every
  adapter passes). The shared REST client reads OANDA's `errorMessage` in error bodies.

### Changed (behaviour)

- Kraken: a buy limit price is rounded **down** to the tick and a sell limit price **up** (it was
  rounded to the nearest tick, so a buy limit could rise above the price given).
- Kraken: after a read refused for the key, **including a missing permission on one function**
  (`EGeneral:Permission denied`), the whole session stays stopped until an explicit `connect()`.
- `kraken.urllib_transport` is unchanged (it still returns `(status, text)`); `KrakenREST`
  itself now defaults to the shared transport (an `HttpResponse` with headers, no redirects). A
  custom two-value transport still works.

## 0.2.1 (2026-12-18)

Broker adapters checked without an account: against the brokers' published API descriptions and
against simulated servers built from them.

**Honest label: adapters validated against public specifications and simulated servers only; no
live broker session.** No account, no key, no order and no authenticated call to any broker was
involved. Adapters remain experimental; Interactive Brokers (paper, daily) is still the only
broker proven in real.

### Changed (behaviour)

- After a read refused with HTTP 401/403 in the middle of a session, the session stays **stopped**
  until an explicit `connect()` (it used to poll again at every drain), and the `Connection`
  message changes: `connected=False`, `code` is the HTTP status (it was 0), and the text says the
  credentials were refused. A 403 on a read that is not about the key (a missing right on one
  endpoint) stops the whole session too. Users of 0.2.0 who relied on a later poll recovering by
  itself must reconnect.

### Fixed

- Alpaca: an order sent again with a `client_order_id` the broker already holds (a restart, a retry
  after a time-out) is followed, not reported as rejected.
- TradeStation: same for a repeated `OrderConfirmID`, for the same order only.
- A key refused in the middle of a session (HTTP 401/403) stops the session with one `Connection`
  message instead of failing at every poll.
- Alpaca: limit and stop prices are put on the documented price increment (buy limit rounded down,
  sell limit rounded up, stop to the nearest); quantities and prices are sent as plain decimals
  (never `5e-05`), quantities to 9 decimals; recovery after an ambiguous failure uses
  `GET /v2/orders:by_client_order_id`; fractional limit and stop orders are allowed (`day`).
- TradeStation: prices as plain decimals.
- Tests: three full-sync tests (Public, Tradier, Webull) no longer depend on the wall clock; Alpaca
  fixtures are now valid by the published description.

### Added

- `tools/fetch_broker_specs.py` and tests `test_spec_*`, `test_sim_*`, `test_property_brokers`.
- `tests/test_live_guards.py`: the double lock of production for the eleven REST adapters.
- A non-blocking weekly CI job (`broker-specs.yml`) that fetches the public descriptions, compares
  their SHA-256 and runs the contract tests.

## 0.2.0 (2026-12-17)

Live trading opens to other brokers. Backtests are unchanged; Interactive Brokers and Kraken are
unchanged.

**Honest label: adapters tested on fixtures only; no live broker session.** Interactive Brokers
(paper, daily) is the only broker proven in real. Every adapter added here (Alpaca, Tradier,
Binance spot, Coinbase Advanced Trade, Bybit V5, Tastytrade, Bitfinex, dYdX v4, TradeStation,
Webull, Public, generic FIX) is written from the broker's public documentation and tested on
hand-written answers; none has been run against a real or sandbox account (sandbox keys were not
provided). A session on Alpaca paper comes first when keys exist. Charles Schwab is not
implemented: its specification is public only to a logged-in developer account.

### Added

- `tradewind.live.rest`: what the REST broker adapters share, on the standard library only. A
  client with an injectable transport (so tests answer from fixtures), a rate limiter and
  retries (a 429 is waited out honouring `Retry-After`; a read is retried on a 5xx or a network
  error; an order is never retried), pluggable authentication (`HeaderAuth` for a key and a
  secret, `HmacAuth` for a computed signature, `OAuth2Auth` for a refreshable bearer token),
  `SecretSet` (redacted, scrubbed from every error and log line, never pickled), `ModeGuard`
  (paper or sandbox by default; a production endpoint needs `live=True` **and**
  `TRADEWIND_<BROKER>_LIVE=1`) and `RestBrokerAdapter`, the base of an adapter (queue,
  acknowledgements, executions deduplicated, cancellations, snapshot, risk limits, state file).
- `tests/broker_contract.py`: the contract every broker adapter must pass, run on an in-memory
  venue with no network and no key (paper by default, two keys for production, signed
  executions reported once, a refusal is a message, an order is never sent twice, no secret
  anywhere).
- `tradewind.live.alpaca.AlpacaAdapter` and `--broker alpaca` in the daily run: US stocks, ETFs
  and crypto on an Alpaca **paper** account; REST polling, and the `trade_updates` WebSocket
  with `pip install tradewind[alpaca]` (`stream=True`). **Experimental**: written from Alpaca's
  documentation, tested on hand-written answers, never run against the real broker. The daily
  run is paper only (no live option on the command line); the adapter accepts the production
  URL only with `live=True` and `TRADEWIND_ALPACA_LIVE=1`.
- `tradewind.live.tradier.TradierAdapter` (`docs/brokers/tradier.md`): US stocks and ETFs on a
  Tradier **sandbox** account, by REST polling; the side (`sell_short`, `buy_to_cover`) chosen
  from the position, the quota answer (HTTP 400) waited out on a read and a refusal on an order,
  executions priced from the average fill price. **Experimental**: written from Tradier's
  documentation, tested on hand-written answers, never run against Tradier or its sandbox. No
  `--broker tradier` in the daily run (no opening-auction duration).
- `tradewind.live.binance.BinanceAdapter` (`docs/brokers/binance.md`): crypto **spot** on a Binance
  **testnet** account, by REST polling; HMAC SHA256 signed queries (the documented example is a
  test), lot and tick rounding, balances as positions, a 418 never retried, commissions priced
  in the quote asset. **Experimental**: written from Binance's documentation, tested on
  hand-written answers, never run against Binance or its testnet. No `--broker binance` in the
  daily run.
- `tradewind.live.coinbase.CoinbaseAdapter` (`docs/brokers/coinbase.md`): crypto **spot** on
  Coinbase Advanced Trade; a fresh ES256 JWT per request (`pip install tradewind[coinbase]`),
  sizes and prices on the product's increments, balances as positions, adjusted fills reported
  not applied. Coinbase has no paper account: the default is its static sandbox, and anything
  real needs `live=True` and `TRADEWIND_COINBASE_LIVE=1`. **Experimental**: written from the
  documentation read on 2026-12-13, tested on hand-written answers, never run against Coinbase.
- `tradewind.live.bybit.BybitAdapter` (`docs/brokers/bybit.md`): crypto **spot** on a Bybit
  unified account (V5), **testnet** by default (demo trading accepted); signed headers, the
  `retCode` envelope read (10006 waited out on a read, a refusal on an order), lot and tick
  rounding, balances as positions, executions in seven-day windows. **Experimental**: written
  from the documentation read on 2026-12-13, tested on hand-written answers, never run against Bybit.
- `tradewind.live.tastytrade.TastytradeAdapter` (`docs/brokers/tastytrade.md`): US stocks and
  ETFs on a Tastytrade **sandbox** account (`api.cert.tastyworks.com`); OAuth2 refresh with a
  JSON body and a 15-minute token, the required `User-Agent`, the opening or closing action
  chosen from the position, executions from the order's fills, recovery by
  `external-identifier` (which the API does not deduplicate). **Experimental**: written from the
  documentation read on 2026-12-13, tested on hand-written answers, never run against Tastytrade.
- `OAuth2Auth`: `json_body=` (a token request as JSON), `default_expires=` (when the answer has no
  `expires_in`), and the client's headers on the token call (a required `User-Agent`); error
  text read from a nested `{"error": {"message", "errors": [...]}}` as well.
- `tradewind.live.bitfinex.BitfinexAdapter` (`docs/brokers/bitfinex.md`): crypto **spot** on a
  Bitfinex exchange wallet (REST v2). Paper trading is a sub-account on the production host, so
  the guard is on the key: only a key whose user info says `PPT_ENABLED` trades without
  `live=True` and `TRADEWIND_BITFINEX_LIVE=1`. HMAC SHA384 with a strictly increasing nonce,
  integer `cid` kept in the state file, statuses read from the glossary's texts. **Experimental**:
  written from the documentation read on 2026-12-13, tested on hand-written answers, never run
  against Bitfinex.
- `tradewind.live.dydx.DydxAdapter` (`docs/brokers/dydx.md`): dYdX v4 perpetuals, the indexer read
  by REST (**testnet** by default) and orders placed through an `OrderNode` you supply: dYdX has
  no API key, an order is a wallet-signed transaction, and its format is documented only through
  dYdX's own client, so the signing stays outside Tradewind (no wallet secret in the adapter).
  Long-term limit orders only. **Experimental**: written from the documentation read on
  2026-12-13, tested on hand-written answers, never run against dYdX.
- `tradewind.live.tradestation.TradeStationAdapter` (`docs/brokers/tradestation.md`): US stocks and
  ETFs on TradeStation's v3 API, the **SIM** by default (`sim-api.tradestation.com`); OAuth2 with a
  refresh token (a 20-minute access token), the side (`BUY`, `SELL`, `SELLSHORT`, `BUYTOCOVER`)
  chosen from the position, executions from the order's cumulative quantity and average price.
  The order queries do not return the `OrderConfirmID`: an order is "ours" through the state file,
  and after an ambiguous failure it is found only if exactly one order matches, else `UNCONFIRMED`.
  **Experimental**: written from the OpenAPI specification the documentation site publishes, read on
  2026-12-15, tested on hand-written answers, never run against TradeStation or its SIM.
- `tradewind.live.webull.WebullAdapter` (`docs/brokers/webull.md`): US stocks and ETFs on Webull's
  OpenAPI Trading API, the **test environment** by default (`api.sandbox.webull.com`); every request
  signed with HMAC-SHA256 as the "Signature" page describes (checked on its worked example, the App
  Secret never sent), an optional verified 2FA token, orders found again by `client_order_id`.
  **Experimental**: written from the documentation read on 2026-12-15, tested on hand-written
  answers, never run against Webull or its test environment.
- `tradewind.live.public.PublicAdapter` (`docs/brokers/public.md`): US stocks and ETFs on the Public
  API. Public documents **no paper environment**, so the adapter is read-and-preview by default
  (`preview()` calls the broker's preflight endpoint; `place` is refused) and trades only with
  `live=True` and `TRADEWIND_PUBLIC_LIVE=1`; secret key exchanged for a bearer token, `orderId` a
  deterministic UUID (the deduplication key), executions from the order's `trades`. **Experimental**:
  written from the documentation and the official SDK's models read on 2026-12-15, tested on
  hand-written answers, never run against Public.
- `tradewind.live.fix.FixAdapter` and `tradewind.live.fixwire` (`docs/brokers/fix.md`): a generic
  FIX adapter (4.2, 4.4, FIXT 1.1 with FIX 5.0 SP2) with **no FIX engine and no socket**: the
  tag=value encoding (`BodyLength`, `CheckSum`), the initiator's session layer (Logon, Heartbeat,
  TestRequest, ResendRequest, SequenceReset gap fill and reset, Reject, Logout; sequence numbers
  kept in a file; a lost `NewOrderSingle` is gap-filled, never resent) and `NewOrderSingle`,
  `OrderCancelRequest`, `ExecutionReport` and `OrderCancelReject`, over a `FixTransport` **you**
  supply. A session you call `paper` is the default; `live` needs `live=True` and
  `TRADEWIND_FIX_LIVE=1`; `FIX_USERNAME` and `FIX_PASSWORD` come from the environment.
  **Experimental**: written from the public specification as mirrored by OnixS's FIX dictionary,
  read on 2026-12-15, tested on exchanges written by hand, never run against a counterparty.
  Charles Schwab stays unwritten: its Trader API specification is behind a developer login.
- `RestBrokerAdapter.drain` queues the `Notice` messages an adapter's `receive` returns.
- Tradier, after re-reading its documentation: the orders listing asks 1000 a page (the default
  is 25) and reads the next pages; `pending_cancel` and `cancelled` are known statuses; the
  plain-text quota answer and its expiry are read; an `errors` body in a 200 answer to an order
  is a refusal (after a lookup by `tag`), no longer `UNCONFIRMED`.
- `RestClient`: a `form=` body (`application/x-www-form-urlencoded`), an authenticator may
  rewrite the prepared request's `url` and `body` (a signature appended to the query), and the
  error text is read from `msg`, `fault.faultstring` and `errors.error` as well as `message`.
- `docs/brokers.md`: the status of every broker of the plan ("tested on fixtures, not proven in
  real" for each adapter written) and the list of those **not written because their documentation
  could not be obtained** on 2026-12-13 (Charles Schwab, TradeStation, Webull, Public, the generic
  FIX connector), with the pages tried and why they could not be used.
- `docs/brokers.md`: the plan for the other brokers (Tradier, Public, Webull, Charles Schwab,
  TradeStation, Tastytrade, Binance, Bybit, Coinbase, Bitfinex, dYdX, then FIX: a generic
  adapter and, on request, Bloomberg EMSX, Trading Technologies, Wolverine, Clear Street, SS&C
  Eze): API, authentication, asset classes, paper environment, effort, risk, order of work.

### Changed

- `tradewind.tearsheets`: a one-time `UserWarning` when an installed tear-sheet library has a known,
  reported upstream defect: pyfolio-reloaded <= 0.10.3 (bootstrap alpha and beta pair returns and
  benchmark by position, not by date; rolling beta uses one observation too many),
  empyrical-reloaded <= 0.7.3 (`gpd_risk_estimates` tail risk several times too large),
  alphalens-reloaded <= 0.5.1 (`factor_weights(equal_weight=True)` can turn a dollar-neutral
  portfolio fully long or short). Fixes are merged upstream and not all released. These libraries
  only draw the optional tear sheets; no figure of tradewind itself depends on them.

### Order safety (adversarial review of the 0.2.0 draft)

- The default transport no longer follows redirects (the key and secret headers would have
  followed them, to any host, production included); a stream that breaks mid-answer is a network
  error, not an exception; secrets are scrubbed before an error text is cut.
- An order whose answer cannot be used (a 2xx that is not JSON or not an object, a 3xx, a 408, a
  broken stream) is **ambiguous** like a 5xx: looked up by `client_order_id`, never resent, and
  reported as `UNCONFIRMED` when not found. The guard is checked again before every order.
- Recovery accepts the order found only if it is the same order (symbol, side, quantity): an id
  used before is not taken for the new one. Executions listed for a working order are kept only
  if they belong to it. A filled, cancelled or expired order stays working until the executions
  it reports have been seen. Our working orders are recognised after a lost state file
  (`twa-`, `tw-` ids, `own_prefixes`).
- Daily run: an empty `--alpaca-allowed` refuses every order (it was "no list"); a non-finite or
  negative `--alpaca-max-order` and a non-finite quantity are refused.

## 0.1.1

### Fixed

- `pwb` fresh-price source: requests now carry a `tradewind/<version>` user agent. The data API's CDN
  refused the default `Python-urllib` agent with a 403 (error 1010), so `PwbDaily.check()` failed on a
  valid admin key.

## 0.1.0

Live daily run: Tradewind talks to no data provider any more. The fresh prices' external
daily-bars source is the PWB data API (`pwb`, shipped), or another source behind the same
interface; backtests are unchanged.

### Changed (breaking)

- The daily-bars client that `tradewind.live.daily.fresh` shipped is removed, with its
  environment variables (the provider's key among them). Its successor is the shipped source
  `pwb` (`tradewind.live.daily.pwb_source.PwbDaily`): `--fresh-prices ibkr,pwb` asks the PWB
  data API (`GET /v1/prices/daily`, `/v1/prices/listing`) with the account's `PWB_API_KEY`;
  the data API asks its provider, with the same requests, rate, retries and session rule as
  0.0.x. The route serves admin accounts only for now: another key, or none, stops the run
  before any strategy with the reason. **Migrating**: `--fresh-prices ibkr,pwb` /
  `fresh_prices: ibkr,pwb` instead of the former name, `PWB_API_KEY` in the run's environment;
  on the same provider answers the run completes the same frames, with the same causes, report
  and strict-mode message, the source named `PWB` (`tests/test_live_pwb_source.py`). The day's
  cache is a new folder (`PWB_EQUITY`, `PWB_FX`, `PWB_CRYPTO`, `PWB_LISTING.json`).
- A source is anything implementing `tradewind.live.daily.sources.DailySource`, found by the
  name `fresh_prices` / `--fresh-prices` lists: `pwb` (shipped), an entry point of the group
  `tradewind.price_sources`, or `TRADEWIND_PRICE_SOURCE=NAME=package.module:Factory` (both win
  over the shipped name). A name no source has is refused before anything runs, and so is a
  source the strategies' `python` does not find (the run asks it once, before any strategy,
  rather than failing every sleeve).
- `fresh_prices` has no default source any more: without an external source, the symbols IB,
  Kraken and the public series do not serve stay stale.
- `fresh_close_grace`: the keys for the external source alone are `source_equity` /
  `source_fx` (`sources.source_grace`).
- `FreshPrices(client=None)` is valid (no external source); the boolean field that switched the
  removed client on is removed (`client=None` instead). The
  worker summary has `source` and `source_label`; `crosscheck` entries name the other close
  `source`. `ib_prices.summarize(served, stale, source=, label=)` and `universe(folders=)`
  take the external source's name, label and cache folders; `providers.FRESH_SOURCES` is
  removed (`sources.BUILTIN_SOURCES`, `sources.available()`).
- `corporate.PWB_LISTING_STATUS` is `Stocks-Daily-ListingStatus`; another repository with the
  same columns: `pwb_corporate_actions(listing_dataset=)` or `TRADEWIND_LISTING_STATUS_DATASET`.
  A listing table the Hub does not serve raises `LookupError` naming both (or
  `delistings=False`), never a silent read without delistings. The live daily run does not read
  it.

### Added

- `tradewind.live.daily.pwb_source`: `PwbDaily` (`check`, `daily`, `cached`, `listing`),
  `PWB_API_KEY`, `TRADEWIND_PWB_API_URL`. A data API out of reach or too slow never holds the
  run: 520-524 and time-outs are asked again, then the data API is taken as out of reach for
  `down_for` seconds (600) across the session's workers (`PWB_UNREACHABLE.json`), and the other
  symbols go stale at once with that reason.
- `tradewind.live.daily.sources`: `DailySource`, `FetchError`, `register`, `resolve`,
  `available`, `external`, `source_grace`, `SHIPPED_SOURCES`.

## 0.0.9 (unreleased)

Backtests: a new, opt-in margin account; the default (oracle) account is unchanged.

### Added

- `broker.set_margin("reg_t", benchmarks=..., schedules=...)` (`tradewind.margin`): a Reg T
  margin account on top of the oracle's models. An order the cash check refuses -- a buy queued
  ahead of the sale that funds it at the same open, a book above 100 % long -- is financed
  while `equity − initial margin` stays non-negative (50 % long, 50 % short: buying power =
  equity / 50 %, a short needing 150 %), the sales of the same batch counted; beyond, it is
  refused with the cause `reg_t_limit`. Maintenance call at 25 % of the long value plus 30 % of
  the short value (`RegTMarginCall`). A debit pays interest each calendar day at a reference
  rate series plus the tiered spread of `IBKR_PRO` (IBKR Pro, USD and EUR, read on IB's public
  page on 2026-12-10), ACT/360, floor 0.75 %, in the account currency (`MarginInterest`,
  `MarginSchedule`, `RateSeries`). `broker.margin_report()`: the largest debit, the interest,
  the days in debit, the orders financed, the Reg T refusals, the margin calls.
- `set_margin("cash")` (`CashAccountBuyingPower`): a broker's cash account. The oracle, as
  backtrader, carries the cash of a refused order in the batch's running cash, so one purchase
  beyond the cash refuses every purchase behind it at the same open. Here only that order is
  refused, whole (as at Interactive Brokers), each order after it is checked against the cash
  really left, and the sales still queued at the same open are counted first, at the check
  and at the fill. A run the oracle never refuses is the oracle's run bit for bit.
  `set_margin("oracle")` restores the default account, carry included (the oracle tests
  compare it to backtrader).
- A run the cash check never refuses and never leaves in debit is the oracle's run bit for bit
  under `set_margin("reg_t")` (`tests/test_margin.py`, long and long-short books on the array
  paths).

## 0.0.8 (2026-12-10)

Live paper trading only; backtests are unchanged.

### Fixed

- Live IBKR (`IBPaperAccount`): a forex position is read from the cash balance of its currency
  only (`CashBalance`). `XXXUSD` is the balance in `XXX`, in units of `XXX`, long `XXX`
  positive (inverted pairs too: `JPYUSD` is the yen held); USD and the account's base currency
  are never read from a balance (the base currency's own pair still comes from the orders
  journal). A pair IB lists as a `CASH` position in `positions()` is ignored and named in the
  report: on 10 Dec. 2026 the paper account (EUR) listed there the morning's unwinding orders
  (`AUD.USD -73 153`, `USD.CHF -111 633`, `EUR.USD -61 039`...) while the balances were back
  near 0. 0.0.6 and 0.0.7 let such a pair win over the balance: gross exposure 0.45 x NAV instead
  of 0.20, and a false `fills_mismatch` on nine positions.

## 0.0.7 (2026-12-09)

One pull request merged on `main` since 0.0.6, on live paper trading: #74 (the `tracking_gap`
alert compared in the account's base currency). Backtests are unchanged.

### Fixed

- Live paper trading: the `tracking_gap` alert compares the gap to the backtest in the account's
  base currency (`base_currency` of the currency policy, else the account's currency), as
  `gap_cum_base` / `nav_base`, not in USD. An EUR account under `hedged` raised it every evening
  on a USD gap of -1.08 % of the NAV that is the translation of the EUR it keeps; in EUR the gap
  was +0.11 %. The USD gap is still given in the alert's message, the summary line and the
  report; `tracking.csv` is unchanged (its base columns were already there).

## 0.0.6 (Dec 2026)

Two pull requests merged on `main` since 0.0.5, both on live paper trading: #71 (a day that
cannot hang) and #72 (IBKR forex positions read from the cash balances, the forex guard and the
orders journal). Backtests are unchanged.

### Fixed

- Live paper trading, IBKR: a forex position is read from the account's cash balance in the
  currency when IB reports no `CASH` position for the pair (the paper account reports none).
  Before, the runner read 0 every evening and sent the whole forex target again: the exposure
  piled up one layer per session (1-3 Dec. 2026). The account's own currency pair (`EURUSD` on an
  account in EUR) is read from the runner's executions, journalled in `ib_orders.jsonl`; a pair
  held before that journal needs one `opening` line (spec/07 § 7.4).
- The orders journal never stops a session and never reads 0 by default: a last line without its
  line feed is read, an unreadable line is set aside with its number (alert
  `orders_journal_corrupt`, the pair it concerns refused until a `reset` line), and a new record
  always starts on its own line. An order IDEALPRO rejects is `done` at once and does not block its
  pair. A currency balance under 100 USD (or `min_order_notional`) is dust: no position, no order.

### Added

- Live paper trading: a sleeve's worker is stopped after `worker_timeout_minutes` (45; was a fixed
  4 hours) and the sleeves not run by `session_deadline_minutes` (180) are in error without
  running, with the alerts `worker_timeout` and `session_deadline`; both are options of the
  meta-portfolio and of the session's command line. Each worker writes an unbuffered log per sleeve
  (`logs/workers/`) and dumps its stacks a minute before it is stopped. A SIGTERM marks the
  session `failed` and writes the report instead of leaving it `running`.
- A guard before every forex order: an order whose position cannot be read (a balance in the
  currency while the position reads 0, the account's own pair unknown to the journal) is refused
  with the alert `fx_position_unreadable`; the other orders are sent.
- `ib_orders.jsonl`: the orders sent with IB's order id, the forex executions (journalled while
  sending, the send now waits for them), and at each start the runner's orders IB reports done
  since, with their status and IB's reason when it gives one; one done with nothing filled raises
  `orders_unfilled` (spec/07 § 7.5).

## 0.0.5 (Dec 2026)

Three pull requests merged on `main` since 0.0.4 (#67, #68, #69). A run whose feeds all start with a
value, and that declares no extra feed line, is unchanged bit for bit.

### Added

- Live paper trading reads 10-year sovereign yields for Germany, Canada, Japan and the United
  Kingdom from public central-bank and finance-ministry series (no key), spliced to the catalogue's
  last point; Switzerland and Australia stay `no_source`. When IB refuses VIX levels, the public
  VIXCLS series then the CBOE file are tried (#69).

### Fixed

- The recursive smoothings start on a series' first value: `EMA` (and `MACD`, built on it),
  `RSI` and `ATR` seeded on the NaN in front of a late series (a feed listed after the start
  of the panel, once pwb-toolbox stops back-filling it) and stayed NaN for the whole run, or,
  for the RSI, counted those bars as no move. They are now NaN up to the first bar with a
  value, then exactly the indicator of the series that starts on that bar, valid after
  `period` values, computed from past bars only. A series whose first bar has a value is
  unchanged bit for bit. Also fixes an `EMA` or `RSI` of another indicator (NaN before its
  minimum period): the EMA was NaN for the whole run, the RSI seeded on zeros; both are now
  the oracle's bit for bit. A NaN after the first value is carried as before (#68).

### New (opt-in)

- Feeds take the lines a subclass declares, as in backtrader: `class F(PandasData): lines =
  ("nominal",); params = (("nominal", "nominal_close"),)` gives `data.nominal` (#67). A line
  without a parameter reads the column of its own name; a missing column is NaN. The broker
  still fills on OHLC only, so a run without declared lines is unchanged.
  `tradewind.feeds.EXTRA_LINES` tells a Tradewind that has it (read by pwb's
  `NominalPandasData`, paperswithbacktest/pwb-toolbox).

## 0.0.4 (30 Nov 2026)

Three pull requests merged on `main` since 0.0.3 (#62 to #64). The defaults are unchanged: with
`ModelSet.oracle()`, `tools/nav_parity.py` gives 83 runs (12 129 marks, 40 175 orders)
identical bit for bit to 0.0.3, and the similarity gate passes (19 allowed, 0 new).

### New (opt-in)

- Options as derivatives (#62, spec/14): strategy-based margin of short options
  (`OptionMargin`, through `add_options(..., margin=)`), covers by the underlying and spread
  offsets (`account_requirement`), all-or-none option spreads (`option_spread`), a daily
  margin call at phase 9 (`broker.option_margin`, `OptionMarginCall`, liquidate or record);
  options on futures (`add_options` on a `FutureData`, exercise and assignment deliver
  futures at the strike); AM settlement at the next open (`settle_at="open"`); the cost of a
  futures roll charged per contract from a cost table.

### Fixes

- `broker.set_models(feed, fee=...)` on a futures contract kept no `FuturesMargin` and
  checked orders against the full notional; it now keeps the kind's buying power (#62).
- `RollOnVolume` steps on volume only from the nearest live contract of the cycle (#63): on SOFR
  and fed funds strips, busiest years out, it walked the front out to 2031 (spec/09 § 6.3).
- `LIQUID_CYCLES`: `NIY` (yen-denominated Nikkei) rolls through H M U Z, as `NKD` (#64); it rolled
  through every month and passed through the serial January in each December roll.

## 0.0.3 (30 Nov 2026)

Everything merged on `main` since 0.0.2 (pull requests #10 to #60). With the default models
(`ModelSet.oracle()`), runs stay those of the reference engine: the corpus oracle's CI subset
is identical (40/40), and every divergence the parity campaign on pwb-toolbox 0.1.54 has found
is explained (`parity_0154_divergences.md`): on 4 680 of the 4 954 catalogue strategies
measured when this release was cut (read on the data host on 30 Nov at 07:00 UTC: 411
bit-identical, 4 135 within tolerance, 98 failing on both engines, 11 on backtrader only;
campaign still running, Édouard's decision of 29 Nov not
to wait for it), 22 divergences and 3 errors, of which 11 were Tradewind defects, all fixed
(#48, #49, #55); the others are unseeded strategies, a solver under a time limit, decisions
taken on a one- or two-ulp difference of the marked value, and two harness time-outs.
**This is the engine pwb-toolbox 0.1.56 runs by default.**

### Compatibility with the backtrader API

- `Cerebro` is now `Engine`; `Cerebro` stays a permanent alias and `tradewind.cerebro` an
  import path (#15).
- Missing surface of the catalogue: `broker._get_value`, `SumN`, `DivByZero`, `Mean`,
  `PctChange`, bracket orders, `positionbyname` (#25); cheat-on-open, OCO orders, `valid`
  dates, timers on the strategy's clock, delayed lines, `runstop` (#50).
- Parity fixes learned from the corpus, each with a black-box probe: `addminperiod` on a
  strategy, child and inert indicators, true range, the short fill re-check (#14); slippage
  flags and bounds, order equality, indicator `_owner`, self-bound lines, levered mark at a
  close <= 0 (#27); `line.get` slices, a feed compares by its close (#29); `created.price`
  defaults to the close, an input-less indicator follows its owner's first feed (#48);
  `_nextforce` turns the runonce pre-pass off (#49); `get_value` of several feeds (#55).
- The strategies' progress bars are closed at the end of a run (exit 139 on CPython 3.13) (#57).

### Speed

- Shared feed cursors, indicators that follow their feed, notifications built only when
  listened to (#16); the broker accepts and fills a bar's batch on arrays (#33). Bit for bit
  the same results. See `docs/performance.md`.

### New (opt-in, the defaults are unchanged)

- Exchange calendars (NYSE, Nasdaq, CME, crypto), exchange clock, run fingerprint (#17).
- Realistic models per security and several currencies (`CashBook`) (#21); point-in-time
  universes and corporate actions (#22).
- Typed strategy API (`TypedStrategy`) and Lean-level run statistics (#20).
- Intraday consolidators, bounded minute loader, splits; listed options: chains,
  Black-Scholes-Merton, implied volatility, expiry and assignment (#19).
- Futures: contracts, margin per contract, daily settlement, forced close at expiry, explicit
  rolls, continuous series (#54); rolls through each root's liquid cycle (#56); several
  contracts of one root at once (ranks, `Roller` legs, calendar spreads) (#58).
- Native plots, pyfolio and alphalens tear sheets (#28).
- Live trading: Interactive Brokers behind a `BrokerAdapter` (#18); the daily paper run of a
  meta-portfolio and its reports (#30-#32, #36-#38, #40-#45, #51-#53); Kraken spot (#46).

### Tooling and documentation

- Documentation site and user guide (#13, #23, #26); similarity gate in CI and in the release
  workflow (#11, #12); the corpus oracle harness and reference set v1 (#34); the reference
  benchmark against backtrader (#35; time, memory and bar-by-bar equality on the five-security
  case, #59); spec/12, the default-engine switch (#47); the release's end-to-end test
  (`tools/release/e2e.py`, #59); clean-room journal rows for #28, #30-#32, #36-#38, #51-#53
  (#60).

## 0.0.2 (8 Nov 2026)

First release of the engine: the compatible API on daily bars, the interfaces of spec/05
(`Security`, `CashBook`, the eight pluggable models, clock, event bus), identical to the
oracle on the synthetic probes and on the 804 corpus strategies of the 0.1.45 parity pass
(the last one draws unseeded random numbers; identical once seeded).

## 0.0.1 (31 Oct 2026)

Name reservation on PyPI.
