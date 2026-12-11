"""Fresh closes for the daily run (tradewind.live.daily.fresh), without the network: the
external daily-bars source is one in memory (``memory_source.py``).

What is checked: a series is continued on the last common day before the dataset's last bar,
rescaled so that a dividend between the two cut-offs does not move the history; a dataset
whose last bar was partial gets the source's; two sources that disagree are refused; a live
symbol still behind, or one of a dataset with no source, stops the strategy with the list;
delisted names are left alone; the provider turns a stale worker into ``StaleData`` and
nothing is proposed; a source is found by its name, and its ``check()`` runs before anything.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import types

import numpy as np
import pandas as pd
import pytest
from memory_source import MemorySource, bars, env_factory, factory_of, rates

from tradewind.live.daily import MetaPortfolio, PwbProvider, Sleeve, StaleData, sources
from tradewind.live.daily.fresh import (
    FreshPrices,
    StalePrices,
    install,
    last_close_session,
    splice,
)

SESSION = "2026-11-18"


def sessions(start: str, end: str) -> list[str]:
    return [d.date().isoformat() for d in pd.bdate_range(start, end)]


def price_path(days: list[str], start: float, seed: int) -> dict[str, float]:
    rng = np.random.default_rng(seed)
    p = start * np.cumprod(1 + rng.normal(0, 0.01, len(days)))
    return {d: float(round(x, 4)) for d, x in zip(days, p)}


def pwb_rows(symbol: str, closes: dict[str, float], until: str, kind: str = "CS") -> pd.DataFrame:
    days = [d for d in closes if d <= until]
    return pd.DataFrame({"symbol": symbol, "date": [_dt.date.fromisoformat(d) for d in days],
                         "volume": 500, "close": [closes[d] for d in days], "type": kind,
                         "open": [closes[d] * 0.99 for d in days], "high": [closes[d] * 1.01 for d in days],
                         "low": [closes[d] * 0.98 for d in days]})


DAYS = sessions("2026-07-01", SESSION)
SPY = price_path(DAYS, 600.0, 1)


# -- the splice ----------------------------------------------------------------------------------
def test_a_dividend_between_the_cutoffs_rescales_the_tail_not_the_history():
    closes = price_path(DAYS, 100.0, 2)
    rows = pwb_rows("XYZ", closes, "2026-10-30")
    fresh = bars(closes, ("2026-11-10", 1.0))
    out, done = splice(rows, fresh, SESSION)
    assert done.status == "filled" and done.last_after == SESSION and done.anchor == "2026-10-29"
    # the history up to the anchor is the dataset's, divided by one factor: its returns are kept
    hist = out[out["date"] <= _dt.date(2026, 10, 29)].reset_index(drop=True)
    base = rows[rows["date"] <= _dt.date(2026, 10, 29)].reset_index(drop=True)
    for col in ("open", "high", "low", "close"):
        np.testing.assert_allclose(hist[col] * done.factor, base[col], rtol=1e-12)
    pd.testing.assert_frame_equal(hist.drop(columns=["open", "high", "low", "close"]),
                                  base.drop(columns=["open", "high", "low", "close"]))
    # after it, the source's prices: the last close is the traded price, and the return
    # across the ex-date is the dividend-adjusted one (nothing "un-adjusted" at the junction)
    s = out.set_index(out["date"].astype(str))["close"]
    assert s[SESSION] == pytest.approx(closes[SESSION], rel=1e-6)
    prev = closes["2026-11-09"]                                 # the session before the ex-date
    assert s["2026-11-10"] / s["2026-11-09"] == pytest.approx(closes["2026-11-10"] / (prev - 1.0), rel=1e-4)
    assert s["2026-10-30"] / s["2026-10-29"] == pytest.approx(closes["2026-10-30"] / closes["2026-10-29"], rel=1e-4)
    assert done.factor == pytest.approx(1 / (1 - 1.0 / prev), rel=1e-4) and done.spread < 1e-4
    assert out["date"].map(type).eq(_dt.date).all() and out["type"].eq("CS").all()
    assert out["volume"].dtype == rows["volume"].dtype


def test_a_partial_last_bar_is_replaced_and_reported():
    closes = price_path(DAYS, 50.0, 3)
    rows = pwb_rows("XYZ", closes, "2026-11-02")
    rows.loc[rows.index[-1], "close"] *= 1.03                  # downloaded during the session
    out, done = splice(rows, bars(closes), SESSION)
    assert done.anchor == "2026-10-30" and done.last_bar_gap == pytest.approx(0.03, rel=1e-3)
    s = out.set_index(out["date"].astype(str))["close"]
    assert s["2026-11-02"] == pytest.approx(closes["2026-11-02"], rel=1e-6)


def test_two_sources_that_disagree_are_refused():
    closes = price_path(DAYS, 20.0, 4)
    rows = pwb_rows("XYZ", closes, "2026-10-30")
    other = {d: c * (2.0 if d < "2026-10-28" else 1.0) for d, c in closes.items()}   # a split one source missed
    out, done = splice(rows, bars(other), SESSION)
    assert done.status == "refused" and "disagree" in done.reason
    assert out["date"].max() == _dt.date(2026, 10, 30)


def test_bars_after_the_session_are_not_taken():
    days = sessions("2026-07-01", "2026-11-19")
    closes = price_path(days, 20.0, 5)
    out, done = splice(pwb_rows("XYZ", closes, "2026-10-30"), bars(closes), SESSION)
    assert done.last_after == SESSION and out["date"].max() == _dt.date(2026, 11, 18)


# -- whole loads ---------------------------------------------------------------------------------
def frame_of(**series) -> pd.DataFrame:
    return pd.concat(series.values(), ignore_index=True)


def test_extend_fills_live_symbols_and_leaves_delisted_ones(tmp_path):
    a, b = price_path(DAYS, 30.0, 6), price_path(DAYS, 70.0, 7)
    dead = pwb_rows("DEAD", price_path(sessions("2020-01-01", "2021-06-30"), 5.0, 8), "2021-06-30")
    src = MemorySource({"SPY": bars(SPY), "AAA": bars(a), "BBB": bars(b)})
    fresh = FreshPrices(src, SESSION, log=lambda *x: None)
    frame = frame_of(a=pwb_rows("AAA", a, "2026-10-30"), b=pwb_rows("BBB", b, "2026-11-04"), d=dead)
    out = fresh.extend("Stocks-Daily-Price", frame)
    lasts = out.groupby("symbol")["date"].max().astype(str).to_dict()
    assert lasts == {"AAA": SESSION, "BBB": SESSION, "DEAD": "2021-06-30"}
    assert not fresh.stale and fresh.inactive == {"DEAD"}
    assert sorted(src.asked) == ["AAA", "BBB", "SPY"]
    # a second load in the same process asks nothing more
    fresh.extend("paperswithbacktest/Stocks-Daily-Price", frame)
    assert len(src.asked) == 3
    s = fresh.summary()
    assert s["filled"] == 2 and s["last"] == SESSION and s["refused"] == {}
    assert s["requests"] == 3 and s["source"] == "memory" and s["served"]["memory"] == ["AAA", "BBB", "SPY"]
    # other datasets pass through
    other = pd.DataFrame({"symbol": ["AAA"], "date": ["2020-01-01"], "eps": [1.0]})
    assert fresh.extend("Stocks-Quarterly-Earnings", other) is other


def test_a_symbol_still_behind_stops_the_strategy_with_the_list(tmp_path):
    a = price_path(DAYS, 30.0, 6)
    src = MemorySource({"SPY": bars(SPY), "AAA": bars(a)})       # ZZZ unknown to the source
    fresh = FreshPrices(src, SESSION, log=lambda *x: None)
    frame = frame_of(a=pwb_rows("AAA", a, "2026-10-30"), z=pwb_rows("ZZZ", a, "2026-10-30"))
    with pytest.raises(StalePrices, match="ZZZ"):
        fresh.extend("Stocks-Daily-Price", frame)
    assert list(fresh.stale) == ["ZZZ"] and "unknown" in fresh.stale["ZZZ"]
    assert fresh.summary()["refused"] == {"ZZZ": "the memory source does not know the symbol"}


def test_datasets_without_a_source_are_listed_as_not_covered(tmp_path):
    fresh = FreshPrices(MemorySource({"SPY": bars(SPY)}), SESSION, log=lambda *x: None)
    cl = pwb_rows("CL1", price_path(DAYS, 60.0, 9), "2026-10-30", kind="")
    with pytest.raises(StalePrices, match="CL1"):
        fresh.extend("Commodities-Daily-Price", cl)
    assert fresh.not_covered == {"CL1": "Commodities-Daily-Price"}


def test_a_holiday_is_read_off_the_market_not_the_calendar(tmp_path):
    a = price_path(DAYS, 30.0, 6)
    spy = {d: c for d, c in SPY.items() if d != SESSION}      # no bar on the session: a holiday
    a_src = {d: c for d, c in a.items() if d != SESSION}
    fresh = FreshPrices(MemorySource({"SPY": bars(spy), "AAA": bars(a_src)}), SESSION,
                        log=lambda *x: None)
    out = fresh.extend("ETFs-Daily-Price", pwb_rows("AAA", a, "2026-10-30", kind="ETF"))
    assert out["date"].max() == _dt.date(2026, 11, 17) and not fresh.stale


def test_forex_pairs_are_completed_from_the_daily_rates(tmp_path):
    eur = price_path(DAYS, 1.1, 10)
    src = MemorySource({"SPY": bars(SPY), "EURUSD": rates(eur)})
    fresh = FreshPrices(src, SESSION, log=lambda *x: None)
    rows = pwb_rows("EURUSD", eur, "2026-10-30").drop(columns="type")
    rows["volume"] = 0
    out = fresh.extend("Forex-Daily-Price", rows)
    assert out["date"].max() == _dt.date(2026, 11, 18) and out["volume"].eq(0).all()
    assert "EURUSD" in src.asked


def test_install_wraps_load_dataset_and_so_get_pricing(tmp_path):
    a = price_path(DAYS, 30.0, 6)
    module = types.SimpleNamespace(load_dataset=lambda path, symbols=None, **kw: pwb_rows("AAA", a, "2026-10-30"))
    module.get_pricing = lambda syms: module.load_dataset("ETFs-Daily-Price", syms)   # a module global lookup
    fresh = FreshPrices(MemorySource({"SPY": bars(SPY), "AAA": bars(a)}), SESSION, log=lambda *x: None)
    install(fresh, module)
    assert module.get_pricing(["AAA"])["date"].max() == _dt.date(2026, 11, 18)


def test_the_loads_load_dataset_makes_for_itself_pass_through(tmp_path):
    a = price_path(DAYS, 30.0, 6)
    fx = pwb_rows("AFNUSD", price_path(DAYS, 0.01, 11), "2026-10-30")        # unknown to the source
    module = types.SimpleNamespace()

    def load_dataset(path, symbols=None, **kw):
        if path == "Forex-Daily-Price":
            return fx
        module.load_dataset("Forex-Daily-Price")                           # to_usd's conversion table
        return pwb_rows("AAA", a, "2026-10-30")

    module.load_dataset = load_dataset
    src = MemorySource({"SPY": bars(SPY), "AAA": bars(a)})
    fresh = FreshPrices(src, SESSION, log=lambda *x: None)
    install(fresh, module)
    assert module.load_dataset("ETFs-Daily-Price", ["AAA"])["date"].max() == _dt.date(2026, 11, 18)
    assert not fresh.stale and not any("AFN" in s for s in src.asked)


def test_last_close_session_waits_for_the_new_york_close():
    utc = _dt.timezone.utc
    assert last_close_session(_dt.datetime(2026, 11, 18, 20, 0, tzinfo=utc)) == "2026-11-17"   # 15:00 NY
    assert last_close_session(_dt.datetime(2026, 11, 18, 22, 0, tzinfo=utc)) == "2026-11-18"   # 17:00 NY
    assert last_close_session(_dt.datetime(2026, 11, 22, 12, 0, tzinfo=utc)) == "2026-11-20"   # Sunday


# -- the provider --------------------------------------------------------------------------------
@pytest.fixture
def memory_source():
    """The source ``memory`` registered in the process, forgotten after the test."""
    src = MemorySource()
    sources.register("memory", factory_of(src))
    yield src
    sources.register("memory", None)


def test_a_stale_worker_stops_the_run_and_nothing_is_cached(tmp_path, monkeypatch, memory_source):
    meta = MetaPortfolio([Sleeve("s1", 1.0, path=str(tmp_path / "strategy.py"))], fresh_prices="memory",
                         stale_symbol_policy="block")           # strict: the worker stops on a stale symbol
    (tmp_path / "strategy.py").write_text("")
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        out = cmd[cmd.index("-m") + 3]
        with open(out, "w") as fh:
            json.dump({"books": [], "error": "StalePrices: ...", "stale": {"ZZZ": "unknown to the memory source"},
                       "fresh": {"filled": 0}}, fh)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("tradewind.live.daily.providers.subprocess.run", fake_run)
    provider = PwbProvider(meta, str(tmp_path / "run" / "books"), log=lambda *a: None)
    with pytest.raises(StaleData, match="ZZZ"):
        provider.books()
    assert seen["cmd"][seen["cmd"].index("--fresh-prices") + 1] == str(tmp_path / "run" / "prices")
    assert not any(f.endswith(".json") for _, _, fs in os.walk(tmp_path / "run" / "books") for f in fs)


def test_a_source_that_cannot_work_stops_the_run_before_anything(tmp_path, monkeypatch):
    def check():
        raise RuntimeError("the memory source needs its key in MEMORY_KEY")

    sources.register("memory", factory_of(MemorySource(), check=check))
    try:
        meta = MetaPortfolio([Sleeve("s1", 1.0)])
        with pytest.raises(RuntimeError, match="MEMORY_KEY"):
            PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr,memory")
        with pytest.raises(ValueError, match="no such source is installed"):
            PwbProvider(meta, str(tmp_path / "books"), fresh_prices="yahoo")
        PwbProvider(meta, str(tmp_path / "books"))              # off by default: no check
        PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr")     # IB alone: no external source
    finally:
        sources.register("memory", None)


def test_a_source_is_found_by_its_name(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="no daily-bars source named 'memory'"):
        sources.resolve("memory")
    # the environment: name=module:factory, inherited by the workers
    monkeypatch.setenv(sources.SOURCE_ENV, "memory=memory_source:env_factory")
    assert "memory" in sources.available() and sources.resolve("memory") is env_factory
    fresh = FreshPrices.from_env(str(tmp_path), SESSION, log=lambda *a: None, sources=("ibkr", "memory"),
                                 grace={"equity": 15}, public=False)
    assert isinstance(fresh.client, MemorySource) and isinstance(fresh.client, sources.DailySource)
    assert fresh.ib is not None and fresh.label == "the memory source"
    # a bare module:factory takes the factory's name
    monkeypatch.setenv(sources.SOURCE_ENV, "memory_source:env_factory")
    assert "memory" in sources.available()
    # one external source at most; without one, nothing but the listed sources
    with pytest.raises(ValueError, match="at most"):
        sources.external(("memory", "other"))
    assert FreshPrices.from_env(str(tmp_path), SESSION, sources=("ibkr",), public=False).client is None


def test_the_strategies_python_must_find_the_source_too(tmp_path, monkeypatch):
    """The workers resolve the source in their own environment: one that does not have it stops
    the run before any strategy, rather than failing every sleeve."""
    here = os.path.dirname(os.path.abspath(__file__))
    other = tmp_path / "python"                     # the strategies' interpreter
    other.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    other.chmod(0o755)
    meta = MetaPortfolio([Sleeve("s1", 1.0)], python=str(other))
    monkeypatch.setenv(sources.SOURCE_ENV, "memory=memory_source:env_factory")
    monkeypatch.delenv("PYTHONPATH", raising=False)     # the workers' environment does not have it
    with pytest.raises(RuntimeError, match="does not find the daily-bars source 'memory'"):
        PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr,memory", log=lambda *a: None)
    monkeypatch.setenv("PYTHONPATH", here)              # now it does
    PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr,memory", log=lambda *a: None)
    meta.python = str(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="could not be asked"):
        PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr,memory", log=lambda *a: None)
    PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr", log=lambda *a: None)   # no external source


def test_the_source_grace():
    g = {"equity": 15, "fx": 15, "source_equity": 60, "old_fx": 30}
    assert sources.source_grace(g) == {"equity": 60, "fx": 15, "old_fx": 30}
    assert sources.source_grace(g, ("source_", "old_")) == {"equity": 60, "fx": 30}
