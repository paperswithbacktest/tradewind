"""The public sources of the foreign 10-year yields and the VIX (tradewind.live.daily.public_prices),
on answers recorded from each publisher on 2026-12-05 -- never the network.

Recorded (``tests/fixtures/public/``): the Bundesbank's BBSIS Svensson 10-year csv, Bank of
Canada Valet's ``BD.CDN.10YR.DQ.YLD`` csv, the Bank of England's IADB csv (``IUDMNZC`` and
``IUDMNPY``), Japan's Ministry of Finance ``jgbcme.csv`` (December 2026) and the last 110 rows
of ``jgbcme_all.csv`` under its two header lines, and the last 110 rows of Cboe's
``VIX_History.csv`` under its header (the two long histories are cut to keep the repository
small; the rows are as served).

What is checked: each answer is read with its missing values dropped; the requests carry a
declared User-Agent, are spaced per host and cached per session; a refusal (HTTP 403) is not
asked again by the process, a 429 gives the host up for the session, an unreadable answer
fails at once and only network or server errors are retried; through ``FreshPrices`` the four yields continue the catalogue's price index and
the Bank of England's two-day publication leaves ``GB10Y`` lagged; ``CH10Y`` and ``AU10Y`` stay
``no_source`` with their reason; the VIX refused from IB's own levels is continued with FRED's
``VIXCLS``, and with Cboe's history when FRED cannot be read or is the less recent; the catalogue's last point
(2026-10-30) meets each public series within a few basis points.
"""

from __future__ import annotations

import datetime as _dt
import io
import os
import sys
import types
import urllib.error
import urllib.request

import pandas as pd
import pytest

from tradewind.live.daily import public_prices as pp
from tradewind.live.daily.fresh import AlphaVantage, FreshPrices
from tradewind.live.daily.public_prices import (
    NO_PUBLIC_DAILY,
    PUBLIC_FALLBACKS,
    PUBLIC_SERIES,
    AccessRefused,
    PublicClient,
    parse_answer,
    source_urls,
    splice_public,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_live_fresh import KEY, av_equity, price_path, sessions

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "public")
BONDS, INDICES = "Bonds-Daily-Price", "Indices-Daily-Price"
SPEC = {s: PUBLIC_SERIES[(BONDS, s)] for s in ("DE10Y", "CA10Y", "JP10Y", "GB10Y")}
CBOE = PUBLIC_FALLBACKS[(INDICES, "VIX")][0]
SESSION = "2026-12-03"

#: the catalogue's last bar of Bonds-Daily-Price (2026-10-30), price index ``100 / (1 + y)^10``
CATALOGUE_LAST = {"DE10Y": 72.147, "JP10Y": 76.090, "GB10Y": 59.712, "CA10Y": 68.876}


def recorded(name: str) -> str:
    with open(os.path.join(FIX, name), "rb") as fh:
        return fh.read().decode("utf-8-sig", errors="replace")


def publisher(url: str) -> str:
    """The recorded answer of a request, by publisher."""
    if "bundesbank.de" in url:
        return recorded("bundesbank_de10y.csv")
    if "bankofcanada.ca" in url:
        return recorded("boc_ca10y.csv")
    if "bankofengland.co.uk" in url:
        return recorded("boe_gb10y.csv")
    if "jgbcme_all.csv" in url:
        return recorded("mof_jgbcme_all_tail.csv")
    if "jgbcme.csv" in url:
        return recorded("mof_jgbcme.csv")
    if "cboe.com" in url:
        return recorded("cboe_vix_tail.csv")
    raise OSError(f"HTTP Error 404: {url}")


class Recorder:
    def __init__(self, answer=publisher):
        self.answer = answer
        self.urls: list[str] = []

    def __call__(self, url: str) -> str:
        self.urls.append(url)
        return self.answer(url)


@pytest.fixture(autouse=True)
def _fresh_hosts(monkeypatch):
    """Each test starts with no host asked, refused or throttled in the process."""
    monkeypatch.setattr(pp, "_LAST_REQUEST", {})
    monkeypatch.setattr(pp, "_REFUSED_HOSTS", {})
    monkeypatch.setattr(pp, "_THROTTLED_HOSTS", {})


def public_client(tmp_path, get, **kw) -> PublicClient:
    kw.setdefault("sleep", lambda s: None)
    return PublicClient(str(tmp_path / "prices"), SESSION, get=get, log=lambda *a: None, **kw)


# -- the answers -------------------------------------------------------------------------------------
def test_each_publisher_answer_is_read():
    de = parse_answer(SPEC["DE10Y"], recorded("bundesbank_de10y.csv"))
    assert de["date"].iloc[-1] == "2026-12-04" and de["value"].iloc[-1] == 3.31
    assert "2026-11-01" not in set(de["date"])                         # a Sunday: "." dropped
    ca = parse_answer(SPEC["CA10Y"], recorded("boc_ca10y.csv"))
    assert ca["date"].iloc[-1] == "2026-12-03" and ca["value"].iloc[-1] == 3.84 and len(ca) == 47
    gb = parse_answer(SPEC["GB10Y"], recorded("boe_gb10y.csv"))
    assert gb["date"].iloc[-1] == "2026-12-02" and gb["value"].iloc[-1] == 5.2299     # IUDMNZC, not IUDMNPY
    jp = parse_answer(SPEC["JP10Y"], recorded("mof_jgbcme.csv"))
    assert jp["date"].tolist() == ["2026-12-01", "2026-12-02", "2026-12-03"] and jp["value"].iloc[-1] == 2.81
    hist = parse_answer(SPEC["JP10Y"], recorded("mof_jgbcme_all_tail.csv"))
    assert hist["date"].iloc[-1] == "2026-11-30" and hist["value"].iloc[-1] == 2.71
    vix = parse_answer(CBOE, recorded("cboe_vix_tail.csv"))
    assert vix["date"].iloc[-1] == "2026-12-04" and vix["value"].iloc[-1] == 21.67
    for spec in (*SPEC.values(), CBOE):
        with pytest.raises(ValueError):
            parse_answer(spec, "<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD></HTML>")


def test_the_requests_of_each_publisher():
    de = source_urls(SPEC["DE10Y"], "2026-08-05")
    assert de == [("https://api.statistiken.bundesbank.de/rest/data/BBSIS/D.I.ZST.ZI.EUR.S1311.B.A604.R10XX.R.A.A."
                   "_Z._Z.A?format=csv&lang=en&startPeriod=2026-08-05")]
    assert source_urls(SPEC["CA10Y"], "2026-08-05") == [
        "https://www.bankofcanada.ca/valet/observations/BD.CDN.10YR.DQ.YLD/csv?start_date=2026-08-05"]
    gb = source_urls(SPEC["GB10Y"], "2026-08-05")[0]
    assert "Datefrom=05/Aug/2026" in gb and "SeriesCodes=IUDMNZC" in gb
    assert [u.rsplit("/", 1)[1] for u in source_urls(SPEC["JP10Y"], "2026-08-05")] == ["jgbcme_all.csv",
                                                                                      "jgbcme.csv"]
    assert source_urls(CBOE, "2026-08-05") == [("https://cdn.cboe.com/api/global/us_indices/daily_prices/"
                                                "VIX_History.csv")]


# -- the client ----------------------------------------------------------------------------------------
def test_requests_declare_who_asks(monkeypatch):
    seen = {}

    def urlopen(req, timeout):
        seen["ua"], seen["url"] = req.get_header("User-agent"), req.full_url
        return io.BytesIO(b"\xef\xbb\xbfobservation_date,DGS10\n2026-12-03,4.1\n")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert pp._http_get("https://example.invalid/x.csv").startswith("observation_date")   # BOM dropped
    assert seen["ua"].startswith("tradewind/") and "github.com/paperswithbacktest/tradewind" in seen["ua"]


def test_requests_to_a_host_are_spaced_and_cached_per_session(tmp_path):
    clock = types.SimpleNamespace(t=100.0)
    waits: list[float] = []

    def sleep(s):
        waits.append(s)
        clock.t += s

    get = Recorder()
    c = public_client(tmp_path, get, sleep=sleep, monotonic=lambda: clock.t)
    jp = c.read(SPEC["JP10Y"], "2026-08-05")                          # two files of the same host
    assert len(get.urls) == 2 and waits == [pytest.approx(2.0)]
    assert jp["date"].iloc[0] >= "2026-08-05" and jp["date"].iloc[-1] == "2026-12-03"
    assert "2026-11-30" in set(jp["date"]) and "2026-12-01" in set(jp["date"])          # both files joined
    c.read(SPEC["CA10Y"], "2026-08-05")                                # another host: no wait
    assert waits == [pytest.approx(2.0)]
    again = public_client(tmp_path, get, sleep=sleep, monotonic=lambda: clock.t)
    assert again.read(SPEC["JP10Y"], "2026-08-05").equals(jp) and len(get.urls) == 3   # the session's cache
    assert os.path.exists(tmp_path / "prices" / SESSION / "public" / "mof-10Y.csv")
    # a start on a weekend is covered by a series that starts the next business day
    assert public_client(tmp_path, get).read(SPEC["CA10Y"], "2026-09-26") is not None and len(get.urls) == 3


def http_error(code: int, headers: dict | None = None):
    import email.message

    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v

    def fail(url):
        raise urllib.error.HTTPError(url, code, "error", msg, None)

    return fail


def test_a_refused_host_is_never_asked_again_by_the_process(tmp_path):
    get = Recorder(http_error(403))
    with pytest.raises(AccessRefused, match="HTTP 403"):
        public_client(tmp_path, get).read(SPEC["GB10Y"], "2026-08-05")
    assert len(get.urls) == 1                                          # not retried
    other = Recorder()                                                 # another client, another series: same host
    with pytest.raises(AccessRefused, match="not asked again"):
        public_client(tmp_path / "b", other).read(pp.PublicSeries(BONDS, "GB5Y", "IUDSNZC", source="boe"),
                                                  "2026-08-05")
    assert other.urls == []
    assert public_client(tmp_path / "c", other).read(SPEC["CA10Y"], "2026-08-05") is not None   # other hosts asked


def test_too_many_requests_gives_the_host_up_for_the_session(tmp_path):
    get = Recorder(http_error(429, {"Retry-After": "3600"}))
    waits: list[float] = []
    with pytest.raises(pp.Throttled, match="Retry-After 3600"):
        public_client(tmp_path, get, sleep=waits.append).read(SPEC["CA10Y"], "2026-08-05")
    assert len(get.urls) == 1 and not any(w >= 3600 for w in waits)    # not retried, not waited for
    with pytest.raises(pp.Throttled):
        public_client(tmp_path, get).read(SPEC["CA10Y"], "2026-08-05")
    assert len(get.urls) == 1


def test_an_unreadable_answer_fails_at_once_and_a_network_failure_is_retried(tmp_path):
    get = Recorder(lambda url: "<HTML><TITLE>Maintenance</TITLE></HTML>")
    with pytest.raises(RuntimeError, match="cannot be read"):
        public_client(tmp_path, get).read(SPEC["DE10Y"], "2026-08-05")
    assert len(get.urls) == 1
    get = Recorder(http_error(404))
    with pytest.raises(RuntimeError, match="HTTP 404"):
        public_client(tmp_path, get).read(SPEC["DE10Y"], "2026-08-05")
    assert len(get.urls) == 1
    answers = [OSError("timed out"), urllib.error.HTTPError("u", 503, "busy", None, None)]   # type: ignore[arg-type]

    def flaky(url):
        if answers:
            raise answers.pop(0)
        return publisher(url)

    get = Recorder(flaky)
    assert public_client(tmp_path / "d", get).read(SPEC["DE10Y"], "2026-08-05")["date"].iloc[-1] == "2026-12-04"
    assert len(get.urls) == 3


# -- through FreshPrices -------------------------------------------------------------------------------
def spy() -> dict:
    return av_equity(price_path(sessions("2026-06-01", SESSION), 600.0, 5))


def fresh_with(tmp_path, get, ib=None) -> tuple[FreshPrices, list[str]]:
    import json

    logs: list[str] = []
    av = AlphaVantage(str(tmp_path / "prices"), SESSION, key=KEY, sleep=lambda s: None, log=lambda *a: None,
                      get=lambda url: json.dumps(spy() if "symbol=SPY" in url else {"Error Message": "Invalid"}))
    return FreshPrices(av, SESSION, log=logs.append, strict=False, ib=ib,
                       fred=public_client(tmp_path, get)), logs


def catalogue_rows(symbol: str, until: str = "2026-10-30", basis_bp: float = 3.0) -> pd.DataFrame:
    """The catalogue's price index on the publisher's own days, a constant basis away."""
    pub = parse_answer(SPEC[symbol], publisher(source_urls(SPEC[symbol], "2026-08-01")[-1]))
    if symbol == "JP10Y":
        pub = pd.concat([parse_answer(SPEC[symbol], recorded("mof_jgbcme_all_tail.csv")), pub])
    pub = pub[pub["date"] <= until]
    px = [100.0 / (1 + (y + basis_bp / 100) / 100) ** 10 for y in pub["value"]]
    return pd.DataFrame({"symbol": symbol, "date": [_dt.date.fromisoformat(d) for d in pub["date"]], "open": px,
                         "high": px, "low": px, "close": px, "volume": 0})


def test_the_four_yields_continue_the_catalogue_and_the_others_say_why(tmp_path):
    f, _ = fresh_with(tmp_path, Recorder())
    flat = catalogue_rows("DE10Y")
    others = [flat.assign(symbol=s) for s in ("CH10Y", "AU10Y")]
    bonds = pd.concat([catalogue_rows(s) for s in SPEC] + others, ignore_index=True)
    out = f.extend(BONDS, bonds)
    last = out.groupby("symbol")["date"].max().astype(str)
    assert last["DE10Y"] == last["CA10Y"] == last["JP10Y"] == SESSION and last["GB10Y"] == "2026-12-02"
    assert {s for s, v in f.served.items() if v == "public"} == set(SPEC)
    assert "DE10Y" not in f.stale and "CA10Y" not in f.stale and "JP10Y" not in f.stale
    assert f.stale_info["GB10Y"]["cause"] == "lagged" and "Bank of England IUDMNZC" in f.stale["GB10Y"]
    for s in SPEC:
        done = f.public[s]
        assert done.status == "filled" and done.yield_gap_bp["median"] == pytest.approx(3.0, abs=0.05)
    assert f.public["DE10Y"].source == "Bundesbank" and f.public["JP10Y"].source == "MoF Japan"
    s = out[out["symbol"] == "DE10Y"].set_index(out.loc[out["symbol"] == "DE10Y", "date"].astype(str))["close"]
    k = f.public["DE10Y"].factor
    assert s[SESSION] == pytest.approx(k * 100 / (1 + 3.35 / 100) ** 10, rel=1e-12)   # Bundesbank, 2026-12-03
    assert f.stale_info["CH10Y"]["cause"] == "no_source" and "non-commercial" in f.stale["CH10Y"]
    assert f.stale_info["AU10Y"]["cause"] == "no_source" and "refuses automated access" in f.stale["AU10Y"]
    assert set(NO_PUBLIC_DAILY) == {(BONDS, "CH10Y"), (BONDS, "AU10Y")}
    summary = f.summary()
    assert summary["public"]["GB10Y"]["source"] == "Bank of England"


def vix_rows(levels: dict[str, float], until: str) -> pd.DataFrame:
    days = [d for d in levels if d <= until]
    return pd.DataFrame({"symbol": "VIX", "date": [_dt.date.fromisoformat(d) for d in days],
                         "close": [levels[d] for d in days], "volume": 0})


def ib_levels(levels: dict[str, float]) -> pd.DataFrame:
    rows = [{"date": d, "open": v, "high": v, "low": v, "close": v, "adj_close": v, "volume": 0.0}
            for d, v in sorted(levels.items())]
    return pd.DataFrame(rows)


def test_vix_refused_from_ib_is_continued_with_the_public_series(tmp_path):
    days = sessions("2026-09-01", SESSION)
    vix = price_path(days, 18.0, 3)
    ib = dict(vix)
    ib["2026-11-25"] = vix["2026-11-25"] * 0.947                       # IB merged two days: 5.6 % off
    cache = types.SimpleNamespace(bars=lambda kind, s: (ib_levels(ib), ""))
    fred = "observation_date,VIXCLS\n" + "".join(f"{d},{v}\n" for d, v in vix.items() if d < SESSION)
    get = Recorder(lambda url: fred if "fred.stlouisfed.org" in url else publisher(url))
    f, logs = fresh_with(tmp_path, get, ib=cache)
    out = f.extend(INDICES, vix_rows(vix, "2026-11-27"))
    assert f.splices["VIX"].status == "refused"                        # IB's levels: refused, as before
    assert f.served["VIX"] == "public" and f.public["VIX"].series == "VIXCLS"
    assert str(out["date"].max()) == "2026-12-02"                       # FRED: the next business day
    assert f.stale_info["VIX"]["cause"] == "lagged"                     # not "diverged": the signal moves on
    assert any("IB index levels refused" in m and "FRED VIXCLS" in m for m in logs)


def test_vix_falls_back_on_cboe_when_fred_cannot_be_read(tmp_path):
    cboe = parse_answer(CBOE, recorded("cboe_vix_tail.csv"))
    levels = dict(zip(cboe["date"], cboe["value"]))
    f, logs = fresh_with(tmp_path, Recorder())                          # FRED: 404
    out = f.extend(INDICES, vix_rows(levels, "2026-11-20"))
    assert f.served["VIX"] == "public" and f.public["VIX"].source == "Cboe"
    assert str(out["date"].max()) == SESSION and "VIX" not in f.stale
    assert f.public["VIX"].factor == pytest.approx(1.0) and f.public["VIX"].median_gap == pytest.approx(0.0)
    assert any("FRED VIXCLS not read" in m for m in logs)


def test_a_lagged_fred_vix_gives_way_to_a_more_recent_cboe_series(tmp_path):
    cboe = parse_answer(CBOE, recorded("cboe_vix_tail.csv"))
    levels = dict(zip(cboe["date"], cboe["value"]))
    fred = "observation_date,VIXCLS\n" + "".join(f"{d},{v}\n" for d, v in levels.items() if d < "2026-12-02")
    get = Recorder(lambda url: fred if "fred.stlouisfed.org" in url else publisher(url))
    f, logs = fresh_with(tmp_path, get)
    out = f.extend(INDICES, vix_rows(levels, "2026-11-20"))
    assert f.public["VIX"].source == "Cboe" and str(out["date"].max()) == SESSION and "VIX" not in f.stale
    assert any("Cboe VIX reaches 2026-12-03, FRED VIXCLS only 2026-12-01" in m for m in logs)
    assert sum("fred.stlouisfed.org" in u for u in get.urls) == 1 and sum("cboe.com" in u for u in get.urls) == 1
    # FRED up to date: Cboe is not asked
    fred = "observation_date,VIXCLS\n" + "".join(f"{d},{v}\n" for d, v in levels.items())
    get = Recorder(lambda url: fred if "fred.stlouisfed.org" in url else publisher(url))
    g, _ = fresh_with(tmp_path / "g", get)
    g.extend(INDICES, vix_rows(levels, "2026-11-20"))
    assert g.public["VIX"].source == "FRED" and not any("cboe.com" in u for u in get.urls)


def test_ib_refused_and_no_public_series_stays_diverged(tmp_path):
    days = sessions("2026-09-01", SESSION)
    vix = price_path(days, 18.0, 3)
    ib = dict(vix)
    ib["2026-11-25"] = vix["2026-11-25"] * 0.947
    cache = types.SimpleNamespace(bars=lambda kind, s: (ib_levels(ib), ""))
    f, _ = fresh_with(tmp_path, Recorder(lambda url: (_ for _ in ()).throw(OSError("down"))), ib=cache)
    f.extend(INDICES, vix_rows(vix, "2026-11-27"))
    assert f.stale_info["VIX"]["cause"] == "diverged" and "IB index levels refused" in f.stale["VIX"]


# -- the junction with the catalogue's last point ------------------------------------------------------
@pytest.mark.parametrize("symbol", sorted(CATALOGUE_LAST))
def test_the_catalogue_last_point_meets_the_public_series(symbol):
    """The catalogue's bar of 2026-10-30 against the public value of the same day, recorded:
    a few basis points of yield apart, far inside the 2 % price offset the splice accepts."""
    spec = SPEC[symbol]
    name = "mof_jgbcme_all_tail.csv" if symbol == "JP10Y" else None
    text = recorded(name) if name else publisher(source_urls(spec, "2026-08-01")[-1])
    pub = parse_answer(spec, text).set_index("date")["value"]
    catalogue_yield = spec.yield_of(CATALOGUE_LAST[symbol])
    gap_bp = (catalogue_yield - float(pub["2026-10-30"])) * 100
    price_gap = CATALOGUE_LAST[symbol] / spec.to_catalogue(float(pub["2026-10-30"])) - 1
    assert abs(gap_bp) < 10.0, f"{symbol}: {gap_bp:+.1f} bp"
    assert abs(price_gap) < spec.max_offset / 2


def test_splice_messages_name_the_publisher():
    rows = catalogue_rows("CA10Y")
    pub = parse_answer(SPEC["CA10Y"], recorded("boc_ca10y.csv"))
    far = pub.assign(value=pub["value"] + 1.0)                          # 100 bp away: another series
    _, done = splice_public(rows, far, SPEC["CA10Y"], SESSION)
    assert done.status == "refused" and "CA10Y and Bank of Canada BD.CDN.10YR.DQ.YLD disagree" in done.reason
