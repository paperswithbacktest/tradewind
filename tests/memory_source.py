"""An external daily-bars source in memory (``tradewind.live.daily.sources.DailySource``), for
the fresh-price tests: the bars by symbol, what was asked, no network and no disk."""

from __future__ import annotations

import pandas as pd

from tradewind.live.daily.sources import FetchError


def bars(closes: dict[str, float], dividend: tuple[str, float] | None = None, volume: float = 1000.0) -> pd.DataFrame:
    """Daily bars of a stock or ETF: raw closes, and adjusted closes that take out ``dividend``
    (ex-date, amount) on every earlier day; open, high and low around the close."""
    rows = []
    for day, c in sorted(closes.items()):
        adj = c
        if dividend and day < dividend[0]:
            prev = closes[max(d for d in closes if d < dividend[0])]
            adj = c * (1 - dividend[1] / prev)
        rows.append({"date": day, "open": round(c * 0.99, 4), "high": round(c * 1.01, 4), "low": round(c * 0.98, 4),
                     "close": round(c, 4), "adj_close": round(adj, 4), "volume": volume})
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "adj_close", "volume"])


def rates(values: dict[str, float]) -> pd.DataFrame:
    """Daily bars of a currency pair: one rate a day, no adjusted close, no volume."""
    rows = [{"date": d, "open": r, "high": r, "low": r, "close": r, "adj_close": r, "volume": float("nan")}
            for d, r in sorted(values.items())]
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "adj_close", "volume"])


class MemorySource:
    """``answers``: ``{symbol: bars | Exception | callable}`` (a missing symbol is unknown, an
    exception is raised as a ``FetchError``); ``listing``: ``{symbol: row}`` or an exception;
    ``at_hand``: the bars ``cached`` returns. ``asked`` keeps the symbols asked, in order."""

    name = "memory"
    label = "the memory source"

    def __init__(self, answers: dict | None = None, *, listing=None, at_hand: dict | None = None):
        self.answers = dict(answers or {})
        self._listing = listing
        self.at_hand = dict(at_hand or {})
        self.asked: list[str] = []
        self.calls = 0

    def daily(self, kind: str, symbol: str) -> pd.DataFrame | None:
        self.calls += 1
        self.asked.append(symbol)
        ans = self.answers.get(symbol)
        if callable(ans) and not isinstance(ans, pd.DataFrame):
            ans = ans()
        if isinstance(ans, Exception):
            raise FetchError(str(ans))
        return None if ans is None else ans.copy()

    def cached(self, kind: str, symbol: str) -> pd.DataFrame | None:
        frame = self.at_hand.get(symbol)
        return None if frame is None else frame.copy()

    def listing(self) -> dict[str, dict]:
        if isinstance(self._listing, Exception):
            raise self._listing
        return dict(self._listing or {})


def factory_of(source: MemorySource, *, check=None):
    """A factory that returns ``source`` (``sources.register``); ``check``: its ``check()``."""

    def factory(cache_dir, session, **kwargs):
        factory.kwargs = dict(kwargs, cache_dir=cache_dir, session=session)
        return source

    factory.name, factory.label = source.name, source.label
    factory.cache_folders = {}
    if check is not None:
        factory.check = check
    return factory


def env_factory(cache_dir, session, **kwargs) -> MemorySource:
    """A source that knows nothing, as ``TRADEWIND_PRICE_SOURCE`` names it."""
    return MemorySource()


env_factory.name = "memory"
env_factory.label = MemorySource.label
