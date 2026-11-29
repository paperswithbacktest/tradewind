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
| margin | futures: initial and maintenance per contract, daily settlement, margin calls | short options: the strategy-based requirement, opt-in (§ 2) |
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
* **Covered calls.** Long shares of the underlying cover short calls, `multiplier` shares a
  contract, in the order of the securities; a covered contract needs nothing.
* **Options on futures.** Per uncovered short contract: its market value plus the initial
  margin of the futures contracts it would deliver. A conservative bound: an exchange's
  portfolio margin of a far out-of-the-money option is lower. No such table is published.
* **When.** At the batch (phase 5, at the submission bar's close) and again at the fill
  (phase 6, at the fill price), after the cash rule. A refused order consumes nothing of the
  batch's running cash. A reversal from long to short whose short part does not fit fills
  its closing part only. `maintenance_margin` / `initial_margin` give the requirement to a
  profile's margin-call model.
* **Not modelled.** No margin call on short options between orders (a requirement that
  grows with the market is enforced at the next order on an option); no spread or straddle
  offsets (a vertical spread is margined as its short leg alone); cash is the only
  collateral, as for futures (spec/09 § 10.4).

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
bit for bit to `main` (`912fcd2`); the similarity gate passes (19 allowed, 0 new); 581 tests
pass, 5 skipped.

Real data (2026-11-30): CL held one contract rolled on volume, 2019-01 to 2020-02, from the
published daily futures table: 14 rolls; with the oracle profile the rolls cost nothing,
with `set_profile("realistic", costs=CostTable.from_frame(<the CL rows of the published
futures cost table>))` they cost 2 171.23 in fees over the 28 legs.

## 6. Questions for Édouard

1. **Margin calls on short options.** Enforce the requirement daily (cut the short options
   pro rata, like the futures book), or keep it at the orders only (proposed for 0.0.4)?
2. **Spread offsets.** Margin verticals, straddles and iron condors at their maximum loss
   (the exchanges' rule) instead of their short legs alone? It needs the legs grouped, as
   the calendar spreads of spec/09 § 11.
3. **Margin of options on futures.** Keep the conservative bound, or approximate the
   exchange's scan (futures margin × |delta|) until a table exists?
4. **Default.** Should the realistic profile install `OptionMargin` on every option feed?
