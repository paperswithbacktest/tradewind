# Tradewind

An Apache 2.0 backtesting engine compatible with the backtrader API, built for depth and speed.

```bash
pip install tradewind
```

A first backtest, with nothing to download:

```python
import numpy as np
import pandas as pd
import tradewind as tw


class SmaTrend(tw.Strategy):
    params = (("period", 50),)

    def __init__(self):
        self.sma = tw.ind.SMA(self.data.close, period=self.p.period)

    def next(self):
        invested = self.data.close[0] > self.sma[0]
        self.order_target_percent(target=0.95 if invested else 0.0)


# five years of synthetic daily bars: replace with your own open/high/low/close/volume
rng = np.random.default_rng(0)
close = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, 1260)))
dates = pd.bdate_range("2020-01-01", periods=1260)
prices = pd.DataFrame({"open": close, "high": close * 1.005, "low": close * 0.995,
                       "close": close, "volume": 1_000_000}, index=dates)

engine = tw.Engine()
engine.adddata(tw.feeds.PandasData(dataname=prices), name="DEMO")
engine.addstrategy(SmaTrend, period=50)
engine.addanalyzer(tw.analyzers.DrawDown, _name="dd")
engine.broker.setcash(100_000)
engine.broker.setcommission(commission=0.001)  # 0.1 % of each fill's value

strategy = engine.run()[0]
print(f"Final value: {engine.broker.getvalue():,.0f}")
print(f"Max drawdown: {strategy.analyzers.dd.get_analysis()['max']['drawdown']:.1f} %")
```

```text
Final value: 87,835
Max drawdown: 23.4 %
```

The prices are random, so the result only shows that the engine runs. Orders fill at the next
bar's open. An existing backtrader strategy runs by changing one line,
`import tradewind as bt`: see [migrating from backtrader](docs/migrating-from-backtrader.md).

Documentation: [docs/](docs/README.md) — [getting started](docs/getting-started.md), [how a backtest runs](docs/concepts.md), [migrating from backtrader](docs/migrating-from-backtrader.md), [coming from QuantConnect Lean](docs/coming-from-lean.md). Design documents: [spec/](spec/README.md).

Optional extras: `pip install 'tradewind[plot]'` for the native plots (matplotlib:
`strategy.analyzers.performance.plot()`, see [docs/plots.md](docs/plots.md));
`pip install 'tradewind[tearsheets]'` for Quantopian's tear sheets through
[pyfolio-reloaded](https://github.com/stefan-jansen/pyfolio-reloaded),
[alphalens-reloaded](https://github.com/stefan-jansen/alphalens-reloaded) and
[empyrical-reloaded](https://github.com/stefan-jansen/empyrical-reloaded) (Apache 2.0, not
distributed with Tradewind, see `NOTICE`; Python 3.11 or later).

![Sector momentum on Papers With Backtest data: portfolio value against SPY, drawdown, exposure and turnover, monthly returns](docs/images/momentum_sectors.png)

*Sector momentum (12-1), top 3 of the 9 SPDR sector ETFs, monthly; daily bars 1999-01-04 to
2026-10-30 (first trade 2000-01-04); 5 bp commission per fill, fills at the next open;
Papers With Backtest ETF prices (total return). CAGR 9.5 % against 8.6 % for SPY, Sharpe 0.61
against 0.53, max drawdown 44.0 % against 55.2 %. Code and two more examples:
[docs/real-data-examples.md](docs/real-data-examples.md).*

Releases: a `vX.Y.Z` tag matching the version in `pyproject.toml` builds, checks and publishes the package to PyPI through trusted publishing (`.github/workflows/release.yml`); nothing is published by hand.

Maintained by [Papers With Backtest](https://paperswithbacktest.com).
