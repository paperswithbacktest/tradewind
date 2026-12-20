# Options

Listed options run on the engine as securities of their own: one feed per contract, a
contract multiplier of 100 on its security, and the engine handling what happens at expiry.
`tradewind.options` also prices them (Black-Scholes-Merton, Greeks, implied volatility) and
filters chains. The design is in [`spec/06`](https://github.com/paperswithbacktest/tradewind/blob/main/spec/06-intraday-and-options.md).

## Early exercise and assignment

`self.exercise(data)` (all contracts, or `size=`) exercises a long American option at the
current bar's close; at the next bar, before any fill, the strike is paid and the underlying
or the cash received. The writer's side is a rule you choose:

```python
tw.options.add_options(engine, spy, table, assignment=tw.options.EarlyAssignment(
    time_value=0.01, dividends={dt.date(2024, 3, 15): 1.75}))
```

A short position is assigned at the close when its contract is in the money and has at most
`time_value` per share left over the intrinsic value, or, for a call, less than a dividend
going ex the next day. Real assignment is random among writers: this rule assigns the whole
position. Without `assignment=`, nothing is assigned before expiry. `broker.exercises` lists
what happened.

`tw.options.american_price(spot, strike, t, rate, div, vol, right)` prices an American
option on a binomial tree (`steps=500`). The greeks, the implied volatility and
`fill="model"` stay European Black-Scholes-Merton.

## The data: a daily option table

One row per contract and day it traded:

| column | example |
|---|---|
| `symbol` | `SPY190215P00250000` (OCC) |
| `date` | 2019-01-02 |
| `underlying` | `SPY` |
| `expiration` | 2019-02-15 |
| `strike` | 250.0 |
| `option_type` | `put` / `call` |
| `open`, `high`, `low`, `close`, `volume` | prices per share |
| optional: `exercise_style`, `shares_per_contract`, `implied_volatility`, `delta`, ... | |

PWB's daily option table has these columns. `tw.options.synthetic_option_table(bars,
"XYZ")` builds one from a price series (BSM prices, monthly expiries) for tests and examples.

## Adding contracts to a run

```python
import tradewind as tw
from tradewind.options import add_options

engine = tw.Engine()
spy = engine.adddata(tw.feeds.PandasData(dataname=spy_daily), name="SPY")   # unadjusted prices
chain = add_options(engine, spy, table,
                    select=lambda c: c.puts_only().expiration(0, 62).moneyness(0.85, 1.02))
engine.addstrategy(MyStrategy, chain=chain)
```

`add_options` adds a feed for every contract that `select` keeps on at least one date (the
engine cannot add feeds during a run, so the selection is made over the whole table first).
Keep it narrow: SPY puts over a year, 0 to 62 days and 85 % to 102 % of the spot, is about
12 000 contracts and runs in a few seconds. Option feeds do not hold back `next()` until
they list.

The underlying must be quoted **as traded** (not adjusted for dividends or splits), since
strikes are: an adjusted series moves the moneyness of every contract.

## Choosing contracts in the strategy

```python
def next(self):
    stock = self.datas[0]
    puts = (self.p.chain.chain()                 # today's contracts, against today's close
            .puts_only()
            .expiration(20, 45)                  # 20 to 45 calendar days
            .nearest(strike=stock.close[0] * 0.95))
    if len(puts):
        feed = puts.feeds()[0]                   # the contract's feed: trade it like any other
        self.sell(feed, size=1)                  # one contract = 100 shares
```

The filters, each returning a new chain: `calls_only()`, `puts_only()`,
`expiration(min_days, max_days)`, `front_month()`, `standards_only()` (third-Friday
expiries), `strikes(-n, +n)` (the n strikes below and above the one nearest the spot),
`moneyness(lo, hi)` (strike / spot), `delta(lo, hi)`, `liquid(min_volume)`,
`nearest(strike=..., days=...)`. `chain.frame` is the underlying DataFrame;
`chain.contracts()` gives `OptionContract` objects (`underlying`, `expiry`, `strike`,
`right`, `style`, `multiplier`, `settlement`, `symbol`).

## Money: the multiplier

Prices are per share and the security of an option carries `contract_multiplier = 100`.
Selling one put at 2.50 credits 250; the position is marked at `close × 100` per contract;
`order_target_value(feed, target=1_000)` at 2.00 buys 5 contracts. Commissions come from the
commission scheme: set them per contract (`commtype=COMM_FIXED`), since a percentage scheme
reads the per-share premium.

## Expiry

On the first bar after a contract's expiry date, before that bar's fills, the engine
settles every position in it against the underlying's close on the expiry date:

* in the money by at least $0.01: a long position is exercised, a short one assigned in full;
  otherwise the contract expires worthless;
* `settlement="physical"` (equity and ETF options, the default): 100 shares per contract
  change hands at the strike (a short put assigned on 3 contracts buys 300 shares);
  `settlement="cash"` (index options): the intrinsic value × 100 is paid in cash;
* open orders on the contract are cancelled; the contract's security is marked delisted.

A strategy that defines `notify_corporate_action(action)` receives each expiry with
`action.settle_price`, `action.exercised`, `action.quantity` (contracts held, signed),
`action.delivered` (shares received or delivered) and `action.cash`. Exercises are not
reported to `notify_order` or `notify_trade`. Early exercise and early assignment are not
modelled.

AM-settled index options (monthly SPX) settle on the next morning's opening print: give
them `settle_at="open"` (on `OptionContract` or `add_options`) and they settle at the open
of the underlying's first bar after the expiry date, a daily feed's stand-in for that print.
The default, `"close"`, settles on the expiry day's close.

## Options on futures

The underlying of `add_options` may be a futures contract's feed (`tradewind.futures.add_futures`):
set `shares_per_contract` in the table to the option's
multiplier (50 for an option on an E-mini future) and `symbol` to the futures contract. An
exercised call (or an assigned put) becomes a long futures position at the strike, a put
(or an assigned call) a short one; no notional changes hands, and the first daily settlement
of the new position pays the option's intrinsic value. With `settlement="cash"` the
intrinsic value is paid directly.

## Margin of short options

By default selling an option only credits its premium. `add_options(..., margin=OptionMargin())`
asks the margin of the US options exchanges' strategy-based rules for every uncovered short
option: its value plus 20 % of the underlying less the amount it is out of the money, at
least its value plus 10 % of the underlying (of the strike for a put); `OptionMargin(rates=BROAD_INDEX)`
uses 15 % and 10 % for broad-based index options. Long shares cover short calls. A sale that
would leave the cash below the requirement of the account's short options is refused
(`Margin`); buying and closing never are.

Spreads are margined at their maximum loss: a short option paired with a long one of the
same underlying and type expiring no earlier asks the strike difference when it runs
against you, nothing otherwise (a debit spread or a same-strike calendar asks nothing).
`option_spread(self, [(long_feed, 2), (short_feed, -2)])` places the legs as one
all-or-none group: both fill or neither. After every bar the requirement is checked again;
when the cash falls under it, the naked short options are bought back pro rata at the next
open (`OptionMargin(on_margin_call="record")` only records the call, in
`broker.option_margin.margin_calls`).

```python
from tradewind.option_margin import OptionMargin, option_spread

universe = add_options(engine, spy, table, margin=OptionMargin())
```

## Pricing and Greeks

```python
from tradewind.options import bsm_price, bsm_greeks, implied_volatility

bsm_price(spot=100, strike=95, t=30 / 365, rate=0.04, div=0.01, vol=0.2, right="put")
iv = implied_volatility(price, spot, strike, t, rate, div, right)        # arrays welcome
g = bsm_greeks(spot, strike, t, rate, div, iv, right)                     # delta, gamma, vega, theta, rho
chain.with_greeks(rate=0.04, div=0.01)          # adds implied_volatility and the Greeks to a chain
```

European Black-Scholes-Merton with a continuous dividend yield. Units: `t` in years, rates
continuous and annual, `vega` per 1.00 of volatility (divide by 100 for a volatility point),
`theta` per year (divide by 365 for a day). American options get a European implied
volatility, a little high on deep in-the-money puts.

## Example

[`examples/06_cash_secured_put.py`](examples/06_cash_secured_put.py): sell a put about 5 %
out of the money every month, take the shares if assigned and sell them the next day. It
runs on a synthetic table; `python 06_cash_secured_put.py table.parquet underlying.parquet`
runs it on a real one.
