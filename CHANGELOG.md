# Changelog

Tradewind follows strict semantic versioning from 1.0; before 1.0 a minor version may break the
compatible API, and every such break is listed here and in `docs/migrating-from-backtrader.md`.

## 0.0.3 (unreleased: draft for the release pull request)

Everything merged on `main` since 0.0.2 (pull requests #10 to #58). With the default models
(`ModelSet.oracle()`), runs stay those of the reference engine: the corpus oracle's CI subset
is identical, and every divergence the parity campaign on pwb-toolbox 0.1.54 has found is
explained (final count to fill in at release, from `parity_0154.md`).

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
  benchmark against backtrader (#35, then time, memory and bar-by-bar equality in this
  release's benchmark pull request); spec/12, the default-engine switch (#47).

## 0.0.2 (8 Nov 2026)

First release of the engine: the compatible API on daily bars, the interfaces of spec/05
(`Security`, `CashBook`, the eight pluggable models, clock, event bus), identical to the
oracle on the synthetic probes and on the 804 corpus strategies of the 0.1.45 parity pass
(the last one draws unseeded random numbers; identical once seeded).

## 0.0.1 (31 Oct 2026)

Name reservation on PyPI.
