# Other brokers: the toolkit, Alpaca, and the plan

!!! warning "Experimental, paper by default, never validated against a real broker"
    Tradewind talks to Interactive Brokers (`ib_async`) and Kraken. From 0.2.0 it opens to
    other brokers, by the same rule for each: the adapter is written **from the broker's public
    documentation**, tested **only on answers written by hand from that documentation**, and
    says so (`status = "experimental"`, a `Notice` when it connects). Nobody at Papers With
    Backtest holds an account at these brokers, uses their keys or sends them an order. Your
    keys and your accounts are yours: run an adapter on a paper or sandbox account first, and
    tell us what differs from the documentation (that is how an adapter stops being
    experimental).

## Status of each broker

"Tested on fixtures" means: the adapter passes the contract suite and its own tests on answers
**written by hand from the broker's documentation**. It does **not** mean it works against the
real broker: **no adapter below has ever been run against a real account, a paper account or a
sandbox**, because nobody at Papers With Backtest holds one. An adapter stops being experimental
only when a user has run it on a paper or sandbox account and reported back.

| Broker | Adapter | Status | Environment by default | Daily run | Page |
|---|---|---|---|---|---|
| Interactive Brokers | `ibkr` | the original adapter (see its page for what has been run) | paper | `--broker ibkr` | [live-paper](live-paper.md) |
| Kraken | `kraken` | the original adapter (see its page for what has been run) | paper | `--broker kraken` | [live-kraken](live-kraken.md) |
| Alpaca | `alpaca` | tested on fixtures, **not proven in real** | paper | `--broker alpaca` (paper only) | below |
| Tradier | `tradier` | tested on fixtures, **not proven in real** | sandbox | none | [Tradier](brokers/tradier.md) |
| Binance (spot) | `binance` | tested on fixtures, **not proven in real** | testnet | none | [Binance](brokers/binance.md) |
| Coinbase Advanced Trade (spot) | `coinbase` | tested on fixtures, **not proven in real** | static sandbox (no paper account: two keys for anything real) | none | [Coinbase](brokers/coinbase.md) |
| Bybit (spot) | `bybit` | tested on fixtures, **not proven in real** | testnet (demo trading accepted) | none | [Bybit](brokers/bybit.md) |
| Tastytrade | `tastytrade` | tested on fixtures, **not proven in real** | sandbox (`api.cert.tastyworks.com`) | none | [Tastytrade](brokers/tastytrade.md) |
| Bitfinex (exchange wallet) | `bitfinex` | tested on fixtures, **not proven in real** | a paper-trading sub-account (the guard is on the key: `PPT_ENABLED`) | none | [Bitfinex](brokers/bitfinex.md) |
| dYdX v4 (perpetuals) | `dydx` | tested on fixtures, **not proven in real**; signing through an `OrderNode` you supply | testnet indexer | none | [dYdX](brokers/dydx.md) |
| OANDA (forex, v20) | `oanda` | tested on fixtures, validated against the published description and a simulated server, **not proven in real** | fxTrade Practice (`api-fxpractice.oanda.com`) | none | [OANDA](brokers/oanda.md) |
| Charles Schwab | none | **not written: documentation not obtained** (the Trader API specification is given only to a logged-in developer account) | | | below |
| TradeStation | `tradestation` | tested on fixtures, **not proven in real** | SIM (`sim-api.tradestation.com`) | none | [TradeStation](brokers/tradestation.md) |
| Webull | `webull` | tested on fixtures, **not proven in real** (the signature is checked on the documentation's worked example) | test environment (`api.sandbox.webull.com`) | none | [Webull](brokers/webull.md) |
| Public | `public` | tested on fixtures, **not proven in real** | **no paper environment: read and preview only; two keys for any order** | none | [Public](brokers/public.md) |
| FIX, generic (4.2, 4.4, 5.0 SP2) | `fix` | tested on exchanges written by hand, **not proven in real**; the transport is yours | a session you call `paper`; the live one needs both keys | none | [FIX](brokers/fix.md) |
| Bloomberg EMSX, Trading Technologies, Wolverine, Clear Street, SS&C Eze | none | on request (section 4.3) | | | |

Each page lists, under "What to check", the points the documentation left open, to be confirmed
on a real paper or sandbox account.

**Documentation not obtained (2026-12-13).** An adapter is written only from the broker's
documentation read that day (URL and date in `CLEANROOM.md`), never from memory. For these the
pages could not be read in a usable form, so nothing was written. (TradeStation, Webull and Public
were read on 2026-12-15 by other public routes: the OpenAPI specification that TradeStation's own
documentation site serves to the browser, the Markdown pages Webull lists in its `llms.txt`, and
Public's documentation pages with its official SDK; their adapters are above. The generic FIX
adapter was written the same day: see [FIX](brokers/fix.md).)

| Broker | What was tried | Why it stopped |
|---|---|---|
| Charles Schwab | developer.schwab.com/, /products/trader-api--individual, /user-guides/get-started/authenticate-with-oauth (2026-12-13); the same product page and a search for the OpenAPI file (2026-12-15) | HTTP 403 on every page. The Trader API specification is given to a logged-in developer account only, and we use no account. Only third-party copies of it are public (a catalogue, a Rust crate's `docs/`): none was read, because an adapter must come from Schwab's own documentation and these copies can be stale or mislabelled |

Each of these can be written as soon as someone provides the pages (a saved copy of the reference,
an OpenAPI file, the FIX PDFs): open an issue with them.

## 1. Rules that hold for every adapter

1. **Paper or sandbox is the default.** A production endpoint needs an explicit option
   (`live=True`) **and** a dedicated environment variable (`TRADEWIND_<BROKER>_LIVE=1`). Either
   alone leaves the adapter on paper (and says so). The daily run of a meta-portfolio has no
   live option at all for these brokers.
2. **A broker with no public paper environment** (see the table below) is read-only or
   "preview" by default: the adapter reads the account, builds the orders, and sends them only
   to the broker's own dry-run endpoint when it has one. It never sends a real order unless
   both keys are turned.
3. **Secrets** come from the environment only (never a file, never an argument), are redacted in
   `repr`, scrubbed from every error and log line, and cannot be pickled.
4. **An order is never sent twice.** A network error or a 5xx on an order is not retried: the
   adapter looks the order up by its client id and reports what it finds (`Ack`) or a
   `Rejected` marked `UNCONFIRMED` (the order may still be there: check the account, do not
   resend). An unreadable answer, a redirect and a time-out count as ambiguous; only a 4xx
   answer is a refusal. Redirects are never followed (they would carry the keys elsewhere). A
   broker with **no client order id** cannot be looked up reliably: its adapter must say so
   and stay preview-only until it has another way.
5. **Clean room.** Each adapter is written from the broker's documentation pages (listed in
   `CLEANROOM.md`), not from another platform's code or an SDK.
6. **Tests have no network and no key**; a contract suite (below) is the entry ticket.

## 2. The shared toolkit: `tradewind.live.rest`

Standard library only. A new REST adapter is a subclass of `RestBrokerAdapter` plus a few
hooks; the rest is shared.

| Piece | What it is |
|---|---|
| `SecretSet` | named secrets; `repr` shows names only; `scrub(text)`; `from_env({field: VAR})` names the missing variables, never values |
| `HttpResponse`, `urllib_transport` | a transport is `(method, url, headers, body, timeout) -> HttpResponse` (a `(status, text)` pair also works); tests pass a function that answers from fixtures |
| `HeaderAuth` | key and secret as fixed headers (Alpaca) |
| `HmacAuth` | `signer(request, secrets, now) -> headers`: Binance, Bybit, Webull and Bitfinex-style signatures; also a computed header such as Tradier's `Bearer` token. The signer may rewrite `request.url` and `request.body` (Binance appends the signature to the query); what it leaves there is sent |
| `OAuth2Auth` | bearer token renewed before it expires and once after a 401; a rotated refresh token is kept and handed to `on_rotate` (Schwab, TradeStation, Tastytrade) |
| `RestClient` | JSON or form-encoded (`form=`) over HTTP: `RateLimiter`, retries (429 always, honouring `Retry-After`; 5xx and network errors for a read only), `RestError(status, code, body)`, logging of method, path and status only |
| `ModeGuard` | `check(base_url, live, environ)`: paper allowed, production only with both keys, an unknown URL refused |
| `RestBrokerAdapter` | the `BrokerAdapter` plumbing; hooks: `open_session`, `translate`, `send`, `recover`, `cancel_order`, `fetch_orders`, `fetch_fills`, `fetch_account`, `fetch_positions`, `fetch_open_orders`, `fetch_fills_since`, optionally `receive` (a stream thread's queue) |
| `VenueOrder`, `VenueFill` | what the hooks return: the broker's order and execution reduced to Tradewind's (statuses `working`, `partial`, `filled`, `canceled`, `expired`, `rejected`) |

The base turns those into the messages of `messages.py`: `Ack`, `Execution` (deduplicated on
`exec_id`), `Canceled` (flagged `expired`), `Rejected`, `Connection`, `Notice`, and an
`AccountSnapshot` with the open orders that are ours and, on a full sync, the executions since
`since`.

### Contract tests

`tests/broker_contract.py` holds `BrokerContract`. An adapter's author writes a *harness* (an
in-memory venue answering the broker's REST shapes from fixtures, documented at the top of the
file) and one subclass:

```python
class TestMyBrokerContract(BrokerContract):
    @pytest.fixture
    def factory(self):
        return MyBrokerHarness     # factory(live=..., environ=..., limits=...)
```

About thirty tests then run, with `urllib.request.urlopen` replaced by a function that fails.
They check that the adapter: is a `BrokerAdapter` and says it is experimental; never touches
production by default, with `live=True` alone, or with the environment alone, and needs both to
do so; returns a well-formed snapshot; acknowledges an order with a broker id and carries the
client id to the broker; reports a fill once, signed, partial then full; cancels; turns a
business refusal into one `Rejected`, never an exception; refuses an unsupported order type and
a risk-limit breach before sending anything; does not resend an order after a network failure
and finds it again when the answer was lost; waits out a throttled read; round-trips its
messages through the journal; and shows no secret in `repr`, logs, errors or messages, even when
the server echoes them.

## 3. Alpaca (first adapter)

`tradewind.live.alpaca.AlpacaAdapter`; `--broker alpaca` in the daily run. Written from
docs.alpaca.markets (the pages are in `CLEANROOM.md`).

```bash
pip install 'tradewind[alpaca]'          # only for the trade_updates WebSocket
export ALPACA_API_KEY_ID=...             # your paper key
export ALPACA_API_SECRET_KEY=...
python -m tradewind.live.daily --meta meta.yaml --dir ~/pwb-alpaca --broker alpaca --propose
python -m tradewind.live.daily --meta meta.yaml --dir ~/pwb-alpaca --broker alpaca --send
```

`--send` places orders on the **paper** endpoint (`https://paper-api.alpaca.markets`); there is
no option to reach the production endpoint from the command line. In Python,
`AlpacaAdapter(live=True)` accepts `https://api.alpaca.markets` only if
`TRADEWIND_ALPACA_LIVE=1` is also set.

**What it covers**

- US stocks and ETFs (shares; fractional shares as `day` orders of any of the four types, 9 decimals
  at most), crypto (`BTC/USD`,
  market and limit, `gtc`/`ioc`); order types `MKT`, `LMT`, `STP`, `STP LMT`, `MOC` (market
  with `cls`); times in force `DAY`, `GTC`, `OPG`. The daily run sends whole shares
  market-on-open (`opg`, which fills in the opening auction as a backtest assumes) and sells
  first.
- Limit and stop prices of US stocks are put on the price increment Alpaca documents (cents from
  $1.00, four decimals below), once: a buy limit goes down and a sell limit up (the order never
  reaches past the price given), a stop price goes to the nearest increment: an order off the increment is rejected by Alpaca
  ("sub-penny increment does not fulfill minimum pricing criteria"). Crypto prices are sent as given.
- Shorting US stocks (what Alpaca allows on the account), seen by the risk limits through the
  positions.
- Acknowledgement, partial and full executions, cancellation, expiry, rejection; the account's
  cash, equity and positions (a short as a negative quantity); the open orders that are ours;
  the executions since a date (`FILL` activities) for a full sync after a restart (keep
  `state_path`, the file that remembers our client ids).
- Rate limit (200 calls a minute by default: a third-party figure, not found in the pages read;
  `make_client(rate_limit=...)` overrides it), waits after a 429, no retry of an order, recovery by
  `client_order_id` after an ambiguous failure.
- `stream=True`: the `trade_updates` WebSocket on a thread that only queues; fills are named
  `<order id>@<cumulative quantity>` from the stream and from the poll alike, so none is counted
  twice, and a reconnect triggers a poll.

**What it does not cover (yet)**

- Never validated against Alpaca's real service: the fixtures are written from the documentation,
  and now checked against Alpaca's published OpenAPI file and a simulated server built from
  it (see "Validation without an account" below). Open points
  to check on a real paper account: the exact answer of `DELETE /v2/orders/{id}`; the symbol of
  a crypto position (`BTCUSD` or `BTC/USD`; both are matched); the 429 headers; whether a
  `done_for_day` GTC order should be reported; the behaviour of an `opg` order sent between
  09:28 and 19:00 ET (documented as rejected: it then shows as `rejected` in the day's alerts).
- No options, no multi-leg, no bracket/OCO/OTO, no trailing stop, no extended hours.
- No `BarSource`: prices come from the PWB data API (`--fresh-prices pwb`), not from Alpaca's
  market data.
- Commissions are reported as 0: US equities are commission-free, and the crypto fee is posted
  at the end of the day, in kind (it is in the account's activities, not in the executions).
  The daily run estimates 0.25 % on crypto.
- USD accounts only; one account per login; no margin-call or day-trade-count handling (Alpaca
  refuses the order; it comes back `Rejected`).
- Orders at Alpaca are not tied to the broker's own ids after a restart without a state file:
  keep it.

**Validation without an account.** `tests/test_spec_*.py` check every request the adapters (Alpaca,
TradeStation, Webull, and Public through its official SDK's models) build and every fixture they
read against the brokers' published API descriptions (`python tools/fetch_broker_specs.py`
downloads them and prints their SHA-256; nothing needs an account); `tests/test_sim_alpaca.py` and
`tests/test_sim_tradestation.py` run the adapters over a real HTTP stack against simulated servers
written from those descriptions (order states, 429 with `Retry-After`, 5xx, time-outs, cut
connections, a refused key, a replayed order). What these cannot show (latency, the real rules of a
rejection, undocumented states) is listed in the validation report; a session on your own paper
account remains the proof.

## 3b. The other adapters

Built on the same toolkit and the same contract suite as Alpaca; each has its own page with what
it covers, its error table and the points to check on a real account: [Tradier](brokers/tradier.md)
(US stocks and ETFs, sandbox), [Binance spot](brokers/binance.md) (testnet),
[Coinbase Advanced Trade](brokers/coinbase.md) (spot; static sandbox, no paper account),
[Bybit](brokers/bybit.md) (spot; testnet or demo trading), [Tastytrade](brokers/tastytrade.md)
(US stocks and ETFs, sandbox), [Bitfinex](brokers/bitfinex.md) (exchange wallet; a paper
sub-account, the guard on the key), [dYdX v4](brokers/dydx.md) (perpetuals; the indexer, and
orders through a signer you supply), [TradeStation](brokers/tradestation.md) (US stocks and ETFs,
SIM), [Webull](brokers/webull.md) (US stocks and ETFs, test environment) and
[Public](brokers/public.md) (US stocks and ETFs; **no paper environment**: read and preview only) and
[FIX](brokers/fix.md) (generic, over a transport you supply). All are **tested on fixtures, not proven in real**; none is in
the daily run. Tradier and Binance were first written from memory (no network then) and re-read
against their documentation on 2026-12-13; the corrections are on their pages.

What they added to the toolkit: form-encoded bodies, an authenticator that rewrites the request
(a signature in the query), the error text read from `msg`, `fault.faultstring` and
`errors.error`, and a rewrite of Tradier's HTTP 400 quota answer to a 429 for reads only.

## 4. The plan for the other brokers

Effort is in person-days for one developer who knows the toolkit, **including** the harness,
the fixtures, the contract tests, the daily account, the docs and the clean-room row; it does
not include validation on a real account, which only a user can do. Sources are the vendor's
public pages read in December 2026 (the pages of the brokers not yet built are not listed in
`CLEANROOM.md`, and no figure below was re-checked by a second reader: confirm each one, and
the URLs, before starting that broker); "not found" means the pages read did not say, and it is a
point to settle before the work starts, not a statement about the broker.

| Broker | API | Authentication | Assets | Public paper / sandbox | Effort | Risk | Order |
|---|---|---|---|---|---|---|---|
| Tradier | REST, HTTP/WebSocket streams | personal bearer token (does not expire) | US stocks, ETFs, options | yes, `sandbox.tradier.com` (15-minute delayed data) | 3 | low | 1 |
| TradeStation | REST v3, HTTP streaming | OAuth2 code flow, 20-minute access token, refresh token | stocks, options, futures | yes, `sim-api.tradestation.com/v3` | 5 | medium | 2 |
| Tastytrade | REST, account WebSocket, DXLink | OAuth2 refresh token, 15-minute access token | stocks, ETFs, options, futures, crypto | yes, `api.cert.tastyworks.com` (no market data) | 5 | medium | 3 |
| Binance | REST, WebSocket API and streams, FIX | HMAC-SHA256, RSA or Ed25519 key | crypto spot | yes, `testnet.binance.vision` (reset about monthly) | 5 | medium | 4 |
| Bybit | REST, WebSocket | HMAC-SHA256 or RSA headers | crypto spot, perpetuals, options | yes, testnet and demo trading | 5 | medium | 5 |
| Coinbase | REST (Advanced Trade), WebSocket | per-request ES256 JWT (CDP key) | crypto spot, perpetuals, some equities | static sandbox only (no matching) | 6 | high | 6 |
| Webull | REST, gRPC trade events, MQTT | HMAC-SHA256 canonical signature, app approval, 2FA token | stocks, options, futures, crypto | yes, `api.sandbox.webull.com` | 6 | medium | 7 |
| Charles Schwab | REST, streamer WebSocket | OAuth2, weekly re-authorisation | stocks, ETFs, options | none found | 6 | high | 8 |
| Public | REST, WebSocket | secret key exchanged for a bearer token | stocks, ETFs, options, bonds, crypto | none found (a preflight call exists) | 3 | high | 9 |
| Bitfinex | REST v2, WebSocket | key and secret, signed, increasing nonce | crypto spot and derivatives | paper sub-account on the production host | 5 | medium | 10 |
| dYdX v4 | indexer REST/WebSocket, chain gRPC | signed transactions, no API key | perpetuals | yes, testnet and faucet | 12 | high | 11 |
| FIX, generic | FIX 4.2 / 4.4 / 5.0 SP2 | CompIDs, Logon password, TLS or VPN | what the counterparty offers | none public | 10 | medium | 12 |
| Bloomberg EMSX | BLPAPI (EMSX API) or FIX | Terminal identity, EMSX desk activation | multi-asset | beta service, needs a Terminal | 8 | high | on request |
| Trading Technologies | FIX 4.2, REST | account, certification | listed derivatives, some stocks | UAT, after certification | 8 | high | on request |
| Wolverine Execution | FIX | by contract | US stocks, options, CME | not found | 4 | high | on request |
| Clear Street | FIX 4.2 | CompIDs, by contract | stocks, options (prime brokerage) | not found | 5 | high | on request |
| SS&C Eze | FIX (FIXLink) and OMS APIs | by contract | multi-asset | not found | undetermined | high | on request |

### 4.1 Order of work, and why

1. **Tradier**: the simplest authentication (a bearer token), a public sandbox, US stocks and
   options: the cheapest way to prove the toolkit on a second broker, and to exercise a broker
   whose rate limit answers **HTTP 400** (not 429), which the client must learn.
2. **TradeStation**: a public SIM and an OAuth2 refresh token that does not expire by default:
   proves `OAuth2Auth`, and adds futures.
3. **Tastytrade**: OAuth2 with a 15-minute access token, a cert sandbox, futures and options.
4. **Binance**, 5. **Bybit**: the crypto exchanges with a testnet; they prove `HmacAuth` with
   three signature families and rate limits counted by weight and by IP. Bybit refuses
   US IP addresses: a user's problem to state in the docs.
6. **Coinbase**: ES256 JWT needs an elliptic-curve signature the standard library does not
   offer: an optional extra (a cryptography package) and a sandbox that only returns canned
   answers, so validation is weak; hence later.
7. **Webull**: a public sandbox, but an application to approve, a complex canonical signature
   and a mobile 2FA token; events by gRPC (an optional dependency) because positions and open
   orders may be read only twice every two seconds.
8. **Schwab** and 9. **Public**: no public paper environment found. They ship **preview only**
   by default (Public has a preflight call), and need the two-key arming for anything real.
   Schwab adds a weekly browser re-authorisation (the refresh token is documented as lasting
   seven days in third-party sources, not confirmed on Schwab's own pages), so an unattended
   daily run needs a human once a week.
10. **Bitfinex**: its paper trading is a sub-account on the production host, with its own keys;
    the signing recipe was not on the pages read.
11. **dYdX v4**: no API key at all: orders are signed chain transactions with block-height
    expiry and sequence handling, with a separate indexer for reading. The largest piece, and
    the only one whose adapter cannot be a plain `RestBrokerAdapter`.
12. **FIX, generic** (next section), which every institutional platform below reuses.

### 4.2 Per broker

**Tradier.** Docs: `docs.tradier.com` (getting started, rate limiting). Production
`https://api.tradier.com/v1/`, sandbox `https://sandbox.tradier.com/v1/`. A token for one
environment gives 401 on the other, which makes a good second guard. **Built** (see
[Tradier](brokers/tradier.md)); the order `tag` of the order form, not found when this plan was
written, is what the adapter uses as the client id, to be confirmed on a sandbox. Limits per minute and per
token: 120 standard and market-data calls in production, 60 in the sandbox, 60 for trading;
an excess answers HTTP 400 with "Quota Violation" in the body (detect it there). Account events
by HTTP stream or WebSocket (protocol detail not read). No futures. Client order id and
idempotency: not found; recover by listing orders. Futures and L2 are out of scope.

**Public.** Docs: `public.com/api/docs`. REST at `api.public.com` and a WebSocket for order
status. A secret key is exchanged (`POST /userapiauthservice/personal/access-tokens`, with a
validity in minutes) for a bearer token. The order id is a client-generated UUID that the
server deduplicates: sending the same request again after a timeout is safe, which is the best
idempotency of the list. Submission is asynchronous (poll the order). Stocks, ETFs, options,
bonds, crypto. **No paper environment found**: preview only by default, using the preflight
call. Rate limits not found.

**Webull.** Docs: `developer.webull.com`. Headers `x-app-key`, `x-signature` (HMAC-SHA256),
`x-signature-nonce`, `x-timestamp`; the signed string is built from the sorted query and
signature headers, the upper-case SHA-256 of the body and the path, URL-encoded, keyed with the
app secret plus `&`; the body hashed must be byte-identical to the body sent. A 2FA access token
is approved by hand in the mobile app within five minutes and becomes invalid after fifteen days
without a call. Sandbox `api.sandbox.webull.com` open without application; production needs an
application (one to two business days). Limits are per app key and endpoint (orders 600 a
minute; positions, balances and open orders 2 calls per 2 seconds). Order events by gRPC.

**Charles Schwab.** Docs: `developer.schwab.com` (the pages answered 403 to our fetch; details
here come from search snippets and are to be confirmed). OAuth2 code flow, an individual
developer gets one app, access token about 30 minutes, refresh token about 7 days. No paper
environment found. Rate limits not found. The adapter must make the weekly re-authorisation
explicit (an alert the day before the refresh token expires) rather than fail silently.

**TradeStation.** Docs: `api.tradestation.com/docs`. OAuth2 (Auth0): authorize at
`signin.tradestation.com`, token at `/oauth/token`, audience `https://api.tradestation.com`,
`offline_access` for a refresh token, access token 20 minutes, refresh token valid
indefinitely unless the rotating option (30-minute rotation, 24-hour absolute) is requested.
Redirect URIs restricted to localhost ports. SIM `https://sim-api.tradestation.com/v3`
(fictitious funded accounts, instant fills), live `https://api.tradestation.com/v3`. Rate limits
not found (the page answered 403).

**Tastytrade.** Docs: `developer.tastytrade.com`. OAuth2 refresh-token grant (personal
use): a 15-minute JWT access token, a refresh token that does not expire; a `User-Agent` header
is required on every call, token calls included. Sandbox `api.cert.tastyworks.com`, streamer
`wss://streamer.cert.tastyworks.com`: simulated orders, market data endpoints answer 502, reset
every 24 hours, crypto not tested. No server-side idempotency: the `external-identifier` is
not enforced, so look the order up before any resend. The account streamer must be
re-authenticated at each token renewal. Excess failed logins block the IP for about 8 hours.

**Binance.** Docs: `developers.binance.com` (spot REST, request security, testnet, limits).
`X-MBX-APIKEY` header; signed requests carry `timestamp` and `recvWindow` and a signature of
the query string and body (HMAC-SHA256 hex, RSA or Ed25519 base64, the latter two
percent-encoded). Testnet `https://testnet.binance.vision/api` (REST only, no `/sapi`), virtual
funds, reset about monthly (keys kept). Limits are by IP and by weight (429 with `Retry-After`,
418 for a ban of two minutes to three days); the exact weights come from `exchangeInfo`. The
client order id field and geographic restrictions were not on the pages read. Derivatives
(USDS-M futures) have their own demo hosts and are a second adapter, if asked for.

**Bybit.** Docs: `bybit-exchange.github.io/docs/v5`. Headers `X-BAPI-API-KEY`,
`X-BAPI-TIMESTAMP`, `X-BAPI-RECV-WINDOW`, `X-BAPI-SIGN` (HMAC-SHA256 of timestamp, key,
recv window and the query or JSON body; RSA for self-generated keys). Testnet
`api-testnet.bybit.com`; **demo trading** `api-demo.bybit.com` with separate keys (not every
endpoint; no WebSocket order entry). Limits: 600 requests per 5 seconds per IP, 403 for a ban of
at least ten minutes, per-UID limits by endpoint with `X-Bapi-Limit-*` headers. `orderLinkId`
(36 characters, unique) is the client id. US and mainland-China IP addresses get 403.

**Coinbase.** Docs: `docs.cdp.coinbase.com` (Advanced Trade). A new ES256 JWT per request
(claims `sub`, `iss: cdp`, `nbf`, `exp` +120 s, `uri` of method, host and path; Ed25519 keys
not supported), sent as a bearer token and again, per message, on the private WebSocket. That
signature is the one thing the standard library cannot do: the extra `coinbase` will need a
cryptography package. `client_order_id` is idempotent (a reused id returns the existing order).
Sandbox `api-sandbox.coinbase.com`: static canned answers (with an `X-Sandbox` header to force
errors), accounts and orders only: good for parsing tests, useless for execution logic.
REST rate limits not found (the page answered 404).

**Bitfinex.** Docs: `docs.bitfinex.com`. REST v2, public `api-pub.bitfinex.com`, authenticated
`api.bitfinex.com`; WebSocket auth message with `apiKey`, `authSig`, `authPayload`, a strictly
increasing nonce (a key shared by several processes breaks it). The signature recipe was not on
the pages read and must be taken from the REST authentication page before the work starts. Paper
trading is a **sub-account** of a verified master account, with its own keys and test symbols,
on the production host: the guard must therefore be on the key (`PPT_ENABLED` in the user info),
not on the URL. REST limits 10 to 90 calls a minute per IP depending on the endpoint (60-second
IP block, `ERR_RATE_LIMIT`).

**dYdX v4.** Docs: `docs.dydx.xyz`. No API key: an order is a transaction signed by the account
and broadcast to a validator node (gRPC), read back from the indexer (REST and WebSocket, a
little behind the chain). Short-term orders (valid for about 40 blocks, roughly 30 seconds),
long-term (up to 95 days), conditional; `goodTilBlock` is required; the client id is a 32-bit
integer and the order id is the address, the subaccount number and that id. Testnet indexer
`indexer.v4testnet.dydx.exchange`, with a faucet. Needs the signing and protobuf encoding of
Cosmos transactions: either an optional dependency or a lot of code, a decision to take with
Édouard before starting. Perpetuals only.

### 4.3 FIX and the institutional platforms (on request)

FIX is a different shape: a stateful session over TCP (TLS or a VPN) with sequence numbers, not
a request/response API. A **generic FIX adapter** is built once and the platforms below are
configurations of it plus their own quirks.

*Generic FIX adapter* (`tradewind.live.fix`, **written on 2026-12-15**: see [FIX](brokers/fix.md); the plan that follows is what it was built from). Messages: `D` NewOrderSingle, `F`
cancel, `G` cancel/replace, `8` ExecutionReport (tags `11` ClOrdID, `37` OrderID, `17` ExecID,
`39` OrdStatus, `150` ExecType, `31`/`32` LastPx/LastQty, `14` CumQty, `6` AvgPx, `151`
LeavesQty, `58` Text, `103` OrdRejReason), `9` OrderCancelReject; session: `A` Logon (with
`108` HeartBtInt, `141` ResetSeqNumFlag, `553`/`554` for username and password where the
counterparty asks), `0`/`1` heartbeat and test request, `2` ResendRequest, `4` SequenceReset
(gap fill), `3` Reject, `5` Logout; `34` MsgSeqNum kept per direction and persisted with the
sent messages, `43`/`122` for a resend. Versions 4.2 (the most common at brokers), 4.4 and 5.0
SP2 (FIXT.1.1). Two ways: write the framing and the session (about 300 to 600 lines, no
dependency, risk in the recovery cases, tested against a fake acceptor of our own) or depend on
an existing FIX library as an optional extra (less risk, one dependency). Recommendation: the
transport and the session behind an interface, the first way, with the fake acceptor as part of
the contract suite. A 4.2 `ExecType` repeats `OrdStatus`; the adapter must accept both. No
public FIX environment exists in general: validation is the counterparty's certification, by
contract. The FIX details come from the public specification as mirrored by a dictionary site;
check them against FIXimate before coding.

| Platform | Protocol | Authentication and access | Test environment | Notes |
|---|---|---|---|---|
| Bloomberg EMSX | EMSX API over BLPAPI (`//blp/emapisvc`), or FIX over EMSXNET | Terminal login, EMSX desk activation, signed firm agreement | beta service `//blp/emapisvc_beta` with scripted test brokers; needs a Terminal | proprietary SDK to install; no public FIX checklist found; effort 8, on request |
| Trading Technologies | FIX 4.2 (order routing, drop copy, market data); REST not verified | TT account, TLS tunnel, mandatory FIX certification | UAT (`uat.trade.tt`) on exchange certification environments, after certification | the library pages are behind a login; listed derivatives mainly; effort 8 |
| Wolverine Execution Services | FIX to a smart order router (press and the CME vendor list) | by contract: CompIDs, VPN or line | not found | no public specification; effort 4 after a specification is provided |
| Clear Street | FIX 4.2 (their FIX docs site), acceptor `CLST` | SenderCompID issued by Clear Street, daily logon, heartbeat 30 s suggested, session window to confirm (two pages differ) | not found | the specification is mostly post-trade (allocation, locates); whether it routes orders directly is to confirm; effort 5 |
| SS&C Eze | FIXLink network; OMS/EMS APIs | by contract, on the client's OMS | not found | Tradewind would connect to the **client's** OMS over FIX as an algorithm or a broker, not to Eze itself; effort undetermined |

These five are **on request**: nothing is started without a user who has the account, the
specification and a test environment. Each would be a configuration of the generic adapter
(CompIDs, version, logon fields, session window, tag dialect) plus its own contract-test
harness written from whatever specification the user is allowed to share.

### 4.4 Risks that cut across

- **Nothing here has met a real broker.** The fixtures are the documentation's, and the
  documentation is sometimes silent or wrong; the first user runs on paper and files what
  differs. Until then an adapter says `experimental`.
- **Brokers without paper** (Public, Schwab, and Coinbase's static sandbox) cannot be tested
  without real money. The default is preview only; the real endpoint needs both keys.
- **Tokens that expire** (Schwab weekly, Webull after 15 idle days, Tastytrade every 15
  minutes) are an operational risk for an unattended daily run: the adapter must alert before
  an expiry that needs a human, and a run that cannot authenticate must stop, not guess.
- **Rate limits are not uniform**: HTTP 400 at Tradier, 418 bans at Binance, IP bans at Bybit
  and Bitfinex. `RestClient` will need a per-broker hook to classify them.
- **Geographic and regulatory limits** (Bybit refuses US addresses; Coinbase geofences) are
  the user's to check; the docs of each adapter will say so.
- **Dependencies**: keep the standard library as the default. Optional extras so far:
  `websockets` (Alpaca stream), `cryptography` (`tradewind[coinbase]`: ES256 JWTs). dYdX's signing
  stays outside Tradewind (an `OrderNode` the user writes). Foreseen: a gRPC package (Webull
  events), the Bloomberg SDK (EMSX).
- **Maintenance**: eleven retail APIs and five institutional ones change without notice. Each
  adapter carries its documentation pages and the date they were read in `CLEANROOM.md`.
