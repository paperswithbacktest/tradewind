# Live trading (paper): the daily run of a meta-portfolio

!!! warning "Paper accounts only"
    `tradewind.live.daily` trades a simulated account or an Interactive Brokers **paper**
    account. It refuses any port but the paper ports (TWS 7497, IB Gateway 4002) and any
    account whose id does not start with `DU`. Nothing is sent without `--send`.

A crypto meta-portfolio on Kraken runs with the same runner: see
[the daily run on Kraken](live-kraken-daily.md). An Alpaca **paper** account too (`--broker alpaca`,
experimental, never validated against the real broker): see [other brokers](brokers.md).

[Live trading (IB)](live-trading.md) runs **one** strategy bar by bar. This page runs a
**meta-portfolio**, several strategies at given weights in one account, once a day after
the US close:

1. **Signals.** Each strategy runs as a backtest up to the last close. At that close it
   holds its positions and has just placed the orders a backtest fills at the next open.
   The two together are its *target book*, read by an analyzer, so the strategy is not
   modified. A catalogue strategy (`strategy.py`) runs through pwb-toolbox on Tradewind,
   one subprocess per strategy.
2. **Aggregation.** The meta-portfolio holds `k` *units* of each strategy, `k` times its
   shares. `k = weight × leverage × capital / strategy NAV`, reset on the rebalance schedule.
   The books are summed symbol by symbol. If the gross value of the sum exceeds
   `max_gross × capital` (×4, IB's limit), every unit is scaled down by the same factor.
   The result is rounded to lots, and orders below `min_order_notional` are dropped,
   except an order that closes a line.
3. **Orders.** The book is compared with the account's positions. The orders are written
   as a proposal (`orders/DATE.md` and `.csv`). With `--send` they are placed as
   market-on-open orders, which fill in the opening auction, the price the backtest
   fills at.
4. **Tracking.** Each day, the account's NAV is compared with the NAV the backtest
   expects. The gap is split into rounding, untraded, timing, costs and residual (see
   [below](#live-against-backtest)).

## Install

```bash
pip install 'tradewind[ibkr]'      # ib_async, for the IBKR account; matplotlib for the chart: [plot]
```

Catalogue strategies need an environment with pwb-toolbox (and the papers harness,
`backtester.py`). Name its Python in the meta-portfolio file (`python:`). The run injects
this Tradewind into that environment.

## The meta-portfolio file

YAML (with PyYAML installed), JSON or CSV. The Phase 1 selection CSV
(`selection_final_*.csv`) loads as is: its `slug` and `weight` columns are the sleeves,
and `leverage_meta` sets the leverage.

```yaml
leverage: 4.0              # every weight is multiplied by it
max_gross: 3.8             # cap on gross / NAV of the summed book (IB allows 4: keep a margin)
rebalance: monthly         # units reset: daily, weekly, monthly (first close of a month), never
lot: 1                     # round to whole shares (0: fractional)
min_order_notional: 200    # smaller orders are not sent
papers_dir: ~/dev/pwb/papers
python: ~/venvs/pwb/bin/python                # the environment with pwb-toolbox
exclude_symbols: []        # data series that are not instruments (a spot commodity)
substitutes:               # indices are not tradable (below); SPX -> SPY is the default
  VIX: VIXY
notes:                     # repeated in the day's warnings while the symbol is held or targeted
  ONDS: hard to borrow (IB shortable 2.0 on 2026-11-20)
borrow_check: false        # IBKR: read the shortable tick of every short before sending
borrow_source: auto        # the shorts' fee and availability (below); auto is the default at IBKR
borrow_fee_alert: 1.0      # % a year: a short whose fee is at or above it is hard to borrow
stale_symbol_policy: hold  # a symbol still stale after the fresh-price top-up: hold, close, block
stale_symbol_max_weight: 0.2   # a sleeve with more of its gross on stale symbols is in error
sleeve_error_policy: skip  # a sleeve in error: set aside for the day, the others proposed; block
sleeve_error_max_weight: 0.5   # skip: more of the summed weights in error and nothing is proposed
worker_timeout_minutes: 45     # one sleeve's worker is stopped after this: the sleeve is in error
session_deadline_minutes: 180  # the sleeves not run by then are in error without running (0: none)
out_of_universe_policy: no_new # a name held outside a point-in-time universe: never bought live; follow
universe_max_age_days: 35  # alert universe_age when the point-in-time universe ends longer ago than this
fresh_prices: ibkr                 # IB first; ibkr,pwb: the PWB data API for the rest ("Fresh prices")
fresh_close_grace: {equity: 15, fx: 15}   # minutes after the close before the day's bar is taken
fresh_ib: {client_id: 957}  # the read-only price connection: never the account's client id
fresh_price_tolerance: {}  # by kind (equity, fx, fx_minor, crypto, index) or symbol ("Fresh prices")
fresh_index_proxy_approximate: []   # indices continued with a proxy that does not track them
fresh_public_series: true  # US10Y, DE/CA/JP/GB10Y and VIX continued from public daily series ("Fresh prices")
sleeves:
  - {slug: dynamic_versus_static_asset_allocation_from_theory_halfway_to_practice, weight: 0.128}
  - {slug: protective_asset_allocation_paa_a_simple_momentum_based_alternative_for_term_deposits, weight: 0.075}
  - slug: decomposing_the_price_earnings_ratio          # the concentrated 30-50 name book
    weight: 0.109
    path: ~/dev/pwb/phase1/concentrated/decomposing_the_price_earnings_ratio/strategy.py
```

`capital:` fixes the amount the weights apply to. Without it, the account's NAV is used.

### The account's currency

The strategies' books are in USD; the account can be in any currency (the IBKR paper account
used for Phase 1 is in EUR). The run never assumes it:

- **Read off the account.** At IBKR, the currency of `NetLiquidation` / `TotalCashValue`
  (`$LEDGER` tags accepted): EUR, USD, GBP, CHF ... A simulated account is in USD unless
  `--sim-currency` (or `--account-currency`) says otherwise; its `--sim-cash` is in that
  currency.
- **`account_currency:` / `--account-currency`** is a check: when given and different from
  the account's, the run stops (`account currency: ...`, exit 2) instead of sizing wrongly.
- **`capital:`** is in the account's currency, or in USD with `capital_currency: USD`.
- **The day's rate** (USD per unit of the account's currency), in this order: IB's own
  (`ExchangeRate`, published once the account holds USD), PWB's forex series `<CUR>USD`
  (a sleeve's close, or the PWB datasets, completed by `--fresh-prices`), then
  `--base-fx-rate`. None: the run stops with an explicit error. The books are sized in USD at
  that rate.
- **Reported in both currencies**: the proposal and the day's report give the currency, how
  it was known (`detected`, `forced`, `default`, `simulated account`), the rate and its source,
  the NAV, cash and gap in the account's currency; `tracking.csv` has `account_currency`,
  `fx_rate`, `fx_source`, `nav_base`, `gap_day_base`, `gap_cum_base`.
- **The fx term of the gap.** The cash held in the account's currency (IB's `CashBalance` in
  that currency) is worth more or fewer USD as the rate moves; the tracking isolates it,
  `fx = base_cash(t-1) x (rate(t) - rate(t-1))`, instead of leaving it in the residual. A USD
  account has no fx term: its run is unchanged.
- **The gap without the account's currency.** The fx term is the account's currency, not a
  replication error. The proposal, the day's report (and its summary line) and `tracking.csv`
  give the gap with it taken out, in USD, next to the total gap: `gap_day_ex_fx = gap_day -
  fx`, `gap_cum_ex_fx = gap_cum - fx_cum` (`fx_cum`: the fx terms summed over the journal).
  This is the tracking error of the strategies themselves. The `tracking_gap` alert reads
  the total gap in the account's base currency (`gap_cum_base` / `nav_base`, the reference in
  that currency under a declared currency policy); the USD gap is given in its message.

### The currency policy: base currency, hedged or not (spec/13)

An investor who counts in EUR does not want the gap to the backtest to be EUR/USD. Declare
the currency once in the meta-portfolio, and the reference backtest is computed in it under
the same rule the account follows:

```yaml
base_currency: EUR          # USD by default: nothing changes
fx_policy: hedged           # unhedged (default) or hedged
fx_hedge_rebalance: monthly # hedged: daily, weekly, monthly, or never (no currency trade at all)
fx_hedge_half_spread: 0.000025
fx_rates: {USD: fred:DFF, EUR: fred:ECBESTRVOLWGTTRMDMNRT}   # the carry (the defaults)
```

- **unhedged**: the allocated capital is converted to USD on the first day (an `EURUSD` order,
  `EUR.USD` on IDEALPRO); the value is then the USD value at the day's rate.
- **hedged**: on the first day and at each `fx_hedge_rebalance` date, the dollar exposure of
  the **net value** is sold against EUR (the gross of a leveraged book is financed in USD and
  adds no exposure). The reference earns or pays the short-rate differential on what it holds
  in EUR (`fx_rates`: public dated series, % a year, ACT/360) and pays the pair's commission
  and half-spread. The carry is on the **capital's** part held in EUR: an account's other EUR
  cash (beyond `capital`) is in the value but earns no carry in the reference.
- **hedged, `fx_hedge_rebalance: never`**: no currency order, on either side, ever. The
  reference is an account whose capital stays in EUR and whose positions are financed in USD
  (a USD loan): only their P&L is exposed to the dollar. This is how to declare the structure
  "EUR capital + USD overdraft" of an IBKR account that never converts its capital.
- The account's dollar exposure is read **currency by currency** off its items: the cash
  balances and the accrued interest of each currency (IB's `CashBalance` and `AccruedCash`;
  interest accrued in EUR is EUR, not dollars), plus the positions at the closes. What the
  items leave unexplained in the NAV is `fx_unexplained` (USD); above 0.1 % of the NAV (and
  `min_order_notional`) no hedge order is proposed and the `fx_policy` alert says why.
- A short rate that cannot be read (download failed, no cached copy, no observation) gives no
  carry **and the `fx_policy` alert** naming the series and the cause; downloads time out
  after 10 s and identify themselves as `tradewind/<version> (+project URL)`.
- The hedge's order is proposed with the strategies' orders; its units are kept apart from the
  books' (by the ids of the orders sent). Before sending a hedge at IBKR, check on the paper
  account how the pair is reported (base cash, position).
- `tracking.csv` then has the reference in EUR (`nav_expected_base`) and the gap's terms in
  EUR: `rounding_base`, `untraded_base`, `timing_base`, `costs_base` (with the reference's
  hedge fee), `carry_base` (the reference's carry; the account books its interest in the
  residual), `fx_base` (the account's translation minus the reference's: about zero when the
  policy is applied on both sides) and `residual_base`; they add up to `gap_day_base`. Also
  `fx_exposure` / `fx_exposure_expected` (USD) and the hedge orders.
- For a backtest's NAV series: `tradewind.live.daily.apply_fx_policy(nav_usd, eurusd,
  FxPolicy("EUR", "hedged"), rates=ShortRates())`, the same arithmetic as the runner.

### Spot forex (IDEALPRO)

A strategy that trades PWB's forex series (`AUDUSD`, `JPYUSD` ...: the USD price of one unit
of the currency, the book in units of that currency) is traded on IBKR's IDEALPRO spot pairs.
The run itself (targets, gross, tracking) stays in the strategy's units, whose notional is in
USD. The IBKR account converts at the broker:

- **IB's direction.** The pair's base is the first of EUR, GBP, AUD, NZD, USD it contains:
  `AUDUSD` is `AUD.USD` (same quantity), `JPYUSD` is `USD.JPY`, inverted: buying `q` JPY
  sells `q × price` USD. So are CAD, CHF, NOK, SEK, PLN, CZK, TRY, MXN, ZAR, KRW.
- **Orders** are in units of the pair's base currency, rounded to one unit, market and good
  till cancelled (IDEALPRO has no opening auction: the order fills when it is sent, or at the
  reopening on Sunday evening).
- **Positions and fills** come back in the strategy's units: an inverted position of `x` USD
  at an average cost of `S` JPY per USD holds `-x × S` JPY, the yen actually exchanged. Its
  difference with the plan (the move between the reference close and the fill) is tolerated up
  to 3 % by the reconciliation.
- **Where a forex position is read** (spec/07 § 7.4). IB need not report a conversion as a
  `CASH` position: the paper account reports none, the currencies show only in its cash
  balances. A pair IB does list as a `CASH` position is ignored (named in the report): the
  paper account lists there the cumulated executions of a pair, not what the account holds.
  `XXXUSD` is the cash balance in `XXX`, in units of `XXX`, long positive (the yen held for `JPYUSD`), for the currencies the day's books price; another currency's
  balance is named in the report and left alone. The account's own currency pair (`EURUSD` on
  an account in EUR) is the sum of the runner's own executions on it, kept in
  `ib_orders.jsonl`: its EUR balance is the capital too. That journal does not see a holding of
  the pair made before it existed or by hand; check the account and add one line,
  `{"kind": "opening", "symbol": "EURUSD", "quantity": 20272}` (0 when the runner holds none).
  A `reset` line, `{"kind": "reset", "symbol": "EURUSD", "quantity": 20272}`, sets the position
  at that point whatever came before: use it after checking the account when an order's outcome
  is unknown or the alert `orders_journal_corrupt` names a damaged line. A balance worth less
  than 100 USD (or `min_order_notional`, when larger) is dust: no position, no order.
  Until then its orders are refused (below).
- **Guard.** A forex order whose position cannot be read -- a balance above the dust threshold in
  the currency while the position read is 0, or the account's own pair unknown to the journal
  or with an order of unknown outcome -- is not sent (`refused`, alert
  `fx_position_unreadable`); the other orders go as usual.
- **Never traded**, with the reason in the warnings: BRL, CLP, ISK, INR, IDR (no IDEALPRO pair:
  non-deliverable currencies), RUB (USD.RUB is listed, its trading is restricted), and any
  currency Tradewind does not know on IDEALPRO. A series quoted the other way (`USDJPY`, a
  price in JPY) is not traded either: its backtest values the position in JPY as if it were USD.
- **KRW** has a pair (USD.KRW) but is not freely convertible: it is traded with a warning;
  try a paper order before relying on it.
- **Odd lots.** IDEALPRO fills orders from about 25,000 USD at the interbank quote; a
  smaller order is an odd lot, at a wider price. Each one is named in the warnings
  (`fx_odd_lot:` sets the threshold). With a forex sleeve of about 30,000 USD at leverage 4,
  most of its orders are odd lots.
- Commission (proposal estimate and simulated account): 0.20 bp of the trade value, at
  least 2 USD.
- The carry of the strategy's series (the forward points, `.FXR` series) is not traded: the
  account earns or pays the interest of its currency balances instead.

### Indices and their substitutes

An index (`SPX`, `VIX`, `NDX`, `RUT`, a symbol ending in `.IDX` ...; `indices:` adds more) cannot
be bought. The meta-portfolio says what is traded instead:

```yaml
substitutes:
  SPX: SPY                 # the default: SPY at the same notional
  VIX: VIXY                # an ETP at the same notional: a proxy, VIXY is not the VIX
  # SPX: null              # no substitute: SPX is refused
  # SPX: {symbol: MES, kind: future, multiplier: 5, expiry: "20261218", exchange: CME}
```

- **ETF** (`SPY`, `VIXY`, `VXX`): `q × index / ETF price` shares, at each close. The ETF's
  prices come from a sleeve that holds it, or else from the PWB datasets (completed by
  `--fresh-prices` like the strategies' loads). The sleeve's backtest stays on the index:
  what the substitute does differently (dividends, VIXY's roll) goes to the residual of the
  tracking.
- **Future** (an option, never on by default): `q / multiplier` contracts of the contract
  named (`expiry` `YYYYMMDD` or `YYYYMM`, `exchange`), priced at `multiplier × index` (the basis
  is ignored: fine for ES / MES on SPX, poor for VIX futures, which trade far from the spot).
  Nothing rolls: within `roll_days` (5) of the expiry the run stops until the next contract
  is written. Sent as a market order for the day (no opening auction on CME / CFE). Not yet
  tried on the paper account.
- **No substitute**: the index is refused, with its reason in the warnings, and the IBKR
  account refuses any batch of orders that holds one before sending anything.

### Names to watch

The day's warnings (and the session report) also say:

- `watch: KVUE: last price 2025-…` — a symbol held or targeted whose data stopped before the
  close (a delisted stock still in a book); `watch: X: close unchanged … over the last 5
  closes` — prices frozen (a week: fewer would flag the few days a monthly dataset is carried
  forward at its end);
- `watch: ONDS: hard to borrow (IB shortable 2.0)` — with `borrow_check: true` on an IBKR
  account, every short is checked on IB's shortable tick (236, delayed data accepted,
  read-only): 1.5-2.5 needs a locate, 1.5 or less is not available;
- `note: …` — the meta-portfolio's `notes:` while the symbol is held or targeted.

`watch:` lines raise the `symbol_watch` alert of the session; `note:` lines do not.

### Names outside a point-in-time universe

A catalogue strategy run on a point-in-time universe (pwb-toolbox, `universe="sp500"` and its
default `pit_exit="hold"`) keeps a name that has left `Stocks-Daily-LiquidUniverse` until its
own next rebalance: the backtest neither sells it nor buys more (the harness refuses the
order), and marks it at its real close. `decomposing_the_price_earnings_ratio` held ET, HDB,
MOS, PR and USAR that way in November 2026, until its annual rebalance in May. A paper account
that starts from nothing would, read literally, *buy* them on the first day. It does not:

- each book says which of the names it holds or targets the harness puts outside its universe
  at the book's close (`SleeveBook.outside`, read through the strategy's `_pwb_is_out`, the
  same flags that blank the bars and refuse the orders: no second load of the universe, no
  network);
- under `out_of_universe_policy: no_new` (the default; Édouard's decision of 2026-11-20) the
  part of a symbol's book that comes from those sleeves may keep, reduce or close what the
  account holds, never add to it nor turn it around. A first buy is refused, a reduction or a
  sale is followed, a long is never turned short (nor a short long), a book that wants more
  than is held gets what is held. Rounding to a lot never goes above the held line.
- The cap is per symbol on the aggregate, but only on the outside sleeves' part of it. With
  `E_out` the exact shares of the sleeves that hold the name outside their universe, `E_in`
  the others' and `H` the account's position, the target is
  `E_in + sign(E_out) × min(|E_out|, max(sign(E_out) × (H − E_in), 0))`: a sleeve that holds
  the same name *inside* its universe still trades it freely, and the outside part only keeps
  what the account holds beyond the members' part (the account does not say which sleeve owns
  which share, so the members are served first). Capping each sleeve's leg against the whole
  account would have let two outside sleeves each "keep" the same shares; capping the whole
  symbol would have stopped a member sleeve from buying a name another sleeve is merely
  holding on.
- `follow` trades the books as they are (the behaviour before).

The planned exact book is the capped one, so the tracking reports what the strategies'
backtests hold beyond it as *untraded*. The day's warnings have one line per name
(`out of universe: ET: outside the universe of decomposing_the_price_earnings_ratio +612 (books
want +612); held +0; target +0 (no_new: capped)`), the report a table of them, and the session
raises `out_of_universe` when the cap changed a target. A stale symbol's policy applies after
this one. Books cached by an earlier version (without the list) are computed again.

**The age of the universe.** Past the last date of `Stocks-Daily-LiquidUniverse` the harness
carries the last known composition forward (`membership_mask`: a date that is not a session of
the table resolves to the last one), so a table that is not rebuilt breaks nothing: the names
that entered or left since are just not seen, neither bought as new members nor flagged as
outside. The table is rebuilt once a month (data-api's `pit_liquid_universe`, on the 7th), so
a month and a few days is its normal age at worst. Each strategy's worker reports the last date
of the universe it loaded (read off the table pwb-toolbox already holds in memory, no second
load; none for a strategy without a point-in-time universe), the report of the day has the line
`universe as of 07/10 (43 days), 3 sleeve(s) on a point-in-time universe` (the oldest date
when the sleeves differ), and the session raises `universe_age` when the age in calendar days
is above `universe_max_age_days` (35). No sleeve on a point-in-time universe: no line, no
alert. Books cached by an earlier version say nothing about it (they are not run again for it).

### The cost of borrowing the shorts

Every short of the day, proposed (a negative target) or held, gets the borrow fee and the shares
the broker can lend that day, and its cost of carry, in a *Short borrow* section of the proposal
and of the report of the day (`borrow` in `reports/SESSION.json`):

| column | |
|---|---|
| short (target / held) | the target's quantity and the account's; the short carried is the target's, or the held one when the target closes it (one more night) |
| short value | the short carried × the close, USD |
| fee bps/yr | IB's indicative borrow fee, in basis points a year |
| available | the shares IB can lend (`> 10,000,000` when IB caps the figure) |
| cost a day | fee × short value / 365, USD; the total a day and a year is above the table |

**Sources** (`borrow_source:` or `--borrow-source`):

- `hub`: IB's short-stock file (`ftp2.interactivebrokers.com`, user `shortstock`) as the private
  dataset `paperswithbacktest/InteractiveBrokers-Daily-ShortAvailability` keeps it, one snapshot
  a US business day after the close (the latest is used; a snapshot more than 4 days older than
  the session is used with a note). It works without TWS / IB Gateway; it needs
  `huggingface_hub`, `pyarrow` and a Hugging Face login that can read the dataset. The file lists
  every stock IB can lend: a short that is not in it has no availability.
- `ib`: IB's shortable tick (236) on the IBKR account, read-only, delayed data accepted. It gives
  a level, not a fee: the costs are then `n/a`.
- `auto` (the default on an IBKR account): `hub`, then `ib` when the dataset cannot be read; the
  note says why. `none` (the default on the simulated account): no section.

If no source answers, every short is `unknown`, with the reason in the notes; the run goes on.

**Flags.** A short is flagged, in the warnings (`borrow: …`) and with the session's alert
`short_borrow`, when it is

- `hard_to_borrow`: a fee at or above `borrow_fee_alert` (1 % a year by default; USD general
  collateral costs about 0.25 %, 25 bps, and IB's list had SPY at 0.26 % on 2026-11-20), or an IB
  shortable level of 2.5 or less;
- `no_availability`: absent from IB's list, 0 shares available, or a shortable level of 1.5 or
  less: the short will be refused;
- `insufficient`: fewer shares available than the short (when IB does not cap the figure).

The fee is IB's indicative rate for the day: the rate actually charged is set each day on the
position held, and the account also earns (or not) a rebate on the short proceeds, which the
report gives in the JSON (`rebate_rate`) but does not net.

## The daily command

```bash
# after the US close (22:00 Paris); the monthly datasets completed to the close (below)
python -m tradewind.live.daily --meta meta.yaml --dir ~/pwb-paper --broker ibkr --propose --fresh-prices ibkr
# read ~/pwb-paper/orders/DATE.md, then
python -m tradewind.live.daily --meta meta.yaml --dir ~/pwb-paper --broker ibkr --send --fresh-prices ibkr
# the rest from the PWB data API (an admin account's PWB_API_KEY, "Fresh prices"): --fresh-prices ibkr,pwb
```

The second command reuses the books computed by the first (`books/DATE/`). The strategies
are not run again, and the day is not tracked twice. If a strategy's last close is older
than the others', that sleeve is in error (below). `--allow-stale` trades it anyway, with a
warning. `--as-of DATE` trades from a given close.

### A sleeve in error

A sleeve is *in error* for the day when its strategy's run fails (an exception, a timeout, no
book written), when its data end before the session, or when more than
`stale_symbol_max_weight` of its gross is on stale symbols ("Fresh prices"). What happens is
the meta-portfolio's `sleeve_error_policy` (`--sleeve-error-policy`):

| policy | the sleeve in error | the other sleeves | the day |
|---|---|---|---|
| `skip` (default) | set aside: it is given its book of the day before (as `state.json` kept it) at its units of the day before, so its part of the book is what the account holds for it -- no order comes from it, nothing new is bought for it. Neither the rebalance nor the gross cap moves its units (the cap scales the others). On a first day it has nothing. | proposed as on any day | proposed, alert `sleeve_skipped` (the sleeve, the cause, its weight), exit code 4 |
| `block` | -- | -- | nothing proposed, exit code 3 (stale data) or 5 (a run that failed): the behaviour before this option |

**The guard.** Under `skip`, when the sleeves in error weigh more than
`sleeve_error_max_weight` (50 %) of the summed weights -- or when every sleeve is in error --
nothing is proposed after all: exit code 3, alert `stale_prices` listing each sleeve, its
weight and its cause. Run the day again later: the books that ran are cached.

The day of a sleeve set aside is not in the backtest the run is tracked against (its NAV is
held at the day before): what its lines earn or lose that day shows in the gap, under
*residual*. The report's sleeve table says `skipped (holdings kept): CAUSE`, the summary ends
with `N sleeve(s) skipped (X% of the weights)`, and `state.json` marks the sleeve
(`skipped`) with the book it was given.

**Stopped runs.** A sleeve's worker that has not written its book after
`worker_timeout_minutes` (45 by default, `--worker-timeout`) is stopped and the sleeve is in
error (alert `worker_timeout`). After `session_deadline_minutes` (180, `--session-deadline`;
0 for none) from the start of the strategies' runs, the sleeves not yet run are in error
without running, and a worker still running is stopped then (alert `session_deadline`). Both
are set aside as above, so the guard applies and the report is written either way. Each worker
writes its output to `logs/workers/SESSION[-fresh]/SLUG.log` in the run's directory, unbuffered,
and dumps the stack of every thread there a minute before it is stopped: a worker that hangs on
a lock, a socket or a loop says where. A SIGTERM to the session (launchd, a watchdog) stops the
worker in progress, marks the sleeves without a book interrupted, marks the session `failed`
(not `running`) and writes the report, alert `terminated`, exit code 5; an order send already
started stays `sending`, to be checked at the broker by hand.

## Fresh prices

The PWB daily price datasets are refreshed **once a month**, and the run refuses data more
than 4 days older than the last session. `--fresh-prices ibkr` (or `fresh_prices: ibkr` in
the meta-portfolio file; `ibkr,pwb` with the PWB data API for the rest, below; `kraken`
for crypto) completes them up to the last close before the strategies compute their signals.
Each strategy's price loads (`load_dataset` and so `get_pricing`) get the bars that come after
the dataset's last day, only for the symbols that strategy loads: IB's when the run has them,
the external source's otherwise, symbol by symbol.

### The PWB data API (`pwb`)

Tradewind talks to no data provider. `--fresh-prices ibkr,pwb` (`fresh_prices: ibkr,pwb`) asks
what IB does not serve of the PWB data API, `GET /v1/prices/daily` (and its listing of active
and delisted symbols, `GET /v1/prices/listing`, which explains a stale stock), with the
account's key in `PWB_API_KEY`, the variable the `pwb` package reads. The data API asks its own
daily-bars provider, paces and retries the requests, keeps the answers of the session, and
says in its answer what it did meanwhile (waits, retries), which the run logs as its own
`[prices]` lines.

| | |
|---|---|
| key | `PWB_API_KEY`, in the run's environment (the strategies' workers inherit it). The route serves **admin accounts only** for now (the provider's licence: no redistribution): another key stops the run before any strategy, with the reason (`PwbDaily.check`) |
| URL | `TRADEWIND_PWB_API_URL` (default `https://data.paperswithbacktest.com`) |
| cache | `DIR/prices/SESSION/PWB_EQUITY|PWB_FX|PWB_CRYPTO/SYMBOL.json` and `PWB_LISTING.json`, with the time the data API read each answer: a second run of the day asks nothing again |
| the session's bar | kept only when it was read after it is final (the close plus `fresh_close_grace`, `source_equity` / `source_fx` for this source alone); an answer read before is asked again once that time has passed (`since`: the data API asks its provider again too) |
| failures | a symbol the provider does not know is `unknown`; one it could not read (network, throttling, outside the plan, empty answers) is `fetch_error`, with the data API's reason; a data API out of reach is asked again twice (a network error, 429, 502, the CDN's 520-523), five times when it is still at work (504, the CDN's 524 after about 100 s, a time-out of 150 s: it keeps its answer, which the next request reads), then the symbol is `fetch_error` and the data API is taken as out of reach for 10 minutes (`PWB_UNREACHABLE.json` in the session's cache, read by every strategy's worker): the other symbols fail at once with that reason, and the run goes on with the prices it has, each stale symbol reported as it was in 0.0.x |

**From 0.0.x.** 0.0.x read the bars from a provider itself, with that provider's key. 0.1 reads
the same bars through the data API: replace `--fresh-prices ibkr,<the former name>` by
`--fresh-prices ibkr,pwb`, set `PWB_API_KEY` (an admin account's), drop the provider's key from
the run's environment, and rename the `fresh_close_grace` keys meant for that source to
`source_equity` / `source_fx`. On the same provider answers the run completes the same frames,
with the same causes, report and strict-mode message, the source named `PWB`
(`tests/test_live_pwb_source.py`). The day's cache starts anew (another folder): upgrade
between two sessions rather than between the propose and the send of one.

### Other daily-bars sources

Another source is a separate package that implements `tradewind.live.daily.sources.DailySource`
(`daily`, `cached`, `listing`, with a `name`, a `label` and a request count) and is found by its
name, the one `fresh_prices` lists:

| how | |
|---|---|
| entry point | the package declares `[project.entry-points."tradewind.price_sources"] NAME = "package.module:Factory"`: installing it in the run's environment (and in the strategies' `python`, when it is another one) is enough |
| environment | `TRADEWIND_PRICE_SOURCE=NAME=package.module:Factory` (several separated by commas); it wins over an entry point of the same name and is inherited by the strategies' workers |
| in the process | `tradewind.live.daily.sources.register(NAME, factory)` (tests) |

The factory is called `factory(cache_dir, session, log=..., grace=fresh_close_grace)` in each
strategy's process; an optional `factory.check()` is called once by the run before any
strategy, and stops it when the source cannot work (its credentials are missing); the run also
asks the strategies' `python` once whether it finds the source, and stops when it does not. The source
reads its own credentials and settings from its own environment variables: Tradewind never
sees them. A name that no installed source has is refused before anything runs. One external
source at most; without one, the symbols IB, Kraken and the public series do not serve stay
stale (cause `no_source` / `fetch_error`). A package, `TRADEWIND_PRICE_SOURCE` or `register`
of the name `pwb` wins over the shipped one.

### IB first

Before the strategies run, the run itself (not the strategies' processes) opens **one**
read-only connection to TWS / IB Gateway, on the account's host and port and on a client id of
its own (`fresh_ib: {client_id: 957}` or `--ib-data-client-id`; the account's `--client-id` is
refused). The same guards as the account apply: a paper port, every managed account `DU...`.
It takes the union of the symbols the strategies are expected to load -- the last sessions'
price caches and each sleeve's last cached book -- asks IB one daily request per symbol and
writes the answers next to the external source's:

| | |
|---|---|
| stocks, ETFs, ADRs | `Stock(symbol, "SMART", "USD")`, a share class with a space (`BRK.B` -> `BRK B`); `ADJUSTED_LAST`, `endDateTime=""`, regular hours, over `fresh_ib.duration` (`3 M`): one request gives the day's close (the raw close) and a history adjusted for splits and dividends, like an adjusted daily series. Cache: `DIR/prices/SESSION/IB_ADJUSTED_LAST/SYMBOL.json` |
| SPX, VIX | `Index(symbol, "CBOE")`, `TRADES`: the indices' real levels. The VIX no longer needs VIXY (or `fresh_index_proxy_approximate`) for its price; the proxy remains the fallback. `IB_TRADES/` |
| spot forex | IDEALPRO `MIDPOINT` in IB's direction, turned into the book's (`JPYUSD` = 1 / `USD.JPY`). Until the paper user has the "IDEAL FX" market data (error 162 on 2026-11-21), every pair falls back on the external source; once it is shared, the same run serves them. BRL, CLP, IDR, INR and ISK have no IDEALPRO pair: never asked. `IB_MIDPOINT/` |
| never IB | crypto, rates, commodities |

The strategies' processes read those files and never connect. A symbol goes to the external
source when its file is missing (a symbol no earlier run loaded), says an error -- 200 (no contract:
a delisted name), 162 other than a pacing violation (no permission, no data), 354, 10089,
10090 --, or has no final bar for the session. With `--fresh-prices ibkr` alone, those symbols
stay stale instead.

**Pacing.** Daily bars are not under IB's 60-requests-in-10-minutes rule (that one is for bars
of 30 seconds or less): up to `fresh_ib.concurrency` (40) requests at a time, a pacing
violation waits 10, 20, 40 then 80 s, each request is given `fresh_ib.timeout` (90 s). The
contracts' conIds are kept in `DIR/prices/ib_conids.json` for a week (qualifying 1 200
contracts took 48-76 s on 2026-11-21, their history 28-38 s); a conId IB no longer knows is
qualified again. If IB cannot be reached, the day's warnings say so and the external source
serves every symbol.

**IB against the external source.** When both answers are at hand (the external source's
already in its cache), the last common close is compared: the gap is in the worker's summary
(`crosscheck`), and a gap above 0.5 % is logged. On 2026-11-20 the two agreed to the cent on
the 19th for 99.7 % of 1 199 names; on the 20th only 50.1 % did, because the other source's bar
of the day was not final at 21:47-22:01 UTC (it matched IB the next morning). IB's volume is
not the consolidated volume (about 0.58 x the other source's); a load with `adjust=False` gets IB's
adjusted closes for the days after the anchor (they differ from the raw ones only before an
ex-date inside that window).

**The day's bar.** A bar dated on the session is taken only if it was read after the close
plus `fresh_close_grace` minutes -- stocks and indices 16:00 New York (early closes included)
plus 15, forex 17:00 New York plus 15 -- for IB's bars and the external source's alike;
otherwise the symbol has no bar for the session (IB: the external source is asked; the
external source: the symbol is stale), and a rerun after that time asks again.
`source_equity` / `source_fx` give the external source a grace of its own: 15 minutes would
not have caught the provisional bars read at 21:47 UTC on 2026-11-20 (47 minutes after the
close); with IB first, the external source serves only the few symbols IB does not.

The report of the day has one line on who served the prices:
`fresh prices (ibkr,NAME): 1224 symbol(s), IB 1199 (98.0%), LABEL 21 (1.7%), stale 4 (0.3%);
IB collection 41 s (1199/1203 asked)` (`LABEL`: the external source's label).

### The splice (every source)

| | |
|---|---|
| what a source gives | stocks and ETFs: recent daily bars with an adjusted close; currency pairs: daily rates; crypto: daily closes in USD. Indices: IB's levels, a public series, or their proxy ETF's returns (below). |
| not covered | commodities, bonds, and an index without a proxy. A live series of these datasets that is behind is stale, listed as not covered. |
| cache | `DIR/prices/SESSION/...`: each answer is read once a session, shared by the strategies, the `--send` run and a rerun after an error (an external source keeps its own folders there). |

**The junction.** The anchor is the last day both sources have before the dataset's last
bar. That bar is skipped because the monthly source sometimes downloads it during the
session, as a partial bar. The chain factor `k` is the dataset's adjusted close divided
by the source's on the anchor. The dataset's history up to the anchor is divided by `k`,
so its returns do not change. The bars after the anchor are the source's own, so the last
close is the price the account trades at. A dividend or a split between the two cut-offs
then reads like an event the adjusted series has taken in. It is not "un-adjusted" at the
junction, and orders are not sized in pre-split shares.

**The check.** `k` must agree within the tolerance on the anchor and the four common days
before it. Otherwise the two sources do not quote the same series (a reused ticker, a split
one of them missed), and the symbol is refused. A dataset last bar more than 0.5 % away from
the source's is replaced and listed in the proposal's warnings.

| kind | default tolerance | why |
|---|---:|---|
| `equity` (stocks, ETFs) | 0.5 % | one series, two vendors |
| `fx` (EUR, GBP, JPY, CHF, CAD, AUD, NZD, NOK, SEK, DKK against USD) | 0.5 % | |
| `fx_minor` (every other currency) | 1.5 % | the two sources fix at different hours: KRWUSD moved by 1.01 % over five days on 2026-11-19 |
| `crypto` | 0.5 % | |
| `index` (an index against its tracking ETF) | 1 % | the ETF's adjusted returns carry its dividends |

`fresh_price_tolerance` in the meta-portfolio changes them, by kind or by symbol
(`{fx_minor: 0.02, CHGG: 0.01}`); a single number sets every kind.

**Indices through a proxy ETF.** An index of `Indices-Daily-Price` that is behind is
continued with the returns of its *proxy*: by default the ETF substitute the orders already
use (`substitutes`, `SPX -> SPY` and here `VIX -> VIXY`), or `fresh_index_proxies`
(`{}`: none). The anchor is chosen as above; the index keeps its own levels up to it, and each
later bar is `level(anchor) x ETF(day) / ETF(anchor)` (adjusted closes). An ETF that tracks
its index (SPY, IVV, VOO for SPX; QQQ for NDX; IWM for RUT; DIA for the Dow) is checked like
a splice, at the `index` tolerance. **An ETF that does not track its index is not chained by
default.** VIXY holds short-dated VIX futures: its level is not the VIX's, its daily moves are
roughly half the VIX's, and the roll costs it several percent a month in contango. A strategy
that reads the VIX's *level* -- the 15 / 30 / 50 gate of the VIX-options sleeve -- would be
fed a level that drifts away from the index. Such an index stays stale, with that reason
("its proxy VIXY does not track VIX in level"), and goes to the stale-symbol policy below. To
chain it anyway, list it: `fresh_index_proxy_approximate: [VIX]` -- only for a strategy that
reads the index's returns, or whose gate is far from its thresholds; the bars are then
unchecked and the log says they are an approximation.

**Signals from a public daily series.** Some symbols only feed a signal and have a public
daily equivalent of the same quantity, published without a key: `US10Y` from FRED's `DGS10`;
`DE10Y` from the Bundesbank (`BBSIS` Svensson curve, 10 years); `CA10Y` from the Bank of
Canada's Valet (`BD.CDN.10YR.DQ.YLD`); `JP10Y` from Japan's Ministry of Finance (JGB constant
maturity, `10Y` column of `jgbcme.csv` and `jgbcme_all.csv`); `GB10Y` from the Bank of
England's IADB (`IUDMNZC`, 10-year nominal zero coupon) -- each yield turned into the dataset's
unit `100 / (1 + y)^10` -- and `VIX` from FRED's `VIXCLS`, or Cboe's `VIX_History.csv` when
FRED cannot be read (the same level). They are asked before a proxy ETF, and after IB's own
index levels when the run has them: when IB's levels are refused (they disagree with the
dataset's), the public series is still tried before the symbol is left `diverged`. Every
request declares its `User-Agent` (`tradewind/<version> (+https://github.com/paperswithbacktest/tradewind; ...)`),
two requests to the same host are at least 2 s apart, answers are cached per session
(`prices/DATE/public/`), and a server that refuses access (HTTP 401, 403, 451) is not asked
again. The junction (`public_prices.py`): the factor is the *median* of the
ratio dataset / public over the last 20 common days up to the anchor, so one bad day in either
series does not move it; the splice is refused (cause `diverged`) when the factor is more
than 0.5 % from 1 for an index level (2 % for a 10-year price, about 20 bp of yield) or when
the median gap is above 0.5 %; a single day beyond 2 % keeps the splice and raises the
`public_series_gap` alert with the days. For a yield the report also gives the gap in basis
points. Measured on 2026-11-24: `US10Y` against `DGS10`, median 0.65 bp (largest 4.2 bp) over
the 20 days to 2026-10-29, factor 1.00019; `VIX` against `VIXCLS`, factor 1.000000 and a median
gap of 0, but the dataset's VIX differs from the published close on several Thursdays
(2026-10-15: 19.99 against 16.46, 21 %), hence an alert. Measured on 2026-12-05
(`tools/check_public_series.py`, the 20 days to 2026-10-29, then the dataset's last bar of
2026-10-30 against the public value of that day): `DE10Y` factor 1.00495, median 5.1 bp, last
bar -8.1 bp; `CA10Y` 1.00000, 0.9 bp, +1.9 bp; `JP10Y` 1.00211, 2.2 bp, -4.7 bp; `GB10Y`
0.99804, 2.3 bp, +1.5 bp.

*The factor `k` is carried onto the new bars.* A new bar is the public value, in the dataset's
unit, times `k`: the basis between the two series at the junction is kept, so that the
continued series has no jump. For a yield, a factor `k` moves the yield read back from the new
bars by about `(1 + y) ln(k) / 10`, some 10 bp of yield for 1 % of price: up to about 20 bp at
the 2 % offset the junction accepts. The new bars are then the publisher's yield plus that
constant basis, not the publisher's number itself. The basis is in the report: `factor` and
`yield_gap_bp` (median and largest gap, in basis points of yield, over the checked days). On
2026-12-05: `DE10Y` k 1.00495, about 5 bp below the Bundesbank's yield; `JP10Y` k 1.00211,
about 2 bp below the MoF's; `GB10Y` k 0.99804, about 2 bp above the Bank of England's;
`CA10Y` k 1.00000.

*The Bank of England's convention.* The Bank of England's yields are read off a fitted curve
(the variable roughness penalty spline of Anderson and Sleath, 2001), from gilt prices, green
gilts excluded, Actual/Actual. They "are continuously compounded and quoted on an annual
basis" (Bank of England, "Yield curves", statistics pages), while the dataset's price index
is `100 / (1 + y)^10`, annual compounding. Tradewind puts the published number into that
formula as it is, without turning it into an annual rate: that is how the dataset's `GB10Y`
reads it. On 2026-10-30 the Bank's 5.2767 % gives a price of 59.797 against the dataset's
59.712 (+1.5 bp). Turned into an annual rate first (`e^y - 1` = 5.418 %), it would give 58.998,
1.2 % of price or about 13 bp away. Whatever basis is left goes into `k`, as above. `IUDMNZC`
is a zero-coupon yield; the Bank's par yield (`IUDMNPY`) agrees too (median gap 0.065 % on
the same days) but is not used.

FRED publishes a day's value the next business day, the Bank of
England two to three days later: at the evening run such a series usually ends a session or
more before, and the symbol stays stale with the cause `lagged` (a signal a day or two old,
instead of frozen at the monthly refresh). Two yields stay `no_source`, with the reason:
`CH10Y` (the Swiss National Bank publishes it, but for non-commercial use only) and `AU10Y`
(the Reserve Bank of Australia's daily table refuses automated access, and that refusal is
respected; FRED and the OECD only have a monthly rate). Attribution of the sources: Deutsche
Bundesbank; Bank of Canada; Ministry of Finance Japan (Public Data License 1.0); Bank of
England (Open Government Licence); FRED; Cboe. `fresh_public_series: false` turns the public
series off.

**Stale symbols.** A symbol is *live* when its last bar is within 45 days of the session.
Older ones are delisted names and are left as they are. The market's last close is SPY's
last fresh bar, so a holiday is not counted as a missing day. A live symbol still
ending before that close after the top-up is *stale*, with a cause:

| cause | meaning (2026-11-19 examples) |
|---|---|
| `delisted` | the external source's listing gives a delisting date (BZH, KVUE, ROKU, WBD) |
| `relisted` | the ticker was listed anew after the dataset's last bar, another security (NG: "Nova Gold Corp" since 2026-11-11, no common day) |
| `silent` | the external source's series stops too and the name is not delisted (WPRT: active, no bar after 2026-10-23) |
| `diverged` | the two sources disagree beyond the tolerance (CHGG 0.80 %, SID 0.94 %) |
| `unknown` | the external source does not know the symbol (IDRUSD) |
| `no_source` | no source for the dataset, or an index whose proxy is not chained; a 10-year yield with no public daily series (DE10Y) |
| `fetch_error` | the external source could not be read, or no listed source served the symbol |
| `lagged` | continued from a public daily series that publishes the day's value the next business day (US10Y to the session before) |

The listing is read once a session (cached with the bars), and only when a stock is
stale. What happens next is the meta-portfolio's `stale_symbol_policy`:

| policy | the strategy | the stale symbol | the day |
|---|---|---|---|
| `hold` (default) | runs on the symbol's rows as they are (its price frozen at its last bar) | its target is what the account holds: no order on it, never a new line | proposed, alert `stale_symbol`, exit code 4 |
| `close` | the same | its target is 0: the holding is sold at the open | proposed, alert `stale_symbol`, exit code 4 |
| `block` | stops at the first stale load, its books are not cached | -- | nothing proposed, exit code 3 (the behaviour before this option) |

`hold` is the default because it is the one that never trades on a price that could not be
checked: a delisted name is settled by the broker (cash, or the acquirer's shares) and an
order on it would be refused anyway (KVUE has no IB contract); a name whose two sources
disagree (CHGG, SID) is still trading, and selling it on a data glitch is a trade the
strategy did not ask for. `close` is for a book that must not carry a line it cannot price.
Under both, the exact book keeps the strategies' intent, so the tracking shows the
difference as *untraded*. An index is frozen under its substitute (VIX -> VIXY at the
account): that freezes the substitute for every sleeve that trades it.

**The guard.** A sleeve with more than `stale_symbol_max_weight` (20 %) of its gross on stale
symbols -- each line counted at the larger of its position and its target, at the book's
close -- is in error: under `sleeve_error_policy: skip` (the default) it is set aside for the
day and the others are proposed ("A sleeve in error"); under `block` the run proposes nothing
(exit code 3). The report gives the share and the symbols. **A symbol the meta-portfolio
never trades is not counted in that share**: a currency without an IDEALPRO pair (BRLUSD,
CLPUSD, ISKUSD), an index without a substitute, `exclude_symbols`. No order is ever proposed
on it, stale or not; it is still listed among the stale symbols (`never traded (...): no
order, not counted in the sleeve's stale share`) and its effect stays in the tracking's
`untraded` term. Before, the three Latin-American and Icelandic pairs made 37.8 % of the gross
of `business_cycles_and_currency_returns` and set the sleeve aside every evening, because
their fresh bar is not out yet at the run. A sleeve that only reads a stale
index (SPX for the free-lunch sleeve, without a proxy) has no close at the session and is in
error the same way.

The `stale_symbol` alert lists each symbol with its last bar, its cause and what was done
(`held at +120, no order (the strategies' book wanted +0)`), and the report has a table of
them with the share of each sleeve's gross. Run the day again later: the answers already
read come from the cache.

Bars dated after the last session whose close (16:30 New York) has passed are never taken.
A run at 22:00 Paris uses the day's close. The books of a fresh run are cached apart from the
others (`books/latest-DATE-fresh/`).

## Procedure for the paper account

**Once:**

1. Open TWS (or IB Gateway) and log in with the **paper trading** login. The account id
   starts with `DU`.
2. *Global Configuration > API > Settings*: tick *Enable ActiveX and Socket Clients*; port
   **7497** (Gateway: 4002); *Trusted IPs* 127.0.0.1; untick *Read-Only API* (the propose
   run connects read-only on its own side, and sending needs it unticked).
3. The account's currency is read off the account ("The account's currency" above): set
   `capital:` in it (or `capital_currency: USD`), and `account_currency:` if you want the run
   to check it. Until IB publishes its own USD rate (once the account holds USD), the rate is
   PWB's `<CUR>USD` series, or `--base-fx-rate` (EURUSD: the price of 1 EUR in USD).
4. Dry run without TWS: `--broker sim --replay 20` replays the last 20 closes on a simulated
   account (below).

**Every trading day, evening:**

1. TWS paper is open and logged in (it logs out once a day: log in again if needed, or let
   [IBC](keeping-ib-gateway-running.md) do it).
2. `--propose`, then read `orders/DATE.md`: the data's date, the NAV, the gross and net
   exposure, each sleeve's units, the orders, the warnings.
3. `--send` if it looks right. Market-on-open orders are accepted until shortly before the
   open (9:28 New York, 15:28 Paris). Send them in the evening or the next morning.
4. To stop everything: `touch ~/pwb-paper/KILL`. `--send` then refuses to send anything until
   the file is removed.

The proposal lists orders that IB will refuse (an unknown ticker, a short with no borrow),
and the send reports them as `rejected`. With *Read-Only API* still ticked, every order is
refused (warning 321) and reported as `rejected`. Tracking then shows them as rounding.

## The scheduled day

`python -m tradewind.live.daily.session` is the day in one command, for a scheduler. It takes
the same options as `python -m tradewind.live.daily` (`--meta`, `--dir`, `--broker`,
`--fresh-prices`, `--send`...) and adds the calendar, the run-once rule, the report of the day
and the alerts:

```bash
python -m tradewind.live.daily.session --meta meta.yaml --dir ~/pwb-paper --broker sim \
    --fresh-prices ibkr                    # add --send to place the orders
```

1. **The session** is the last NYSE session whose close is 30 minutes behind
   (`--close-margin`), read in New York time from Tradewind's NYSE calendar (holidays, the
   13:00 early closes, daylight saving). Before the close the run works on the previous
   session; on a holiday or a weekend it finds the last session done and does nothing.
2. **Once per session.** `daily.lock` keeps two runs apart (the second exits with 7), and
   `sessions/SESSION.json` records how far the day went. A session already proposed is not
   run again (`--force` proposes it again); a second run with `--send` sends a proposed
   session; a session sent, or whose send started, is never sent again. Any run after that
   prints the stored summary and returns the stored exit code.
3. Fresh prices, signals and the proposal, then the send (with `--send`), as
   [above](#the-daily-command), on the session's close: every sleeve must have it.
   Market-on-open orders are sent only before 09:28 New York of the next session; later, the
   day is proposed only and the alert `missed_open` is raised.
4. **Reconciliation:** the account's positions against the previous session's positions plus
   the orders sent then (`fills_mismatch`), and the orders still working at the broker
   before the day's orders (`orders_working`).
5. **The report of the day**, `reports/SESSION.md` and `reports/SESSION.json` (and
   `reports/latest.*`): a one-line summary, the portfolio's value and the day's change, the
   orders proposed, sent and filled at the day's open, the gap to the backtest and its terms,
   each sleeve's close, units and state (error, stale symbols), the stale symbols, the
   reconciliation, the shorts' borrow fee and cost of carry, the age of the point-in-time
   universe, the warnings and the alerts.

```text
2026-12-15 DONE | NAV 110,214 (+0.19%) | gap to backtest -38 (-0.03%) | orders 14 proposed, 14 sent, 12 filled | alerts: none
```

### Alerts and exit codes

| alert | raised when |
|---|---|
| `stale_prices` | nothing proposed: the sleeves in error weigh more than `sleeve_error_max_weight` of the summed weights, or `sleeve_error_policy: block` and a sleeve has no book at the session's close (data behind) or more than `stale_symbol_max_weight` of its gross stale, or `stale_symbol_policy: block`; the report lists the symbols and the sleeves |
| `sleeve_skipped` | proposed without a sleeve in error, set aside for the day under `sleeve_error_policy: skip` ("A sleeve in error"); one alert per sleeve with its weight, the cause and the lines kept for it |
| `stale_symbol` | proposed anyway: symbols still stale after the fresh-price top-up, held or closed by `stale_symbol_policy` ("Fresh prices"); one line each with the last bar and the cause |
| `run_failed` | the run failed, or a strategy failed under `sleeve_error_policy: block`; every sleeve is still run, and those in error are listed |
| `broker_unreachable` | the account cannot be opened or read (TWS / IB Gateway closed or logged out) |
| `tracking_gap` | the cumulative gap to the backtest is above `--alert-gap` of the NAV (1 %), or the day's gap above `--alert-gap-day` (0.5 %); compared in the account's base currency (`base_currency`, else the account's currency: an EUR account is judged on `gap_cum_base` / `nav_base`), the USD gap given in the message |
| `daily_loss` | the day's loss is beyond `--alert-loss` of the previous NAV (3 %) |
| `orders_rejected` | the broker refused or cancelled orders sent |
| `fx_position_unreadable` | forex orders not sent because their position cannot be read (spec/07 § 7.4); the other orders were sent |
| `orders_journal_corrupt` | a line of `ib_orders.jsonl` is not a JSON object: named with its number; the pair it concerns (every pair read from the journal when it names none) is refused until a `reset` line below it; the session goes on |
| `orders_unfilled` | an order of the runner that IB reports done with nothing filled (cancelled, expired, inactive), found at the start of the session, with IB's status and reason ("not given by IB" after the gateway's nightly restart) |
| `missed_open`, `kill_switch` | `--send` asked but nothing sent: past the open's cut-off, or `KILL` present |
| `send_interrupted` | a send started and did not finish: check the broker's orders by hand |
| `fills_mismatch`, `orders_working` | the reconciliation above |
| `symbol_watch` | a held or targeted name whose data stopped or froze, or a hard-to-borrow short ("Names to watch") |
| `out_of_universe` | proposed: a name a sleeve holds outside its point-in-time universe was not bought, or not added to, for it (`out_of_universe_policy`, "Names outside a point-in-time universe"); one line each with the sleeves (legs), what the books want, what is held and the target kept |
| `universe_age` | the point-in-time universe a sleeve uses ends more than `universe_max_age_days` (35) calendar days before the session: its last composition is carried forward, entries and exits since are not seen ("The age of the universe"); the sleeves are listed |
| `short_borrow` | a short with a fee at or above `borrow_fee_alert`, or with no or too few shares to borrow ("The cost of borrowing the shorts") |
| `public_series_gap` | proposed: a signal continued from a public daily series has a day more than 2 % away from the dataset's in the checked window (the splice is kept: the median agrees); one alert per symbol with the days ("Fresh prices") |
| `fx_policy` | a currency policy is declared and a short rate of the carry was not read (the carry is taken as 0 until it is), or the account's items by currency leave too much of its NAV unexplained (no hedge order proposed) ("The currency policy") |

| exit code | |
|---|---|
| 0 | done, no alert (or nothing to do) |
| 2 | usage: options, meta-portfolio file |
| 3 | stale prices, or too many sleeves in error: nothing proposed; run it again later |
| 4 | done, with alerts (stale symbols and sleeves set aside, names held outside a universe included: proposed) |
| 5 | the run failed |
| 6 | the broker is unreachable |
| 7 | another run holds the lock |

**Notification.** `--notify-cmd "COMMAND"` (or `TRADEWIND_NOTIFY_CMD`) runs a command of yours
when the day has an alert (`--notify always`: every day). It gets the summary on its
standard input, and `TW_DAILY_SESSION`, `TW_DAILY_STATUS`, `TW_DAILY_EXIT_CODE`,
`TW_DAILY_SUMMARY`, `TW_DAILY_REPORT_MD` and `TW_DAILY_REPORT_JSON` in its environment. It is
given a minute; its exit code goes into the JSON report. Tradewind sends nothing itself:
the command is where a mail, a chat message or a phone notification is plugged in.

### Scheduling

Examples in [`docs/examples/schedule/`](examples/schedule/tradewind-daily.sh) (nothing is
installed by Tradewind):

| file | for |
|---|---|
| [`tradewind-daily.sh`](examples/schedule/tradewind-daily.sh) | the wrapper the schedulers call: the paths, the options, the secrets read from `~/.config/tradewind/daily.env`, a log per day in `DIR/logs/`. Proposals only unless `TRADEWIND_SEND=1` |
| [`com.paperswithbacktest.tradewind-daily.plist`](examples/schedule/com.paperswithbacktest.tradewind-daily.plist) | launchd on a Mac: weekdays at 22:45 Paris time |
| [`tradewind-daily.cron`](examples/schedule/tradewind-daily.cron) | cron on a server: `CRON_TZ=America/New_York`, weekdays at 17:15 New York |
| [`tradewind-daily.service`](examples/schedule/tradewind-daily.service), [`.timer`](examples/schedule/tradewind-daily.timer) | systemd: `OnCalendar=Mon..Fri 17:15 America/New_York`, `Persistent=true` |

**Daylight saving.** The US and Europe change their clocks on different Sundays: New York is
6 hours behind Paris, and 5 during two to three weeks in March and in October-November. A
schedule in Paris time at 22:45 is 16:45 or 17:45 in New York, after the close all year (the
tests check every weekday of a year). On a server, schedule in New York time (`CRON_TZ`,
systemd's time zone in `OnCalendar`); with a cron that only knows UTC, run twice (21:45 and
22:45 UTC): the run decides from the NYSE calendar, and the second run finds the session done.

**Holidays** need nothing in the schedule: the run reads the NYSE calendar, and a holiday's
run finds the last session done. A run missed (the Mac asleep, the server down) happens at the
next wake or boot (launchd, `Persistent=true`): it does the session it missed, and sends only
if the next open has not passed.

**Install on the Mac** (by hand, after editing the paths):

```bash
cp docs/examples/schedule/tradewind-daily.sh ~/pwb-paper/ && chmod +x ~/pwb-paper/tradewind-daily.sh
mkdir -p ~/.config/tradewind && touch ~/.config/tradewind/daily.env   # the secrets: an external source's key...
chmod 600 ~/.config/tradewind/daily.env
cp docs/examples/schedule/com.paperswithbacktest.tradewind-daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.paperswithbacktest.tradewind-daily.plist
sudo pmset repeat wakeorpoweron MTWRF 22:40:00     # optional: wake the Mac for the run
```

For an IBKR paper account, TWS or IB Gateway must be running and logged in at the time of the
run (`BROKER=ibkr` in the wrapper); IB Gateway with its daily auto-restart is the usual choice
on a machine without a screen. [Keeping IB Gateway running](keeping-ib-gateway-running.md)
starts and logs it in unattended with IBC (launchd and systemd examples), and handles the
daily restart and the Sunday logout.

## Files

| file | what |
|---|---|
| `orders/DATE.md`, `orders/DATE.csv` | the proposal (and the send status of each order) |
| `tracking.csv` (`.parquet` with pyarrow) | one row per day: realised and expected NAV, gap and its terms, gross, net, positions |
| `positions.csv` | one row per day and symbol: held, exact target, rounded target, close |
| `tracking.png` | realised against expected NAV, and the cumulative terms of the gap |
| `state.json` | the units, the books and the account at each close: the next day's starting point |
| `books/DATE/SLUG.json` | each strategy's books, as its run gave them |
| `sim_account.json` | the simulated account (`--broker sim`) |
| `ib_orders.jsonl` | the IBKR orders journal, append-only: orders sent (with IB's order id), executions of forex orders, orders IB reports done (status, filled, reason), `opening` and `reset` lines (spec/07 § 7.4-7.5) |
| `reports/SESSION.md`, `reports/SESSION.json` | the report of the day (`session`) |
| `sessions/SESSION.json`, `daily.lock` | how far each session went, and the lock of the run in progress |

## Live against backtest

The **expected NAV** is a backtest of the meta-portfolio built from the strategies' own
backtests. It holds `k_s` units of each strategy, and like them it decides at a close and
trades at the next open. Over a day, it changes by `Σ k_s × (change of the strategy's NAV)`.
On the day after a reset, the old units are kept overnight. It does not depend on the
account. The **gap** is the account's change minus the expected change. It splits into
terms computed from the same prices, which add up to the gap when nothing else happens:

| term | what it measures |
|---|---|
| `rounding` | held book against the planned exact book: lots, orders under the minimum, orders not sent, not filled or rejected |
| `untraded` | planned book against the strategies' backtests: an order a strategy's backtest refused at the open (its cash check) that the account executed, and the excluded symbols |
| `timing` | execution against the open the backtest fills at: `Σ fills quantity × (open − fill price)` |
| `costs` | the backtests' costs at the units minus the commissions and spreads paid |
| `fx` | an account in another currency than USD: its cash in that currency valued at the day's rate (`base_cash(t-1) × (rate(t) − rate(t-1))`) |
| `residual` | everything else: interest, dividends and corporate actions the account books, data revised between two runs, a strategy whose fills are not at the open |

`gap_cum_ex_fx` (and `gap_day_ex_fx`) is the gap with the `fx` term taken out: the tracking
error of the replication itself, in USD, next to the total gap in the report.

On the simulated account with no costs and fractional shares, the gap is zero to the cent:
the tests check it over 20 closes. With lots, costs and slippage, the residual stays at
zero, and the other terms add up to the gap.

## Simulated account and replay

`--broker sim` keeps an account in `sim_account.json` and fills every order at the next
open. Costs follow the harness: `--sim-costs harness` (the default) charges each symbol the
half-spread the strategy's own backtest charges it, and `--sim-commission ibkr_tiered` adds
IBKR's tiered commission.

`--replay N` runs each strategy **once** up to the last close and replays the last N closes
from that run. A strategy is causal, so its book at a past close is the same as if the run
had stopped there. Only the prices are cut at `--as-of` (`get_pricing`). A strategy that
reads other datasets sees them in full, so a replay of past days is a check of the
mechanics, not a new backtest.

From Python, the same pieces are `MetaPortfolio`, `PwbProvider` / `EngineProvider` (Tradewind
strategies built by a function), `ReplayProvider`, `SimAccount` / `IBPaperAccount` and
`DailyRunner` ([reference](reference/live.md)).

## Limits of this first version

- Each strategy runs its full history every day. A small book takes seconds; a 2 000-name
  universe takes several minutes and a few GB. The strategies run one after the other.
- Fresh prices from an external source alone cost one request per live symbol a session. A
  strategy that loads a 2 000-name universe makes up to ~2 000 requests, about 27 minutes at
  75 a minute, the first time in a session; with `ibkr,NAME` IB serves them in a minute or two
  and the external source only the rest. The next strategies and the `--send` run read the cache.
- The symbols IB is asked for are those of the last sessions and of the sleeves' last books: a
  symbol a strategy loads for the first time goes to the external source that day, to IB the next.
- US stocks and ETFs, IDEALPRO spot forex against USD, and indices through a substitute.
  A strategy that trades another series that is not an instrument (spot commodities,
  reconstructed bond prices) needs a tradable variant first. Until then, exclude it or its
  symbols.
- The cap applies to the planned book at the close. Marked at the next close, the account
  drifts with prices, so keep `max_gross` below IB's limit.
- At-close and conditional orders (limit, stop) are listed in the proposal's warnings and
  are not part of the target.
