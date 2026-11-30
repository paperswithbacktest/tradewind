# 14. Options as derivatives: margin of short options, options on futures, AM settlement, roll costs

Proposal and implementation, 2026-11-30 (`src/tradewind/option_margin.py`,
`src/tradewind/options.py`, `src/tradewind/broker.py`, `tests/test_option_derivatives.py`),
for the 0.0.4 release. It completes spec/06 § 5 (listed options: contract, multiplier,
pricing, exercise and assignment at expiry) and spec/09 (futures) where a strategy trading
derivatives still met a gap. Sources: the public strategy-based margin rules of the US
options exchanges (the Cboe margin manual), the public contract specifications of options
on futures (CME Group: one futures contract per option, exercise into a futures position at
the strike), the public description of the special opening quotation of AM-settled index
options (Cboe), QuantConnect Lean's public documentation of option buying power and of
future options. The code is Tradewind's own; no backtrader source was read (`CLEANROOM.md`).

## 1. What was already there, and what this adds

| | before (spec/06, spec/09) | added here |
|---|---|---|
| multiplier | options (100, or the table's `shares_per_contract`) and futures | -- |
| margin | futures: initial and maintenance per contract, daily settlement, margin calls | short options: the strategy-based requirement with covers and spread offsets, all-or-none spread orders, a daily margin call; opt-in (§ 2) |
| expiry | options: exercise by exception (0.01), assignment in full, physical or cash, PM settlement; futures: no delivery, `at_expiry` | options on futures deliver futures (§ 3); AM settlement at the next open (§ 3.2) |
| roll | two orders, each with its fee and slippage | checked against the published futures cost table (§ 4); `set_models` keeps a futures contract's margin (§ 4) |

Every new behaviour fires only for an option feed added with `margin=`, an option whose
underlying is a `FutureData`, a contract with `settle_at="open"`, or a futures contract
given its own models by `set_models`: plain runs execute the code they ran before (§ 5).

## 2. The margin of short options (`OptionMargin`)

`add_options(..., margin=OptionMargin(rates=EQUITY))` gives every contract added a
buying-power model that keeps the account's cash rule (premiums are paid and received in
cash, spec/06 § 5.2) and adds one condition: an order that **opens or adds to a short
position** must leave the cash at least equal to the requirement of every uncovered short
option of the account, this one included. Buying, reducing and closing never ask for margin.

* **Requirement of one uncovered short contract**, per share then times the multiplier: its
  market value plus `max(rate × spot − out-of-the-money amount, floor × base)`, base being
  the spot for a call and the strike for a put. `EQUITY` = (20 %, 10 %), `BROAD_INDEX` =
  (15 %, 10 %). The market value is the option's last close (its check price at the batch,
  its fill price at the fill); the spot is the underlying's last close.
* **Covers.** Long shares of the underlying cover short calls, short shares cover short
  puts, `multiplier` shares a contract, in the order of the securities; a covered contract
  needs nothing (stock underlyings only).
* **Spreads** (§ 2.2). A short option paired with a long one of the same underlying, type
  and multiplier expiring no earlier needs its maximum loss only.
* **Options on futures.** Per uncovered short contract: its market value plus the initial
  margin of the futures contracts it would deliver. A conservative bound: an exchange's
  portfolio margin of a far out-of-the-money option is lower. No such table is published.
* **When.** At the batch (phase 5, at the submission bar's close) and again at the fill
  (phase 6, at the fill price), after the cash rule. A refused order consumes nothing of the
  batch's running cash. A reversal from long to short whose short part does not fit fills
  its closing part only. `maintenance_margin` / `initial_margin` give the requirement to a
  profile's margin-call model.
* **Not modelled.** Cash is the only collateral, as for futures (spec/09 § 10.4); no
  portfolio (risk-based) margin; a straddle or strangle is margined as its two short legs
  (the exchanges' "greater of the two legs plus the other's value" is not applied);
  early assignment of a spread's short leg is not modelled.

### 2.2 Spreads and the all-or-none group (`account_requirement`, `option_spread`)

The public rule for a spread: the long option is paid in full; the short one needs the
maximum loss of the pair, the strike difference when it runs against the holder (a call
bought at a higher strike than the one sold, a put bought at a lower one), nothing
otherwise -- a debit vertical, a calendar at the same strike, a debit diagonal ask nothing.
The long must expire no earlier than the short. `account_requirement(broker)` applies the
covers, then pairs each remaining short, the dearest per contract first, with the long of
its underlying, type and multiplier whose pair costs least, while a pair costs less than
the naked contract (greedy, not an optimiser: a book of many crossing spreads may be
margined above the exchanges' best pairing). It returns one `ShortLine` per short
position (`naked`, `paired`, `covered`, amounts).

`option_spread(strategy, [(feed, contracts), ...])` places the legs as one **all-or-none**
group, as the futures calendar spreads of spec/09 § 11.3: at the batch the first leg
checked decides for every leg on their premiums, fees and the requirement after all of
them (offsets included); at the fill the first leg to fill checks the group again at the
fill prices. Refused, no leg fills (Margin), and a refused group consumes nothing. Every
leg must be an option added with `margin=`; a buy-write's shares are bought on their own
(they cover the call once held). Separate orders are offset too, once both legs are in
the batch's positions, but each is checked alone.

### 2.3 The daily margin call (`OptionMarginBook`, `broker.option_margin`)

Created with the first option feed carrying a margin model. At phase 9 of every slice,
after the mark and the futures check, the requirement is computed again at the last
closes. When the cash is below it an `OptionMarginCall(time, cash, requirement, deficit)`
is recorded. `OptionMargin(on_margin_call="liquidate")` (default; the policy of the first
margin model seen): the **naked** short options are bought back pro rata, by market orders
flagged `margin_call` (submitted without the batch's cash check) filled at the next open;
the fraction is `(requirement − cash) / (their requirement − their buy-back value)`,
rounded up per position, so that what remains fits in the cash at the closes of the call;
no new call while those orders are open. Paired and covered contracts are not cut.
`"record"`: the call is recorded at every mark under the requirement and nothing is
traded. With a profile's own margin-call model, the call is recorded only.

## 3. Expiry

### 3.1 Options on futures

`add_options(engine, future_feed, table, symbol=<contract>)` takes a `FutureData` as the
underlying (the table's `shares_per_contract` is the option's multiplier: 50 for an E-mini
option on a 50-dollar future). At expiry, with the futures settlement price of the expiry
day (the future's close is its settlement, spec/09 § 2):

* **physical** (default): an exercised long call or assigned short put gets a **long**
  futures position, a long put or short call a short one, `q × m_option / m_future`
  contracts at the strike. No notional changes hands: the position enters the futures book
  with the strike as its settlement reference, so its mark is `(settlement − strike) × q ×
  m` -- the option's intrinsic value -- and its first daily settlement pays it in cash. A
  position it closes or reduces moves its unsettled P&L at the strike, as a fill would, with
  its realised P&L. From then on the position meets every futures rule (settlement, margin
  call, `at_expiry`).
* **cash**: `quantity × intrinsic × m`, as for any cash-settled option.

### 3.2 AM settlement

`OptionContract(..., settle_at="open")` (or `add_options(..., settle_at="open")`) settles
at the **open of the underlying's first bar after the expiry date**: the bar of the slice
the expiry applies at (phase 3, spec/06 § 5.4). It stands in for the special opening
quotation of monthly index options, which a daily feed does not carry (spec/06 § 8, Q3:
this is the "next open" answer, opt-in; a settlement-price series per index would replace
`_settle`'s body). `"close"` (default) keeps the PM settlement.

## 4. The cost of a futures roll

A roll is two market orders (spec/09 § 6); its cost is what those fills cost. Checked here
against the published `Futures-Yearly-TransactionCostParams` (one row per contract and
year: `symbol`, `year`, `spread_bps`, `lambda_bps`, `roll_bps`, ...):

* its `symbol` is the contract symbol of the published daily futures table: all 14 213 of
  the cost table's contracts are in `Futures-Daily-Price`'s `contracts.parquet` (checked on
  2026-11-30), so `CostTable.from_frame(table)` keys the realistic profile per contract and
  year without an alias;
* under `set_profile("realistic", costs=...)` each leg pays half **its own contract's**
  spread on its notional, `|q| × price × multiplier × spread_bps / 2 / 1e4` (tested: 2 bp on
  the old contract, 5 bp on the new);
* `roll_bps` (the measured cost of the calendar spread) is not read: the two legs are
  charged separately, which is how the orders fill (spec/09 § 11.4);
* `broker.set_models(feed, fee=...)` on a futures contract used to replace its
  `FuturesMargin` by the account's cash model: its orders were then checked against their
  full notional (in the test, two contracts of 50 000 each against 100 000 of cash: the
  first order refused, no position, no roll). It now keeps the buying power of the feed's kind when only
  another model is swapped; passing `buying_power=` or a whole `ModelSet` still overrides it.

## 5. What stays unchanged

No default changes. `tools/nav_parity.py`: 83 runs (12 129 marks, 40 175 orders) identical
bit for bit to `main` (`912fcd2`); the similarity gate passes (19 allowed, 0 new); 587 tests
pass, 5 skipped (with § 2.2-2.3; same parity and similarity after them).

Real data (2026-11-30): CL held one contract rolled on volume, 2019-01 to 2020-02, from the
published daily futures table: 14 rolls; with the oracle profile the rolls cost nothing,
with `set_profile("realistic", costs=CostTable.from_frame(<the CL rows of the published
futures cost table>))` they cost 2 171.23 in fees over the 28 legs.

## 6. Questions for Édouard

Answered by the coordinator on 2026-11-30: the daily margin call (§ 2.3) and the spread
offsets with an all-or-none group (§ 2.2) are in 0.0.4. Still open:

1. **Straddles and strangles.** Apply the exchanges' "greater leg plus the other's value"?
2. **Margin of options on futures.** Keep the conservative bound, or approximate the
   exchange's scan (futures margin × |delta|) until a table exists?
3. **Default.** Should the realistic profile install `OptionMargin` on every option feed?
