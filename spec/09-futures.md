# 09. Futures: contracts, margin, daily settlement, expiry, explicit rolls, continuous series

Proposal and first implementation, 2026-11-27; several contracts of one root at once
(§ 11), 2026-11-29 (`src/tradewind/futures.py`,
`tests/test_futures.py`). Concepts read from QuantConnect Lean's public documentation
(Future securities, their margin model, continuous contracts and their adjustment modes);
the code is Tradewind's own. No real chain is published yet: every test runs on synthetic
contracts. Édouard's answers of 2026-11-27 to the questions of § 10 are applied (§ 10 now
records them as decisions).

## 1. What this adds

A futures position is not a stock position with a multiplier. No notional changes hands;
the account posts a margin to open and to hold, and the exchange settles the position every
day. A contract expires, and a strategy that wants to stay exposed must **roll** into the
next one, paying for it. Signals are computed on a continuous series that a backtest must
never trade. Everything below fires only for a `FutureData` feed or a `ContinuousData`
feed: `tools/nav_parity.py` (82 runs, 12 008 marks, 40 173 orders) is identical bit for bit
to `main`, and the similarity gate passes unchanged (19 allowed, 0 new).

## 2. The contract and its feed

`FutureContract(root, symbol, last_trade_date, multiplier, tick_size, initial_margin,
maintenance_margin=None, currency, first_trade_date=None)`. Margins are money per contract
(exchanges publish them that way); maintenance defaults to the initial margin and may not
exceed it. `FutureData` is a `PandasData` of the contract's daily bars in points, carrying
the contract and its `SymbolProperties` (multiplier, tick). Its **close is the settlement
price**: `future_table` puts the table's `settlement` column there when it has one (the
traded close is kept as `last`). A contract lists when it first trades and does not hold a
strategy in `prenext` (`_tw_gate = False`). Daily bars only: a `FutureData` whose bars
carry a time of day, or whose `timeframe` is under a day, is refused (`ValueError`, § 10.3). `FuturesCommission(commission=c)` charges `c`
per contract and side. Fill prices are rounded to the tick (after slippage).

## 3. Fills and margin (`FuturesMargin`, the contract's buying-power model)

* **Cash flows.** A fill moves no notional. Each position carries a *settlement
  reference*: its entry price until its first settlement, then the last settlement price
  (averaged in when contracts are added). Closing `k` contracts moves their unsettled P&L,
  `k × (fill − reference) × multiplier`; opening moves only the fee. A reversal is its
  closing part then its opening part, each with its own fee. The realised P&L on the trade
  and on `portfolio.realized_pnl` is the full `(exit − average entry) × q × multiplier`;
  `executed.value` is the notional in money.
* **Initial margin.** Opening contracts requires `initial_margin` per contract on top of
  the initial margin of the open futures book, posted from the cash. At the batch check
  (phase 5) the order is priced at its submission bar's close and the running cash carries
  the margin it blocks (or frees) plus its fee; at the fill (phase 6) the opening part is
  checked again; a reversal that does not fit fills its closing part only (Partial, then
  Margin). Reducing or closing always passes.
* **Sizing.** `order_target_value` / `order_target_percent` size on the notional,
  `price × multiplier` per contract, truncated toward zero; `get_value(datas=[f])` is the
  notional too.

## 4. Daily settlement and margin calls (`FuturesBook`, `broker.futures`)

* **Settlement, phase 8.** At every bar of a contract's feed (daily bars: every day), the
  unsettled P&L `q × (settlement − reference) × multiplier` moves to the cash before the
  mark, and the reference becomes the settlement. The mark of a position is its unsettled
  P&L, so the portfolio value is unchanged by the settlement and equals the cash right after
  it in a futures-only account. Each settlement is logged as a `VariationMargin`.
  Over a position's life the flows add up to its realised P&L (tested).
* **Margin call, phase 9.** When the portfolio value falls below the maintenance margin of
  the futures book, a `MarginCall(equity, maintenance, initial, deficit)` is recorded,
  `deficit` being what brings the equity back to the *initial* margin.
  `on_margin_call="liquidate"` (default): every futures position is cut pro rata by market
  orders flagged `margin_call`, filled at the next open, so that the initial margin of what
  remains fits in the equity; no new call while they are open. `"record"`: the call is
  recorded at every settlement under the maintenance margin and nothing is traded. When a
  profile's own margin-call model is set (`set_profile(..., margin_call=True)`), it already
  cuts the book, futures included: the futures call is recorded only.

## 5. Expiry: no delivery; a position held to it stops the run (`FutureExpiry`)

At phase 3 of the first slice after the last trading date, like an option's expiry
(spec/06 § 5.4): open orders on the contract end (accepted: cancelled; waiting for
acceptance: expired) and the security is delisted. What happens to a position still open
is `add_futures(..., at_expiry=...)`:

* `"raise"` (**default**): the run stops with `FutureExpiryError`, naming the contract, the
  contracts held, the last trading date and the three ways out (roll with a `Roller`,
  close before, or `at_expiry="close"`). Whether a strategy will hold a contract to its
  end is only known when it does, so the error comes at the expiry, not at construction;
  it comes whether or not a `Roller` placed the position: a `Roller` whose rule decides
  on the last trading day itself fills after it (§ 6).
* `"close"`, an explicit choice: the position is **closed by force** at the last
  settlement on or before the last trading date: its unsettled P&L is paid, the scheme's
  fee charged, its trade closed (trade list, `notify_trade`). The strategy hears of it
  through the opt-in `notify_corporate_action` (`forced`, `quantity`, `settle_price`,
  `cash`, `fee`).

A position closed before its last trading date, or rolled, meets no expiry.

## 6. Explicit rolls (`FutureChain`, `RollOnDate`, `RollOnVolume`, `Roller`)

* `RollOnDate(days_before=7, cycle=None)`: hold the nearest contract **of the root's liquid
  cycle** (§ 6.1) whose last trading date is more than `days_before` calendar days away (the
  rule of the catalogue's rolled series, data-api #81).
* `RollOnVolume(days_before=5, cycle=None)`: move to the next contract **of the liquid
  cycle** on the first bar its volume exceeds the held one's, never back, and only from the
  nearest live contract (§ 6.3); in any case once
  the held contract is within `days_before` days of its last trading date. A contract with
  no bar on the day has no volume to compare (NaN): it neither triggers nor blocks a roll. The days are calendar days and the roll
  fills at the next open: the default leaves a session before a Monday last trading date
  across a weekend and a holiday (2 days would decide on the Monday itself and fill after
  it, which § 5 refuses).
* `Roller(strategy, chain, rule).target(n)` in `next()`: hold `n` contracts (signed) in the
  contract the rule picks on this bar. When the pick changes, **two market orders** are
  placed on this bar and filled at the next open: close the old contract, open the new.
  Each pays its fee and its slippage; the cost of the roll is what those fills cost, never
  an adjustment of a price series. `Roller.rolls` (and `broker.futures.rolls`) list them.
  No new order while earlier ones are open. A `Roller` can also hold several contracts of
  its root at once, by leg (§ 11).

### 6.1 Liquid cycles (2026-11-28)

A root lists contracts in more months than it trades. Gold lists every month near the
front, but its volume sits in February, April, June, August, October and December; a rule
that compares the held contract only with the next listed one walks through the serial
months, each thinly traded, and pays a roll for each. Measured on the catalogue's gold
(2017-04 to 2026-11, one contract held on `RollOnVolume`): 106 rolls, every month of the
year, against 57 (5.9 a year, the six months of the cycle) once restricted.

Both rules therefore hold only contracts whose delivery month is in the root's **liquid
cycle**. The month of a contract is `FutureContract.delivery_month` (the table's
`delivery_month` column when it has one) or, failing that, the letter after the root in the
symbol (`GCM23` -> `M`); a contract whose month is unknown is kept. `cycle=None` reads
`tradewind.futures.LIQUID_CYCLES[root]`, a root absent from it rolls through every month;
`cycle` may also be month letters (`"GJMQVZ"`), `"all"`, or a mapping by root (falling back
to the table). `LIQUID_CYCLES` itself can be edited. `FutureChain.front` is the nearest
listed contract in any month.

The table, from the contract specifications the exchanges publish (CME Group: COMEX,
NYMEX, CBOT, CME listing schedules and their active months):

| roots | cycle | months |
|---|---|---|
| GC, MGC (gold), LE (live cattle) | G J M Q V Z | Feb Apr Jun Aug Oct Dec |
| SI, SIL (silver), HG, MHG (copper) | H K N U Z | Mar May Jul Sep Dec |
| PL (platinum) | F J N V | Jan Apr Jul Oct |
| PA (palladium) | H M U Z | Mar Jun Sep Dec |
| CL, MCL, QM, BZ, HO, RB, NG, QG (energy), DC (Class III milk), ZQ (30-day fed funds), BTC, MBT, ETH, MET | every month | |
| ZC (corn), ZW (wheat), KE (KC wheat), ZO (oats) | H K N U Z | Mar May Jul Sep Dec |
| ZS (soybeans) | F H K N Q U X | Jan Mar May Jul Aug Sep Nov |
| ZR (rough rice) | F H K N U X | Jan Mar May Jul Sep Nov |
| ZM (soybean meal), ZL (soybean oil) | F H K N Q U V Z | Jan Mar May Jul Aug Sep Oct Dec |
| HE (lean hogs) | G J K M N Q V Z | Feb Apr May Jun Jul Aug Oct Dec |
| GF (feeder cattle) | F H J K Q U V X | Jan Mar Apr May Aug Sep Oct Nov |
| ES, MES, NQ, MNQ, YM, MYM, RTY, M2K, EMD, NKD, NIY (equity indices); ZT, ZF, ZN, TN, ZB, UB (Treasuries); 6A, 6B, 6C, 6E, 6J, 6S, 6N, 6M (currencies); SR3 | H M U Z | quarterly |

### 6.2 A contract that stops printing before its last trading date (PLJ23)

The catalogue's daily table has a row only for a session with a trade. NYMEX platinum
April 2023 (`PLJ23`, last trading date 2023-04-26, the third last business day of the
month, as the exchange's rule gives it; no holiday in the week) traded one lot a day into
April and nothing on its last four sessions (21, 24, 25 and 26 April): no row, in the
source as in the table. The date and the rows are right; the rule was not. Comparing the
held contract only with the next listed one, the serial May (`PLK23`, a lot on a few
days, no bar on most), it never rolled on volume (a missing bar compares as NaN), held
April into its delivery month, and the forced roll five days before the end was placed on
a contract that printed no more bar: its closing order never filled, and the run stopped
at the expiry (`FutureExpiryError`). On platinum's cycle (F J N V) the next contract is
July, which out-trades April from mid-March: rolled weeks before (test
`test_contract_that_stops_printing_is_rolled_in_time_on_the_cycle`, and the catalogue's
platinum 2017-2026 runs through with 38 rolls and no forced close). A roll is never filled
on a bar a contract does not have: a position in a contract that stops trading before a
rule leaves it still meets its expiry, by design (§ 5).


### 6.3 The front stays near (2026-11-30)

`RollOnVolume` compared the held contract with the next one of the cycle wherever the held
one sat. On a strip whose volume grows with the maturity -- SOFR (`SR3`), fed funds (`ZQ`),
both busiest one to five years out -- each crossover moved the front one contract further
and the rule never comes back: on the catalogue, `ZQ` held a contract 22 months out and
`SR3` one of 2031. The rule now steps on volume **only from the nearest live contract**:
the front is the nearest or the next contract of the cycle, whichever the volume says, and
the held contract moves on only when it leaves the live set (`days_before`). On roots whose
volume sits in the nearest contract (`ES`, `CL`, `GC`, `ZN`) nothing changes: the held
contract is always the nearest one when the next out-trades it. Found by the parity test of
data-api #193 (the catalogue's rolled series), which rolls the same way.
## 7. Continuous series for the signals (`continuous`, `ContinuousData`)

`continuous(table, rule, adjust)` gives, per date, the bars of the contract held, its
`symbol`, `rolled` and the cumulative `adjustment`. The contract of day *d* is the one the
rule picks on day *d − 1* -- the roll is decided at the previous close, as the `Roller`
trades it, and no level borrows a price from a later choice. The gap of a roll is measured
on the decision day, on both contracts' closes. `adjust`:

* `"difference"`: earlier levels move by `new − old`; point changes are the traded ones;
  works through zero and negative prices;
* `"ratio"`: earlier levels are multiplied by `new / old`; percentage changes are kept;
  a roll at a non-positive close raises `ValueError` (WTI, 20 April 2020: -37.63) naming
  `"difference"`;
* `"none"`: the closes spliced, gaps kept.

The last segment is never adjusted. `add_futures(..., continuous_adjust=...)` adds it as a
`ContinuousData` feed `"<root>_cont"`, whose security refuses every order (`NotTradable`:
status Margin): a back-adjusted level is not a price anyone trades at.

## 8. Loading (`future_table`, `add_futures`)

`future_table` reads one row per contract and session -- `date`, `symbol`, `root`, OHLC,
`settlement` (optional), `volume`, `last_trade_date`, `first_trade_date` (optional), the
layout of data-api #81's daily table -- and drops rows after the last trading date. A date
with a time of day, or a second row for the same contract and session, is refused
(intraday, § 10.3). `add_futures(engine, table, {root: FutureSpec(multiplier, tick_size,
initial_margin, maintenance_margin, commission, currency)}, at_expiry="raise")` adds one
`FutureData` per contract, its commission scheme, the expiries under the `at_expiry`
policy (§ 5), and returns the `FutureChain` of each root.

## 9. Tests (synthetic, `tests/test_futures.py`, 16; `tests/test_futures_cycle.py`, 4; `tests/test_futures_multi.py`, 13, § 11)

P&L with a multiplier of 1 000 and the daily variation adding up to the realised P&L;
the settlement column as the mark; the initial margin refusing a third contract; the margin
call after a settlement under both policies; notional sizing; tick rounding of a slipped
fill; a position held to its last trading date stopping the run by default
(`FutureExpiryError`, its message), one closed before running through, an unknown
`at_expiry` refused; the forced close under `at_expiry="close"` (fee, realised P&L, closed
trade, the late order expired); a date roll paid as two orders with fees and slippage, reconciled to
the cent; a volume roll decided on the right bar; ratio and difference series against the
contracts' own returns and point changes; the continuous feed refusing orders; WTI April
2020 -- a position held through -37.63 marked and closed by force without a NaN, the
difference series finite, the ratio series refused; intraday tables and feeds refused; the
`margin` reader. The cycles (§ 6.1): the month of a contract and the lookup; serial months
skipped by both rules and held again with `cycle="all"`; the platinum shape of § 6.2.

## 10. Decisions (Édouard, 2026-11-27)

The four questions of the first draft, answered "recommendations 1 to 4: ok".

1. **No silent forced close.** A backtest whose strategy holds a contract to its last
   trading date is refused: `FutureExpiryError` at the expiry (§ 5), the earliest point at
   which it is known. The forced close stays, as the explicit option
   `add_futures(..., at_expiry="close")`. `RollOnVolume`'s default moved from 2 to 5
   calendar days so that its rolls fill before a Monday expiry (§ 6).
2. **Margins fixed per root, for now.** `FutureSpec` gives one initial and one maintenance
   margin per root, for the life of every contract. Extension point: every margin read
   (the batch check, the fill check, the book's requirement, the margin call, the
   profile's `maintenance_margin`) goes through `FutureContract.margin(kind, day)`; a dated
   schedule per root -- exchanges move margins: crude's initial margin roughly doubled in
   March 2020 -- replaces its body with a lookup at `day` once the reference tables carry
   one, and the callers pass the slice's day. Not built until such a table exists.
3. **Intraday: settlement at the session close; refused for now.** The rule, when intraday
   futures arrive: a contract settles once a day, at the close of its session on the
   exchange's calendar (`tradewind.calendars`, CME), not at every bar; margin calls follow
   that settlement. Implementing it needs the session close of each futures exchange and a
   settlement price distinct from the last minute bar, which no table carries yet. Until
   then intraday futures are refused: `future_table` rejects a date with a time of day or
   two rows for one contract and session, and `FutureData` rejects intraday bars or a
   timeframe under a day (`ValueError`).
4. **Margin from cash only.** The initial and maintenance margins are posted from cash;
   stock or option positions in the same account are not collateral (no cross-margining,
   no haircut table). Enough for the catalogue's futures strategies, which hold futures
   alone; documented on `FuturesMargin` and `add_futures`.

## 11. Several contracts of one root at once (2026-11-29)

Édouard's go-ahead of 2026-11-28: a strategy may hold several delivery months of one root
together -- the index roll spread over several days (the S&P GSCI rolls a fifth of each
position a day, from the fifth to the ninth business day of the month, as the index
methodology publishes it), calendar spreads (long one month, short another: the exchanges
quote and margin them as one instrument), curve trades on ranks 1 and 2. What § 6 gave was
one contract per root through the `Roller`: `target(n)` closes every other contract of the
chain. The ledger never had that limit.

### 11.1 Positions, margin, settlement and expiry are per contract

Every contract is its own `FutureData` feed and its own security: one position, one
settlement reference, one variation margin a day, one expiry. Nothing in § 3 to § 5 is
keyed by root. So, with two contracts of a root held:

* each fill moves only its contract's unsettled P&L (§ 3); the initial and maintenance
  margins of the book are the sum over contracts of `|q| x margin` -- a calendar spread is
  margined as its two outright legs (§ 11.4);
* each contract settles at its own bar (§ 4), and the margin call cuts every contract of
  the book pro rata, legs included;
* each contract meets its own expiry (§ 5): the near leg of a spread held to its last
  trading date stops the run under `at_expiry="raise"`, or is closed by force under
  `"close"`; the far leg is not touched.

Tested: `test_two_contracts_of_a_root_are_two_positions`,
`test_expiry_of_one_leg_still_stops_the_run_by_default`, `test_margin_requirement_sums_the_legs`.

### 11.2 Ranks: `RollOnDate(rank=k)`, `RollOnVolume(rank=k)`

Both rules take `rank` (default 1, the rule of § 6). `RollOnDate(days_before, cycle,
rank=k)` holds the k-th contract of the cycle whose last trading date is more than
`days_before` days away. `RollOnVolume(..., rank=k)` holds the contract `k - 1` places after
the one the rank-1 rule holds, in the same cycle; the front is read back from the contract
the rank held on the previous bar (`k - 1` places before it), so the rule stays stateless
and every rank rolls on the bar the front rolls. A rank beyond the listed contracts is
`None` (nothing held for it). A rank-1 rule compares and prints as before
(`RollOnDate(days_before=7, cycle=None)`); `continuous(table, RollOnDate(rank=2))` is the
second-month series.

### 11.3 The `Roller` with legs; all-or-none groups

`Roller(strategy, chain, legs={"near": RollOnDate(rank=1), "far": RollOnDate(rank=2)})`.
A leg is a rule (anything with `choose`) or a fixed contract (`FutureContract` or symbol).

* `target({"near": -1, "far": 1})` holds those quantities in the contracts the legs pick on
  this bar; `target({"CLM0": 8, "CLN0": 2})` holds named contracts (with or without legs).
  A mapping target holds exactly what it names in the chain: every other contract of the
  root is closed. `target(n)` with a number is § 6 unchanged; on a `Roller` with legs it
  raises `ValueError` (which leg?).
* Orders are **netted per contract**: two legs landing on one contract make one order
  (near rolling into the month the far leg leaves: one order of the difference). The
  orders that reduce a position are placed first, so the batch check of phase 5 sees the
  margin they free before the margin the others block.
* A leg whose contract changes with a position before and after is a `Roll` of that leg
  (`Roll.leg`), whose `orders` are the orders on its two contracts.
* `active_legs()` gives the contract of each leg on this bar (a strategy pins them at the
  start of a gradual roll; the Goldman test does).
* No new order while earlier ones are open, as in § 6.

`target(..., link=True)` and `calendar_spread(strategy, near, far, quantity, chain=None)`
place their orders as one **all-or-none group** (`CalendarSpread`). `calendar_spread` buys
`quantity` of the near contract and sells as many of the far one (a negative quantity sells
the spread), the exchanges' convention for buying and selling a calendar spread. The group:

* phase 5: the first leg checked asks the initial margin and the fees of every leg
  together, against the running cash and the initial margin of the open book; refused,
  every leg is refused (Margin) and the group consumes no running cash; accepted, each leg
  consumes its own margin and fee as an outright order;
* phase 6: the first leg to fill checks the legs still to fill, at this bar's open, against
  the cash and the book's initial margin; refused, no leg fills (Margin);
* a leg whose contract has no bar at the open waits, as any market order (§ 6.2): the group
  is then `legged` (one leg filled, not the other) until it prints. Not cancelled: the
  table has no row for a session without a trade, and a legged spread is what a market
  order in a contract that does not trade gives.

### 11.4 What is not modelled

* **Spread margin credits.** Exchanges margin a calendar spread below its two outright
  legs. Margins stay fixed per root and per contract (§ 10.2); a credit would go through
  `FutureContract.margin` and the book's `requirement` once a reference table gives one.
* **Exchange-listed spread instruments.** A spread here is two orders on two contracts,
  each filled at its own open with its own fee and slippage, never one order at a quoted
  spread price.

### 11.5 Compatibility

A strategy that holds one contract per root does exactly what it did: the rank-1 rules,
`Roller(strategy, chain, rule).target(n)` and every ledger path are unchanged, and the
order attribute the groups use (`_tw_spread`) is `None` on every other order.
`tools/nav_parity.py` (83 runs, 12 129 marks, 40 175 orders) is identical bit for bit to
`main` (`24e4642`); the similarity gate passes unchanged (19 allowed, 0 new).

Tests (`tests/test_futures_multi.py`): the rank-1 repr and the rank check; the k-th
contract by date; rank 2 on volume rolling on the bar the front does, with the netted
order; two contracts as two positions (settlement, forced close of one, margin);
the expiry of one leg stopping the run; the margin adding the legs; the **Goldman-style
roll** -- ten contracts moved from rank 1 to rank 2 a fifth a day over five days, two
orders a day, the margin constant and the account reconciled to the cent; a calendar
spread margined as outrights and its P&L; the group refused at acceptance, and at the fill
(an earlier order filling first in the same pass); a linked `Roller` target; argument
checks.
