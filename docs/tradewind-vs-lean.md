# Tradewind vs Lean

**As of 20 December 2026**: Tradewind 0.2.2 (`main` at `945971a`, the release plus the
read-only MCP server), against QuantConnect Lean (`QuantConnect/Lean` `master` at
`aac96bde54`, 18 December 2026, and its public documentation). Lean is Tradewind's design
reference for what a backtester must model; both are Apache 2.0. This page is kept by hand and
dated.

It compares **capabilities, not results**: no strategy has been run on both engines side by
side, and no speed comparison with Lean has been measured.

How to read the tables:

- **have**: Tradewind does it, though Lean may offer more variants (said in the row);
- **partial**: a usable part is there, a part Lean has is not;
- **missing**: not in Tradewind;
- **real account**: "no" means the code is tested only on fixtures, fakes or simulated
  servers. `n/a` is backtest-only code, where no account is involved.

Tradewind paths are under `src/tradewind/`, Lean paths are in the Lean repository.

## Summary

| standing | areas |
|---|---|
| have | event loop, reality-model interfaces, margin account, corporate actions, multi-currency cash, futures, future options, equity and ETF trading, crypto spot, minute bars, custom data lines, timers, typed strategies, licence |
| partial | price normalisation, consolidators, order types, fee / fill / slippage presets, options, index options, forex, cash interest, universe selection, calendars, indicators, statistics, charts and reports, data, warm-up and history, live data, live brokers, alerts, maturity |
| missing | tick / second / quote data, CFD model, crypto derivatives, parameter optimisation, algorithm framework, research environment, cloud and deployment, object store and signal export |

## Backtest engine

| area | standing | Tradewind (evidence) | Lean | real account |
|---|---|---|---|---|
| Event loop | have | one synchronous loop, sixteen phases per slice, same path for backtest and live (`engine.py`, `clock.py`) | ordered time loop, same engine for backtest and live (`Engine/AlgorithmManager.cs`) | n/a |
| Reality models | have | fee, fill, slippage, buying power, settlement, shortable, margin interest, set per security (`models.py`, `realistic.py`) | the same families (`Common/Orders/`, `Common/Securities/`) | n/a |
| Model presets | partial | backtrader defaults; opt-in spreads by symbol and year, volume-capped fills, borrow fees, T+1/T+2 (`realistic.py`); no per-broker fee presets, no quote-driven fills | about thirty broker fee models, quote-bar fills (`Common/Orders/Fees/`, `Common/Orders/Fills/`) | n/a |
| Margin account | have | opt-in Reg T with rate-series debit interest, cash account, margin calls (`margin.py`, `realistic.py`); no pattern-day-trader rule | security margin models, margin calls, `PatternDayTradingMarginModel` | n/a |
| Interest on cash | partial | `FlatMarginInterest(credit_rate=)` pays a constant rate on positive cash (`realistic.py`); `set_margin` accounts take a rate series for debits only (`margin.py`) | margin interest rate models per security (`Common/Securities/IMarginInterestRateModel.cs`) | n/a |
| Order types | partial | market, close, limit, stop, stop-limit, bracket, OCO, cheat-on-close and cheat-on-open (`broker.py`, `models.py`); all-or-none option spreads and calendar spreads (`option_margin.py`, `futures.py`). `StopTrail` and `StopTrailLimit` are declared in `order.py` but `models.fill_price` raises on them; no limit-if-touched; no general combo order | adds trailing stop, limit-if-touched, market-on-open, market-on-close, combo orders (`Common/Orders/`) | n/a |
| Corporate actions | have | splits, dividends, delistings, ticker changes from tables you supply, or PWB's (`corporate.py`) | the same events from map and factor files (`Common/Data/Auxiliary/`) | n/a |
| Price normalisation | partial | `raw`, `split_adjusted`, `adjusted` per feed (`engine.py`); futures series by ratio or difference (`futures.py`) | adds total return, forward and backward Panama, scaled raw (`Common/Global.cs`) | n/a |
| Several currencies | have | cash book per currency, conversion from a feed you add (`cashbook.py`, `broker.set_conversion`) | `CashBook` with conversion feeds added automatically | n/a |
| Equities, ETFs, crypto spot, index data | have | any daily or minute table is a feed (`feeds.py`); fractional sizes; a `CRYPTO` calendar (`calendars.py`) | `Equity`, `Crypto`, `Index` security types | n/a |
| Futures | have | contracts, margin, daily variation, expiry, explicit rolls, continuous series, calendar spreads (`futures.py`) | futures with chains and automatic mapping | n/a |
| Options | partial | daily chains, filters, BSM price / Greeks / implied volatility, exercise and assignment at expiry, short-option margin, spreads (`options.py`, `option_margin.py`). European pricing only, no early assignment, one feed per contract added before the run | American models through QuantLib, assignment model, minute data, chains subscribed during the run (`Common/Securities/Option/`) | n/a |
| Index and future options | have (index: partial) | cash settlement, AM settlement, options on a `FutureData` (`options.py`, `option_margin.py`); index options use the same European model and daily bars | `IndexOption`, `FutureOption` security types | n/a |
| Forex | partial | a pair is priced like any security and currencies convert through the cash book (`cashbook.py`, `broker.py`); no pip or lot conventions, no FX margin schedule, no overnight financing on a position | `Forex` type with lot sizes, leverage and brokerage models (`Common/Securities/Forex/`) | n/a |
| CFD | missing | only the OANDA live adapter knows CFDs (`live/oanda.py`) | `Cfd` security type | n/a |
| Crypto derivatives | missing | no perpetual, funding payment or inverse contract in the backtest (`models.py`, `futures.py`); dYdX exists only as a live adapter (`live/dydx.py`) | `CryptoFuture` with margin and funding models (`Common/Securities/CryptoFuture/`) | n/a |
| Resolutions | partial (minute, hour, daily); missing (tick, second, quote) | OHLCV bars only; bounded loader for monthly Parquet minute files (`intraday.py`) | tick, second, minute, hour, daily, trade and quote bars (`Common/Data/Market/`) | n/a |
| Consolidators | partial | by period, count and session (`consolidators.py`) | adds tick, quote, Renko, range, volume and open-interest consolidators (`Common/Data/Consolidators/`) | n/a |
| Universe selection | partial | point-in-time membership and listing intervals, change notification, optional liquidation (`universe.py`). Every symbol the universe ever holds must be a feed before `run()` | selection during the run on fundamentals, ETF constituents, custom data, option and future chains; subscriptions follow (`Algorithm.Framework/Selection/`) | n/a |
| Exchange calendars | partial | NYSE, Nasdaq, CME, crypto; opt-in exchange clock (`calendars.py`, `clock.py`). Default clock is the union of the feeds' dates | market-hours database, several hundred entries over US, European and Asian venues (`Data/market-hours/`) | n/a |
| Timers and scheduling | have | weekly, monthly, session and time-of-day timers (`timer.py`) | `Schedule.On` with date and time rules (`Common/Scheduling/`) | n/a |
| Indicators | partial | 17 classes (SMA, EMA, RSI, MACD, ATR, ROC, highest / lowest, standard deviation, crosses...), custom indicators, line arithmetic (`indicators/__init__.py`, `indicator.py`) | more than a hundred, plus about 60 candlestick patterns (`Indicators/`) | n/a |
| Warm-up and history | partial | warm-up is the indicators' minimum period; past bars are read from the feed (`lines.py`, `typed.py`); no history request for a symbol that is not a feed | `SetWarmUp`, `History` on any symbol | n/a |
| Data | partial | bring a DataFrame; extra feed lines (`feeds.py`); PWB tables for actions and universes (`corporate.py`) | integrated data library, downloaders, alternative data, `PythonData` | n/a |
| Parameter optimisation | missing | `optstrategy` raises (`engine.py`) | grid and Euler search, local or cloud (`Optimizer/Strategies/`) | n/a |
| Algorithm framework | missing (not planned) | the strategy does universe, signal, sizing, execution and risk | Alpha, portfolio construction (mean-variance, Black-Litterman, risk parity...), execution and risk modules (`Algorithm.Framework/`) | n/a |
| Run statistics | partial | Sharpe, Sortino, PSR, alpha, beta, drawdown, exposure, turnover, capacity (`performance.py`, `metrics.py`); trade statistics through `TradeAnalyzer` (`analyzers.py`). No information ratio, Treynor or tracking error | the same and more | n/a |
| Charts and reports | partial | equity, drawdown, monthly returns, exposure plots; pyfolio and alphalens tear sheets (`plots.py`, `tearsheets.py`); no HTML report of its own, no custom charting from the strategy | runtime charts and an HTML report (`Report/`) | n/a |
| Research environment | missing | any notebook, with no engine API for history | `QuantBook` (`Research/`) | n/a |
| Typed strategies | have | `TypedStrategy`, typed events, `py.typed`, mypy in CI (`typed.py`) | typed C#, Python stubs | n/a |
| Object store and signal export | missing | files are the user's business | `ObjectStore`, signal exports (`Common/Storage/`, `Common/Algorithm/Framework/Portfolio/SignalExports/`) | n/a |
| Licence | have | Apache 2.0, similarity gate in CI (`LICENSE`, `tools/similarity_gate.sh`) | Apache 2.0 | n/a |

## Live trading and operations

Only **Interactive Brokers, paper account, daily run** has been proven against a broker. No
adapter has traded real money in Tradewind's own testing, and no other adapter has had a live,
paper or sandbox session (`CHANGELOG.md`, `docs/brokers.md`).

| area | standing | Tradewind (evidence) | Lean | real account |
|---|---|---|---|---|
| Interactive Brokers | partial | stocks, forex and futures contracts (`live/ibkr.py`); daily meta-portfolio run (`live/daily/`) | production brokerage | paper, daily run only; bar-by-bar intraday and futures orders not shown here as proven |
| Kraken spot | partial | `live/kraken.py`, checked against Kraken's OpenAPI file and a simulated server | production brokerage | no |
| Alpaca, OANDA | partial | `live/alpaca.py`, `live/oanda.py`; Alpaca is in the daily run, paper only | production brokerages | no |
| Tradier, Binance, Coinbase, Bybit, Bitfinex, Tastytrade, TradeStation, Webull, Public | partial | one adapter each on `live/rest.py`, fixtures only; spot or cash equities; not in the daily run | production brokerages | no |
| dYdX v4, generic FIX | partial | `live/dydx.py` (you supply the signing), `live/fix.py` (you supply the transport) | dYdX and FIX-based brokerages | no |
| Charles Schwab and others | missing | not written (`docs/brokers.md`) | Schwab, Zerodha, Samco, Eze, Trading Technologies and others (`Common/Brokerages/`) | n/a |
| Live data | partial | daily bar sources for IB and Kraken only (`live/ibkr.py`, `live/kraken.py`); any other adapter needs a `BarSource` of yours (`live/adapter.py`) | streaming data providers at all resolutions | IB: paper; Kraken: no |
| Guards and alerts | partial | order limits, kill switch, pacing (`live/guards.py`); a command run on alerts (`live/daily/session.py`); no built-in e-mail, SMS or webhook | risk models and notifications | IB paper only |
| Cloud and deployment | missing | cron, launchd and systemd examples (`docs/examples/schedule/`) | cloud platform and LEAN CLI | n/a |
| Maturity | partial | first release with an engine in November 2026 | in production for about ten years | no |

## Where Tradewind has something Lean does not, as far as we know

| what | evidence |
|---|---|
| `pip install tradewind`, numpy and pandas only | `pyproject.toml` |
| backtrader strategies run unchanged; on 0.0.3, 4 680 of 4 954 catalogue strategies had been compared when the release was cut: 411 bit-identical, 4 135 within tolerance, 22 divergences and 3 errors, the rest failing on one or both engines | `CHANGELOG.md` (0.0.3) |
| a fingerprint of engine, environment, data and strategy per run | `fingerprint.py` |
| a live session replayed from a write-ahead journal, refusing to start on a mismatch | `live/journal.py`, `live/engine.py` |
| a daily run that nets several strategies into one account and explains the gap to the backtest | `live/daily/` |
| two strategy APIs on one loop | `strategy.py`, `typed.py` |

## Gaps ranked by what the PWB catalogue needs

Counted by pattern matching on the 5 098 published `strategy.py` of the Papers With Backtest
catalogue (repository `papers`, commit `a8808739d3`). A count says that a file mentions or
loads something, not that the missing feature changes its result: read the small numbers as
reliable orders of magnitude and the large ones as upper bounds of the need.

Sizes: **S** one local addition; **M** a new module or a new model with its spec; **L** a
change to the engine's core.

| rank | gap | catalogue use | size |
|---|---|---|---|
| 1 | Options usable by the catalogue: chains read and traded without one pre-added feed per contract, American exercise and early assignment | 124 load a real option chain (`load_option_chain`); 57 of them keep their own option book and move the money with `add_cash`; none uses `add_options`. 116 also model options with Black-Scholes in the strategy | L (M for a chain-level option book alone) |
| 2 | Interest on idle cash from a rate series | about 92 credit a cash yield by hand with `add_cash` | S |
| 3 | Forex: financing of a position (carry, rollover), lots, FX margin | 266 load `Forex-Daily-Price`; 41 of them also move cash by hand, 36 of those with a carry or rate term in the file | M |
| 4 | Subscriptions that follow the universe (feeds added during the run) | 838 use a point-in-time universe (449 call `load_pit_universe`). They run today with every symbol loaded up front, so the cost is memory and time, which this page has not measured | L |
| 5 | Indicator library | 30 use built-in indicators; 745 compute theirs with pandas `rolling` / `ewm`; 28 define RSI, MACD, ATR or the like by hand | S per batch |
| 6 | Trailing stop orders | none uses `StopTrail`; 12 write a trailing stop by hand | S |
| 7 | Calendars of other markets | 276 name a foreign index; 1 uses a calendar module. At daily resolution the union clock serves them | M |
| 8 | Optimisation runner | none calls `optstrategy`; 5 call `run_strategy` in a loop; 212 optimise inside the strategy with scipy, cvxpy or scikit-learn, which needs nothing from the engine | M |
| 9 | Crypto derivatives (perpetuals, funding) | 1 names perpetuals and works on spot prices instead | M |
| 10 | CFD, tick / second / quote data, algorithm framework, research environment, cloud | 3 files mention CFDs; no strategy needs the others | S to L |

Not gaps for the catalogue: **futures** (53 load PWB futures, and the engine has the model) and
**minute bars** (42 use a 1-minute dataset).

Live brokers, live data and alerts are not ranked: a catalogue backtest does not use them.

## What was not verified

- No Lean run: Lean's side comes from its repository's file list, a few source files and its
  documentation, not from executing it. A row that names a directory rests on the files being
  there.
- The test suite was not run for this page, and no Tradewind behaviour was exercised: each
  Tradewind row comes from reading the source.
- "As far as we know" rows: the absence of a feature in Lean was not searched exhaustively.

For a concept-by-concept translation of code, see [Coming from Lean](coming-from-lean.md).
