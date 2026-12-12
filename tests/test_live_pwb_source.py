"""The ``pwb`` source (``live/daily/pwb_source.py``): the day's bars from the PWB data API.

**Equivalence with 0.0.9.** ``fixtures/pwb_prices/equivalence.json`` is written by the data
API's own test (``data-api``, ``services/api/tests/test_prices_equivalence.py``): it plays the
run below with Tradewind 0.0.9 (the version that read daily bars from a provider itself) on
simulated provider answers, asks the data API's route for every symbol 0.0.9 asked its
provider for, checks there that the route made the same provider requests and gives the same
bars, failures and log lines, and records two things here:

* ``exchanges``: each request the ``pwb`` source must send and the route's answer to it;
* ``expected``: what 0.0.9 produced (every completed frame, bit for bit; the strict mode's
  message; the log lines; the summary each worker writes; the report of who served what and
  its line; the symbols the run asks IB for the next day), with the provider's words replaced
  by the neutral ones the data API uses (the label ``PWB``, ``PWB listing``, the series names).

This test runs the same scenario with this version (``--fresh-prices ibkr,pwb``) against a fake
data API that replays ``exchanges`` (and fails on any request it does not expect, or in
another order), and requires ``expected``, out of strict mode and in it, with and without the
provider's failures. No network, no key.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import urllib.error
import urllib.parse
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tradewind.live.daily import ib_prices as new_ib
from tradewind.live.daily import sources
from tradewind.live.daily.fresh import FreshPrices, StalePrices
from tradewind.live.daily.pwb_source import KEY_ENV, PwbDaily
from tradewind.live.daily.session import prices_line
from tradewind.live.daily.sources import FetchError

DATA = json.loads((Path(__file__).parent / "fixtures" / "pwb_prices" / "equivalence.json").read_text())
SESSION, AFTER = DATA["session"], DATA["wall"]
DURING = _dt.datetime(2026, 11, 18, 21, 5, tzinfo=_dt.timezone.utc).timestamp()   # 16:05 New York: not final
KEY = "pwb-test-key"
BASE = "https://data.example.test"


# -- the run's inputs: the data API test's scenario (``prices_scenario.py``), number for number --
def sessions(start: str, end: str) -> list[str]:
    return [d.date().isoformat() for d in pd.bdate_range(start, end)]


def path(days, start: float, seed: int) -> dict[str, float]:
    rng = np.random.default_rng(seed)
    p = start * np.cumprod(1 + rng.normal(0, 0.01, len(days)))
    return {d: float(round(x, 4)) for d, x in zip(days, p)}


DAYS = sessions("2026-07-01", SESSION)
SPY = path(DAYS, 600.0, 1)
C = {s: path(DAYS, 20.0 + 7 * i, 100 + i) for i, s in enumerate(
    ("AAA", "BBB", "CCC", "DDD", "GONE", "MUTE", "NEWT", "ZZZ", "PBR.A", "TLT", "ABBV", "QQQ"))}
EUR, KRW = path(DAYS, 1.1, 40), path(DAYS, 0.00072, 41)
BTC = path(DAYS, 90_000.0, 42)
SPX = {d: c * 11.0 for d, c in SPY.items()}
VIX, VIXY = path(DAYS, 18.0, 43), path(DAYS, 40.0, 44)


def write_ib(cache: Path, folder: str, sym: str, closes: dict, *, fetched=AFTER, kind="equity", error=None):
    d = cache / SESSION / folder
    d.mkdir(parents=True, exist_ok=True)
    payload = {"symbol": sym, "kind": kind, "fetched_ts": fetched}
    if error:
        payload.update(error=error, code=162)
    else:
        payload["bars"] = [[day, c * 0.99, c * 1.01, c * 0.98, c, 1000.0] for day, c in sorted(closes.items())]
    (d / f"{sym}.json").write_text(json.dumps(payload))


def prepare(cache: Path) -> None:
    """The IB files the run collected, and the answer an earlier run left in the source's cache
    (the cross-check's other close)."""
    write_ib(cache, "IB_ADJUSTED_LAST", "SPY", SPY)
    write_ib(cache, "IB_ADJUSTED_LAST", "AAA", C["AAA"])
    write_ib(cache, "IB_ADJUSTED_LAST", "BBB", C["BBB"], error="No market data permissions")
    write_ib(cache, "IB_ADJUSTED_LAST", "CCC", C["CCC"], fetched=DURING)            # not final: the source serves it
    write_ib(cache, "IB_ADJUSTED_LAST", "ABBV", dict(C["ABBV"], **{SESSION: C["ABBV"][SESSION] * 1.01}))
    write_ib(cache, "IB_MIDPOINT", "EURUSD", EUR, kind="fx", error="No market data permissions for IDEALPRO CASH")
    for key, item in DATA["prewritten"].items():
        kind, symbol = key.split("/")
        d = cache / SESSION / {"equity": "PWB_EQUITY", "fx": "PWB_FX", "crypto": "PWB_CRYPTO"}[kind]
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{symbol}.json").write_text(json.dumps(item))


def rows(symbol: str, closes: dict, until: str, kind: str = "CS", adj: bool = False) -> pd.DataFrame:
    days = [d for d in closes if d <= until]
    out = pd.DataFrame({"symbol": symbol, "date": [_dt.date.fromisoformat(d) for d in days],
                        "volume": 500, "close": [closes[d] for d in days], "type": kind,
                        "open": [closes[d] * 0.99 for d in days], "high": [closes[d] * 1.01 for d in days],
                        "low": [closes[d] * 0.98 for d in days]})
    if adj:
        out["adj_close"] = out["close"] * 0.97
    return out


def loads() -> list[tuple[str, pd.DataFrame]]:
    stocks = pd.concat([rows(s, C[s], "2026-10-30") for s in ("AAA", "BBB", "CCC", "DDD", "GONE", "MUTE", "NEWT",
                                                              "ZZZ", "PBR.A", "TLT", "ABBV")]
                       + [rows("DEAD", path(sessions("2020-01-01", "2021-06-30"), 5.0, 9), "2021-06-30")],
                       ignore_index=True)
    stocks.loc[stocks.index[(stocks["symbol"] == "AAA")][-1], "close"] *= 1.03      # a partial last bar
    fx = pd.concat([rows("EURUSD", EUR, "2026-10-30"), rows("KRWUSD", KRW, "2026-10-30")], ignore_index=True)
    fx["volume"] = 0
    return [("paperswithbacktest/Stocks-Daily-Price", stocks),
            ("paperswithbacktest/ETFs-Daily-Price", rows("QQQ", C["QQQ"], "2026-11-04", kind="ETF", adj=True)),
            ("paperswithbacktest/Forex-Daily-Price", fx.drop(columns="type")),
            ("paperswithbacktest/Cryptocurrencies-Daily-Price", rows("BTCUSD", BTC, "2026-10-30", kind="")),
            ("paperswithbacktest/Indices-Daily-Price",
             pd.concat([rows("SPX", SPX, "2026-10-21", kind=""), rows("VIX", VIX, "2026-10-21", kind="")],
                       ignore_index=True)),
            ("paperswithbacktest/Commodities-Daily-Price", rows("CL1", path(DAYS, 60.0, 9), "2026-10-30", kind="")),
            ("paperswithbacktest/Stocks-Quarterly-Earnings",
             pd.DataFrame({"symbol": ["AAA"], "date": ["2020-01-01"], "eps": [1.0]}))]


def canon(value):
    """JSON that compares bit for bit (the data API test's ``canon``)."""
    if isinstance(value, pd.DataFrame):
        def kind(dtype) -> str:
            name = str(dtype)
            if name in ("object", "str", "string") or name.startswith("string"):
                return "text"
            return name
        return {"columns": [str(c) for c in value.columns], "dtypes": [kind(t) for t in value.dtypes],
                "index": [canon(i) for i in value.index], "cells": [[canon(x) for x in row]
                                                                   for row in value.itertuples(index=False)]}
    if isinstance(value, dict):
        return {str(k): canon(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [canon(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(canon(v) for v in value)
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        x = float(value)
        return "nan" if math.isnan(x) else x.hex()
    if isinstance(value, (pd.Timestamp, _dt.datetime, _dt.date)):
        return value.isoformat()
    if value is None or isinstance(value, str):
        return value
    return str(value)


def test_the_scenario_starts_from_the_data_api_tests_numbers():
    payload = {"loads": [[repo, canon(frame)] for repo, frame in loads()],
               "series": canon({"SPY": SPY, "C": C, "EUR": EUR, "KRW": KRW, "BTC": BTC, "VIX": VIX, "VIXY": VIXY})}
    assert hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() == DATA["inputs"]


# -- the data API, replayed --------------------------------------------------------------------------
class Replay:
    """``get(url, headers, timeout)`` answering ``exchanges`` in turn; any other request fails."""

    def __init__(self, exchanges: list[dict]):
        self.exchanges = list(exchanges)
        self.seen: list[tuple[str, dict]] = []

    def __call__(self, url: str, headers: dict, timeout: float):
        assert headers.get("pwb-api-key") == KEY
        route, _, query = url.partition("?")
        params = dict(urllib.parse.parse_qsl(query))
        self.seen.append((route, params))
        assert self.exchanges, f"unexpected request {route} {params}"
        ex = self.exchanges.pop(0)
        assert (route, params) == (BASE + ex["route"], ex["params"]), (route, params, ex["route"], ex["params"])
        return ex["status"], json.dumps(ex["body"])


def settings() -> dict:
    s = DATA["settings"]
    return {"tolerance": s["tolerance"], "proxies": s["proxies"], "approximate": set(s["approximate"]),
            "sources": tuple(s["sources"]), "grace": s["grace"], "public": s["public"]}


def run(cache: Path, scenario: dict, get, *, strict: bool):
    logs: list[str] = []
    f = FreshPrices.from_env(str(cache), SESSION, log=logs.append, strict=strict, key=KEY, base_url=BASE, get=get,
                             sleep=lambda s: None, wall=lambda: AFTER, **settings())
    outs, errors = [], []
    for repo, frame in loads():
        try:
            outs.append(f.extend(repo, frame.copy()))
        except StalePrices as exc:
            outs.append(None)
            errors.append(str(exc))
    return f, outs, errors, logs


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv(sources.SOURCE_ENV, raising=False)


@pytest.mark.parametrize("name", ["plain", "plain_strict", "flaky", "flaky_strict"])
def test_the_pwb_source_produces_what_0_0_9_produced(tmp_path, name):
    scenario = DATA["scenarios"][name]
    expected = scenario["expected"]
    prepare(tmp_path)
    replay = Replay(scenario["exchanges"])
    f, outs, errors, logs = run(tmp_path, scenario, replay, strict=scenario["strict"])
    assert isinstance(f.client, PwbDaily)
    assert replay.exchanges == [] and len(replay.seen) == len(scenario["exchanges"]) > 10
    assert [None if o is None else canon(o) for o in outs] == expected["frames"]
    assert errors == expected["errors"]
    assert logs == expected["logs"]
    summary = f.summary()
    assert canon(summary) == expected["summary"]
    served = {k: set(v) for k, v in summary["served"].items()}
    report = new_ib.summarize(served, set(summary["stale"]), source="pwb", label=PwbDaily.label)
    assert canon(report) == expected["report"]
    extra = {"sources": ["ibkr", "pwb"], "ib": {"asked": 6, "served": 4, "seconds": 3.0}}
    assert prices_line(dict(report, **extra)) == expected["line"]
    assert new_ib.universe(str(tmp_path), SESSION, None, [], ["SPY"], folders=PwbDaily.cache_folders) \
        == expected["universe"]
    # what the scenario covers, so that "equal" is not "equal and empty"
    causes = {k: v["cause"] for k, v in summary["stale_info"].items()}
    assert {"DDD", "GONE", "MUTE", "NEWT", "ZZZ", "CL1"} <= set(causes)
    assert summary["requests"] > 15 and "ABBV" in summary["crosscheck"]


def test_a_rerun_of_the_day_asks_the_data_api_nothing(tmp_path):
    """The session's answers are kept: a second run of the day (the send after the propose)
    reads them, with the same frames and causes and no request."""
    scenario = DATA["scenarios"]["plain"]
    prepare(tmp_path)
    run(tmp_path, scenario, Replay(scenario["exchanges"]), strict=False)
    again = Replay([])
    f, outs, _, _ = run(tmp_path, scenario, again, strict=False)
    assert again.seen == []
    assert [None if o is None else canon(o) for o in outs] == scenario["expected"]["frames"]
    assert ({k: v["cause"] for k, v in f.stale_info.items()}
            == {k: v["cause"] for k, v in scenario["expected"]["summary"]["stale_info"].items()})


# -- the source alone ------------------------------------------------------------------------------
def answer(symbol: str, status: str = "ok", **extra) -> dict:
    item = {"symbol": symbol, "status": status, "requests": 1, "log": [], "cached": False, "fetched_at": AFTER}
    if status == "ok":
        item["bars"] = [{"date": d, "open": c, "high": c, "low": c, "close": c, "adj_close": c, "volume": 10.0}
                        for d, c in sorted(SPY.items())]
    item.update(extra)
    return {"date": SESSION, "kind": "equity", "adjusted": True, "results": [item], "requests": item["requests"]}


class Scripted:
    """``get``: the answers given in turn, ``(status, body)`` or an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.urls: list[str] = []
        self.headers: list[dict] = []

    def __call__(self, url, headers, timeout):
        self.urls.append(url)
        self.headers.append(headers)
        item = self.answers.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return status, body if isinstance(body, str) else json.dumps(body)


def source(tmp_path, get, **kw) -> PwbDaily:
    return PwbDaily(str(tmp_path), SESSION, key=KEY, base_url=BASE, get=get, sleep=lambda s: None,
                    wall=lambda: AFTER, **kw)


def test_check_stops_the_run_for_a_missing_refused_or_non_admin_key(monkeypatch):
    with pytest.raises(RuntimeError, match="need the account's key in PWB_API_KEY"):
        PwbDaily.check()
    monkeypatch.setenv(KEY_ENV, KEY)
    admin_only = (403, {"error": "Daily prices are reserved to admin accounts", "code": "admin_only"})
    with pytest.raises(RuntimeError, match="PWB_API_KEY is not an admin key") as err:
        PwbDaily.check(BASE, Scripted(admin_only))
    assert KEY not in str(err.value)
    with pytest.raises(RuntimeError, match="refused PWB_API_KEY"):
        PwbDaily.check(BASE, Scripted((403, {"error": "Invalid PWB-API-Key"})))
    with pytest.raises(RuntimeError, match="serves no daily prices"):
        PwbDaily.check(BASE, Scripted((503, {"error": "not available", "code": "not_configured"})))
    ok = Scripted((200, {"results": []}))
    PwbDaily.check(BASE, ok)
    assert ok.urls == [BASE + "/v1/prices/daily"] and ok.headers[0]["pwb-api-key"] == KEY
    PwbDaily.check(BASE, Scripted(urllib.error.URLError("down")))       # out of reach: the run goes on


def test_the_run_refuses_to_start_without_the_key(tmp_path):
    from tradewind.live.daily import MetaPortfolio, PwbProvider, Sleeve

    meta = MetaPortfolio([Sleeve("s1", 1.0)])
    with pytest.raises(RuntimeError, match="fresh prices from PWB need the account's key in PWB_API_KEY"):
        PwbProvider(meta, str(tmp_path / "books"), fresh_prices="ibkr,pwb", log=lambda *a: None)


def test_pwb_is_shipped_and_its_url_configurable(monkeypatch):
    assert "pwb" in sources.available() and sources.resolve("pwb") is PwbDaily
    from tradewind.live.daily.providers import parse_sources

    assert tuple(parse_sources("ibkr,pwb")) == ("ibkr", "pwb")
    monkeypatch.setenv("TRADEWIND_PWB_API_URL", "https://other.example.test/")
    assert PwbDaily("/tmp/x", SESSION, key=KEY).base_url == "https://other.example.test"


def test_daily_asks_once_a_session_and_keeps_the_answer(tmp_path):
    get = Scripted((200, answer("SPY", log=["[prices] PWB gave an empty answer for SPY: asked again in 5 s"])))
    logs: list[str] = []
    src = source(tmp_path, get, log=logs.append)
    frame = src.daily("equity", "SPY")
    assert frame["date"].iloc[-1] == SESSION and list(frame.columns) == ["date", "open", "high", "low", "close",
                                                                        "adj_close", "volume"]
    query = dict(urllib.parse.parse_qsl(get.urls[0].split("?", 1)[1]))
    assert query["kind"] == "equity" and query["symbols"] == "SPY" and query["date"] == SESSION
    assert float(query["since"]) == new_ib.bar_complete_at("equity", SESSION, {})
    assert logs == ["[prices] PWB gave an empty answer for SPY: asked again in 5 s"] and src.calls == 1
    assert src.daily("equity", "SPY").equals(frame) and len(get.urls) == 1     # the session's cache
    assert src.cached("equity", "SPY").equals(frame)
    assert (tmp_path / SESSION / "PWB_EQUITY" / "SPY.json").exists()


def test_the_sessions_bar_read_before_it_is_final_is_dropped_then_asked_again(tmp_path):
    early = answer("SPY", fetched_at=DURING)
    get = Scripted((200, early), (200, answer("SPY")))
    clock = {"now": DURING}
    src = PwbDaily(str(tmp_path), SESSION, key=KEY, base_url=BASE, get=get, wall=lambda: clock["now"])
    frame = src.daily("equity", "SPY")
    assert frame["date"].iloc[-1] < SESSION
    assert "since" not in get.urls[0]                                         # not final yet: no since
    clock["now"] = AFTER
    assert src.daily("equity", "SPY")["date"].iloc[-1] == SESSION and len(get.urls) == 2


def test_unknown_errors_and_retries(tmp_path):
    get = Scripted((200, answer("ZZZ", "unknown")),
                   (200, answer("TLT", "error", error="empty answer for TLT after 4 tries", fetched_at=None)),
                   urllib.error.URLError(f"reset (key {KEY})"), (502, "<html>"), (429, {"error": "Too many"}),
                   (200, answer("QQQ")))
    src = source(tmp_path, get, retries=3)
    assert src.daily("equity", "ZZZ") is None
    with pytest.raises(FetchError, match="empty answer for TLT after 4 tries"):
        src.daily("equity", "TLT")
    assert not (tmp_path / SESSION / "PWB_EQUITY" / "TLT.json").exists()     # a failure is not kept
    # a network error, a 502 and nginx's 429 are asked again, then served
    assert src.daily("equity", "QQQ")["date"].iloc[-1] == SESSION and len(get.urls) == 6
    assert src.daily("index", "SPX") is None and len(get.urls) == 6         # not a kind it serves


def test_a_cdn_time_out_is_asked_again_and_served(tmp_path):
    # 524: the origin took longer than the CDN waits (about 100 s) but keeps its answer
    get = Scripted((524, "<html>A timeout occurred</html>"), (524, "<html>"), (200, answer("SPY")))
    src = source(tmp_path, get)
    assert src.daily("equity", "SPY")["date"].iloc[-1] == SESSION and len(get.urls) == 3


def test_a_data_api_out_of_reach_does_not_hold_the_run(tmp_path):
    # a hung data API: each request times out; after the slow retries the symbol is a
    # FetchError, and the run's other symbols (this worker's and the next one's) fail at once
    logs: list[str] = []
    get = Scripted(*[TimeoutError("timed out")] * 3)
    src = source(tmp_path, get, slow_retries=2, log=logs.append)
    with pytest.raises(FetchError, match="could not be reached"):
        src.daily("equity", "SPY")
    assert len(get.urls) == 3 and any("not asked for 600 s" in line for line in logs)
    with pytest.raises(FetchError, match="not asked again"):
        src.daily("equity", "QQQ")
    with pytest.raises(FetchError, match="not asked again"):
        source(tmp_path, Scripted()).daily("equity", "TLT")          # another strategy's worker
    assert len(get.urls) == 3
    # ten minutes later it is asked again
    later = PwbDaily(str(tmp_path), SESSION, key=KEY, base_url=BASE, get=Scripted((200, answer("QQQ"))),
                     sleep=lambda s: None, wall=lambda: AFTER + 601)
    assert later.daily("equity", "QQQ")["date"].iloc[-1] == SESSION
    # a 502 after its retries counts as out of reach too; a 403 does not
    other = tmp_path / "other"
    src = source(other, Scripted((502, "<html>"), (502, "<html>"), (502, "<html>")))
    with pytest.raises(FetchError, match="answered 502"):
        src.daily("equity", "SPY")
    assert (other / SESSION / "PWB_UNREACHABLE.json").exists()


def test_a_key_refused_mid_run_is_a_fetch_error_without_the_key(tmp_path):
    src = source(tmp_path, Scripted((403, {"error": "Daily prices are reserved to admin accounts",
                                           "code": "admin_only"}), urllib.error.URLError(f"no route {KEY}"),
                                    urllib.error.URLError(f"no route {KEY}"), urllib.error.URLError(f"no route {KEY}")))
    with pytest.raises(FetchError, match="not an admin key") as err:
        src.daily("equity", "SPY")
    with pytest.raises(FetchError, match="could not be reached") as err2:
        src.daily("equity", "AAA")
    assert KEY not in str(err.value) + str(err2.value)


def test_listing_is_kept_only_when_complete(tmp_path):
    part = {"date": SESSION, "rows": {"SPY": {"symbol": "SPY", "state": "active"}}, "complete": False,
            "requests": 2, "log": ["[prices] listing delisted not read: down"]}
    full = dict(part, complete=True, log=[])
    get = Scripted((200, part), (200, full))
    logs: list[str] = []
    assert source(tmp_path, get, log=logs.append).listing() == {"SPY": {"symbol": "SPY", "state": "active"}}
    assert logs == ["[prices] listing delisted not read: down"]
    assert not (tmp_path / SESSION / "PWB_LISTING.json").exists()
    source(tmp_path, get).listing()
    source(tmp_path, get).listing()
    assert len(get.urls) == 2


def test_requests_name_the_client_not_python_urllib(monkeypatch):
    import urllib.request

    from tradewind import __version__
    from tradewind.live.daily import pwb_source

    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        seen["ua"] = req.get_header("User-agent")
        seen["key"] = req.get_header("Pwb-api-key")
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    pwb_source._http_get("https://example.test/v1/prices/daily", {"pwb-api-key": "k"}, 5.0)
    assert seen["ua"].startswith(f"tradewind/{__version__}")
    assert "Python-urllib" not in seen["ua"]
    assert seen["key"] == "k"
