"""Public daily series for the signals the fresh-price top-up has no market source for.

Two catalogue datasets have no daily source in ``fresh.py``: ``Bonds-Daily-Price`` (bond
price indices, ``US10Y`` ...) and the indices without a tracking ETF (``VIX``). A strategy
that only *reads* them -- a yield differential, a volatility gate -- runs on a series frozen at
the dataset's last monthly refresh. Most of them have a public daily equivalent, published
without a key by a central bank, a finance ministry or the exchange:

=============  ===================================================  ==========================
catalogue      public daily series                                  conversion
=============  ===================================================  ==========================
``US10Y``      FRED ``DGS10`` (10-year constant maturity, %)        ``100 / (1 + y)^10``
``DE10Y``      Bundesbank ``BBSIS`` Svensson curve, 10 years (%)    ``100 / (1 + y)^10``
``CA10Y``      Bank of Canada Valet ``BD.CDN.10YR.DQ.YLD`` (%)      ``100 / (1 + y)^10``
``JP10Y``      Japan's Ministry of Finance, JGB constant maturity   ``100 / (1 + y)^10``
               ``10Y`` column (``jgbcme.csv``, ``jgbcme_all.csv``)
``GB10Y``      Bank of England IADB ``IUDMNZC`` (10-year nominal    ``100 / (1 + y)^10``
               zero coupon, %; continuously compounded, put in the
               formula as published: docs/live-paper.md)
``VIX``        FRED ``VIXCLS`` (close); if FRED cannot be read,     none: the same level
               Cboe's ``VIX_History.csv``
=============  ===================================================  ==========================

Two countries stay without a source, on purpose (``NO_PUBLIC_DAILY``, said in the stale
reason, cause ``no_source``):

* ``CH10Y``: the Swiss National Bank publishes the daily Confederation yields
  (``data.snb.ch``, cube ``rendeiduebd``), but its terms allow non-commercial use only. Not
  wired until that use is cleared;
* ``AU10Y``: the Reserve Bank of Australia's daily table F2 refuses automated access (HTTP
  403). Its terms are respected: no workaround. FRED and the OECD only have the monthly
  long-term rate, which cannot continue a daily series.

Terms of the sources wired here (the attribution goes with any copy of the values):
Bundesbank -- reuse of ESCB statistics free of charge, the source cited; Bank of Canada --
reuse permitted with "Source: Bank of Canada"; Ministry of Finance Japan -- Public Data
License 1.0 (compatible with CC BY 4.0); Bank of England -- UK Open Government Licence; FRED
-- the series' own owners; Cboe -- the index's owner (used here as a signal only, not
redistributed).

**Politeness.** Every request carries a declared ``User-Agent`` (``USER_AGENT``: the product,
its version and where it lives), two requests to the same host are at least
``MIN_INTERVAL`` seconds apart, an answer is cached per session (``CACHE/SESSION/public/``)
and asked again only when it does not reach the session and is older than
``REFRESH_SECONDS``. A host that refuses access (HTTP 401, 403, 451) is never asked again by
the process, and one that answers HTTP 429 is given up for the session (its ``Retry-After``
is said, not waited for): the caller is told and the next source is tried. Only a network
failure or a server error (5xx) is retried; an answer that cannot be read fails at once.

**The junction.** The public values are put in the catalogue's unit (a yield becomes the
dataset's price index), then chained on the dataset like the other fresh sources: the anchor
is the last common day before the dataset's last bar, the factor ``k`` is the *median* of the
ratio catalogue / public over the last ``check_days`` common days up to it (a median: one bad
day in either series does not move the junction), and the bars after the anchor are the
public values times ``k``. The check, on those days:

* ``offset`` = ``|k - 1|``: the two series must be the same series. Above ``max_offset``
  (0.5 % for an index level, 2 % for a 10-year price, about 20 basis points of yield) the
  splice is refused and the symbol stays stale, cause ``diverged``;
* ``median gap`` = the median of ``|ratio / k - 1|``: above ``tolerance`` (0.5 %) the splice
  is refused the same way;
* ``max gap``: the largest ``|ratio / k - 1|``. Above ``alert`` (2 %) the splice is kept --
  the median says the series agree -- but ``PublicSplice.alert`` is set with the days, and
  the run raises a ``public_series_gap`` alert: one of the two series has a bad day.

For a yield, the gap is also given in basis points of yield (``yield_gap_bp``, median and
largest, from the catalogue's price turned back into a yield): 1 bp of a 10-year yield is
about 0.095 % of its price.

**Timing.** FRED publishes a day's value the next business day, the Bank of England two to
three days later: at the evening run the last value is often a session or more behind. The
symbol is then still stale, cause ``lagged`` -- the signal is a day or two old instead of a
month.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import math
import os
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

import pandas as pd

URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}"
BUNDESBANK_URL = "https://api.statistiken.bundesbank.de/rest/data/{flow}/{key}?format=csv&lang=en&startPeriod={start}"
BOC_URL = "https://www.bankofcanada.ca/valet/observations/{series}/csv?start_date={start}"
BOE_URL = ("https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp?csv.x=yes"
           "&Datefrom={start}&Dateto=now&SeriesCodes={series}&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N")
MOF_URLS = ("https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/historical/jgbcme_all.csv",
            "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv")
CBOE_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{series}_History.csv"
PROJECT_URL = "https://github.com/paperswithbacktest/tradewind"

REFRESH_SECONDS = 3600.0         # a cached answer short of the session is asked again after this
MIN_INTERVAL = 2.0               # seconds between two requests to the same host
COVER_DAYS = 10                  # a cached series starting this close after the asked start covers it
CHECK_DAYS = 20                  # common days, up to the anchor, the junction is checked on
TOLERANCE = 0.005                # the median gap above which the splice is refused
ALERT = 0.02                     # the largest gap above which the run raises an alert
HISTORY_DAYS = 120               # calendar days of the public series asked before the dataset's end
REFUSED_HTTP = (401, 403, 451)   # access refused: not asked again


def user_agent() -> str:
    """The declared ``User-Agent``: the product, its version, where it lives and what it does."""
    from ... import __version__

    return f"tradewind/{__version__} (+{PROJECT_URL}; daily public series, one request per series per session)"


#: the publishers, by source key: their name in messages and reports
SOURCE_LABELS = {"fred": "FRED", "bundesbank": "Bundesbank", "boc": "Bank of Canada",
                 "mof": "MoF Japan", "boe": "Bank of England", "cboe": "Cboe"}


@dataclass(frozen=True)
class PublicSeries:
    """A catalogue symbol and its public daily equivalent. ``unit``: ``level`` (the same
    number) or ``yield`` (a yield in percent, turned into ``100 / (1 + y)^tenor``).
    ``source``: the publisher (``SOURCE_LABELS``); ``series``: its id there."""

    dataset: str
    symbol: str
    series: str
    unit: str = "level"
    tenor: float = 0.0
    max_offset: float = 0.005
    source: str = "fred"

    @property
    def label(self) -> str:
        """``FRED DGS10``, ``Bundesbank BBSIS/...``: how messages name the series."""
        return f"{SOURCE_LABELS.get(self.source, self.source)} {self.series}"

    def to_catalogue(self, value: float) -> float:
        if self.unit == "yield":
            return 100.0 / (1.0 + value / 100.0) ** self.tenor
        return value

    def yield_of(self, price: float) -> float:
        """A catalogue price back into a yield in percent (``yield`` only)."""
        return ((100.0 / price) ** (1.0 / self.tenor) - 1.0) * 100.0


_BONDS, _INDICES = "Bonds-Daily-Price", "Indices-Daily-Price"
#: the public daily series, by (dataset, symbol): the first one asked
PUBLIC_SERIES = {
    (_BONDS, "US10Y"): PublicSeries(_BONDS, "US10Y", "DGS10", "yield", 10.0, 0.02),
    (_BONDS, "DE10Y"): PublicSeries(_BONDS, "DE10Y", "BBSIS/D.I.ZST.ZI.EUR.S1311.B.A604.R10XX.R.A.A._Z._Z.A",
                                    "yield", 10.0, 0.02, "bundesbank"),
    (_BONDS, "CA10Y"): PublicSeries(_BONDS, "CA10Y", "BD.CDN.10YR.DQ.YLD", "yield", 10.0, 0.02, "boc"),
    (_BONDS, "JP10Y"): PublicSeries(_BONDS, "JP10Y", "10Y", "yield", 10.0, 0.02, "mof"),
    (_BONDS, "GB10Y"): PublicSeries(_BONDS, "GB10Y", "IUDMNZC", "yield", 10.0, 0.02, "boe"),
    (_INDICES, "VIX"): PublicSeries(_INDICES, "VIX", "VIXCLS", "level", 0.0, 0.005),
}
#: the series asked when the first one cannot be read or has nothing newer, in order
PUBLIC_FALLBACKS = {
    (_INDICES, "VIX"): (PublicSeries(_INDICES, "VIX", "VIX", "level", 0.0, 0.005, "cboe"),),
}
#: catalogue series checked for a public daily equivalent and left without one (said in the stale reason)
NO_PUBLIC_DAILY = {
    (_BONDS, "CH10Y"): ("the Swiss National Bank's daily series (data.snb.ch, rendeiduebd) is licensed for "
                        "non-commercial use only: not wired"),
    (_BONDS, "AU10Y"): ("the Reserve Bank of Australia's daily table F2 refuses automated access, and FRED and "
                        "the OECD have only a monthly series"),
}


def public_series(dataset: str, symbol: str) -> PublicSeries | None:
    return PUBLIC_SERIES.get((dataset, symbol))


def public_alternatives(dataset: str, symbol: str) -> list[PublicSeries]:
    """Every public series of a symbol, in the order they are asked."""
    first = PUBLIC_SERIES.get((dataset, symbol))
    return ([first] if first else []) + list(PUBLIC_FALLBACKS.get((dataset, symbol), ()))


# -- the answers ---------------------------------------------------------------------------------
def _frame(rows: list[tuple[str, float]], what: str) -> pd.DataFrame:
    if not rows:
        raise ValueError(f"not a {what} answer (no dated value)")
    frame = pd.DataFrame(rows, columns=["date", "value"])
    return frame.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


def _number(text: str) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _iso(text: str) -> bool:
    try:
        _dt.date.fromisoformat(text[:10])
    except ValueError:
        return False
    return len(text) >= 10


def parse_csv(text: str) -> pd.DataFrame:
    """``date, value`` (ISO dates, oldest first) from a ``fredgraph.csv`` answer (the layout
    of the cache too); missing values (``.`` or empty) are dropped."""
    rows = []
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = next(reader, None)
    if not header or len(header) < 2 or not str(header[0]).lower().startswith(("observation_date", "date")):
        raise ValueError("not a FRED csv answer")
    for rec in reader:
        if len(rec) < 2:
            continue
        v = _number(rec[1])
        if v is not None:
            rows.append((rec[0][:10], v))
    frame = pd.DataFrame(rows, columns=["date", "value"])
    return frame.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


def parse_bundesbank(text: str, series: str = "") -> pd.DataFrame:
    """The Bundesbank's ``format=csv``: a few metadata lines, then ``date,value,flag``
    (``.`` with a flag on the days without a value)."""
    if series and series.replace("/", ".") not in text:
        raise ValueError(f"not a Bundesbank answer for {series}")
    rows = []
    for rec in csv.reader(io.StringIO(text.lstrip("﻿"))):
        if len(rec) >= 2 and _iso(rec[0]):
            v = _number(rec[1])
            if v is not None:
                rows.append((rec[0][:10], v))
    return _frame(rows, "Bundesbank")


def parse_boc(text: str, series: str) -> pd.DataFrame:
    """Bank of Canada Valet's ``/csv``: terms, series, then ``"OBSERVATIONS"`` and
    ``"date","SERIES"`` rows."""
    rows, inside, col = [], False, 1
    for rec in csv.reader(io.StringIO(text.lstrip("﻿"))):
        if not rec:
            continue
        if rec[0] == "date" and series in rec:
            inside, col = True, rec.index(series)
            continue
        if inside and _iso(rec[0]) and len(rec) > col:
            v = _number(rec[col])
            if v is not None:
                rows.append((rec[0][:10], v))
    return _frame(rows, f"Bank of Canada {series}")


def parse_boe(text: str, series: str) -> pd.DataFrame:
    """The Bank of England's IADB csv (``CSVF=TN``): ``DATE,CODE...`` then ``02 Dec 2026,...``."""
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = next(reader, None) or []
    if not header or header[0].strip().upper() != "DATE" or series not in header:
        raise ValueError(f"not a Bank of England answer for {series}")
    col, rows = header.index(series), []
    for rec in reader:
        if len(rec) <= col:
            continue
        try:
            day = _dt.datetime.strptime(rec[0].strip(), "%d %b %Y").date().isoformat()
        except ValueError:
            continue
        v = _number(rec[col])
        if v is not None:
            rows.append((day, v))
    return _frame(rows, f"Bank of England {series}")


def parse_mof(text: str, series: str) -> pd.DataFrame:
    """Japan's Ministry of Finance csv: a title line, ``Date,1Y,...,10Y,...`` then
    ``2026/12/3,...`` (``-`` for no value)."""
    rows, col = [], None
    for rec in csv.reader(io.StringIO(text.lstrip("﻿"))):
        if not rec:
            continue
        if rec[0].strip() == "Date" and series in rec:
            col = rec.index(series)
            continue
        if col is None or len(rec) <= col:
            continue
        parts = rec[0].strip().split("/")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            continue
        v = _number(rec[col])
        if v is not None:
            rows.append((f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}", v))
    return _frame(rows, f"MoF Japan {series}")


def parse_cboe(text: str, series: str = "") -> pd.DataFrame:
    """Cboe's ``*_History.csv``: ``DATE,OPEN,HIGH,LOW,CLOSE`` with ``MM/DD/YYYY`` dates; the close."""
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = [h.strip().upper() for h in (next(reader, None) or [])]
    if not header or header[0] != "DATE" or "CLOSE" not in header:
        raise ValueError("not a Cboe history answer")
    col, rows = header.index("CLOSE"), []
    for rec in reader:
        if len(rec) <= col:
            continue
        try:
            day = _dt.datetime.strptime(rec[0].strip(), "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        v = _number(rec[col])
        if v is not None:
            rows.append((day, v))
    return _frame(rows, "Cboe")


def source_urls(spec: PublicSeries, start: str) -> list[str]:
    """The request(s) of one series from ``start`` (ISO date); their answers are joined."""
    if spec.source == "fred":
        return [URL.format(series=spec.series, start=start)]
    if spec.source == "bundesbank":
        flow, key = spec.series.split("/", 1)
        return [BUNDESBANK_URL.format(flow=flow, key=key, start=start)]
    if spec.source == "boc":
        return [BOC_URL.format(series=spec.series, start=start)]
    if spec.source == "boe":
        day = _dt.date.fromisoformat(start).strftime("%d/%b/%Y")
        return [BOE_URL.format(series=spec.series, start=day)]
    if spec.source == "mof":
        # the history file ends with the previous month; the current month is a file of its own
        return list(MOF_URLS)
    if spec.source == "cboe":
        return [CBOE_URL.format(series=urllib.parse.quote(spec.series))]
    raise ValueError(f"unknown public source {spec.source!r}")


PARSERS: dict[str, Callable[[str, str], pd.DataFrame]] = {
    "fred": lambda text, series: parse_csv(text),
    "bundesbank": parse_bundesbank,
    "boc": parse_boc,
    "boe": parse_boe,
    "mof": parse_mof,
    "cboe": parse_cboe,
}


def parse_answer(spec: PublicSeries, text: str) -> pd.DataFrame:
    """``date, value`` from one answer of ``spec``'s publisher."""
    return PARSERS[spec.source](text, spec.series)


def _http_get(url: str, timeout: float = 30.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent(), "Accept": "text/csv, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8-sig", errors="replace")


class AccessRefused(RuntimeError):
    """The server refused access (HTTP 401, 403, 451): the host is not asked again by the
    process, and the refusal is never worked around."""


class Throttled(RuntimeError):
    """The server asked to slow down (HTTP 429): the host is not asked again by the process
    (a run is one session), whatever its ``Retry-After``."""


#: when each host was last asked (monotonic seconds), shared by every client of the process
_LAST_REQUEST: dict[str, float] = {}
#: hosts that refused access, and why: never asked again by the process
_REFUSED_HOSTS: dict[str, str] = {}
#: hosts that answered HTTP 429, and their Retry-After: not asked again by the process
_THROTTLED_HOSTS: dict[str, str] = {}


class PublicClient:
    """Daily public series with a per-session disk cache. ``get``: ``url -> text`` (tests pass
    a fake one); ``wall``: the clock the cache's age is read on; ``monotonic``: the clock the
    spacing of requests to a host is read on."""

    def __init__(self, cache_dir: str, session: str, *, get: Callable[[str], str] | None = None,
                 wall: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic, log=print, retries: int = 2,
                 min_interval: float = MIN_INTERVAL):
        self.dir = os.path.join(os.path.expanduser(cache_dir), session, "public")
        self.session = session
        self.get = get or _http_get
        self.wall = wall
        self.monotonic = monotonic
        self.log = log
        self.retries = retries
        self.sleep = sleep
        self.min_interval = min_interval
        self.calls = 0

    def _path(self, spec: PublicSeries) -> str:
        if spec.source == "fred":
            return os.path.join(self.dir, f"{spec.series}.csv")
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in spec.series)
        return os.path.join(self.dir, f"{spec.source}-{safe}.csv")

    def _cached(self, path: str, start: str) -> pd.DataFrame | None:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            frame = parse_csv(fh.read())
        fresh = self.wall() - os.path.getmtime(path) < REFRESH_SECONDS
        reach = (_dt.date.fromisoformat(start) + _dt.timedelta(days=COVER_DAYS)).isoformat()
        covers = not frame.empty and frame["date"].iloc[0] <= reach   # a weekend or a holiday at the start
        if covers and (fresh or frame["date"].iloc[-1] >= self.session):
            return frame
        return None

    def _polite_get(self, url: str) -> str:
        host = urllib.parse.urlsplit(url).netloc
        if host in _REFUSED_HOSTS:
            raise AccessRefused(f"{host}: {_REFUSED_HOSTS[host]}; not asked again in this process")
        if host in _THROTTLED_HOSTS:
            raise Throttled(f"{host}: {_THROTTLED_HOSTS[host]}; not asked again in this process")
        last = _LAST_REQUEST.get(host)
        if last is not None:
            wait = last + self.min_interval - self.monotonic()
            if wait > 0:
                self.sleep(wait)
        try:
            self.calls += 1
            return self.get(url)
        except urllib.error.HTTPError as exc:
            if exc.code in REFUSED_HTTP:
                _REFUSED_HOSTS[host] = f"access refused (HTTP {exc.code})"
                raise AccessRefused(f"{host}: access refused (HTTP {exc.code}), not asked again") from exc
            if exc.code == 429:
                after = (exc.headers or {}).get("Retry-After") if exc.headers is not None else None
                _THROTTLED_HOSTS[host] = "too many requests (HTTP 429" + (f", Retry-After {after}" if after else "") + ")"
                raise Throttled(f"{host}: {_THROTTLED_HOSTS[host]}, given up for the session") from exc
            raise
        finally:
            _LAST_REQUEST[host] = self.monotonic()

    def _fetch(self, url: str, spec: PublicSeries) -> pd.DataFrame:
        """One answer, read. Retried only on a network failure or a server error (5xx);
        a refusal, a throttling, another HTTP error or an answer that cannot be read is a
        failure at once."""
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                text = self._polite_get(url)
            except (AccessRefused, Throttled):
                raise
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    raise RuntimeError(f"{spec.label} not read: HTTP {exc.code}") from exc
                last = exc
            except Exception as exc:  # noqa: BLE001 - a network failure: retried, then said
                last = exc
            else:
                try:
                    return parse_answer(spec, text)
                except ValueError as exc:
                    raise RuntimeError(f"{spec.label} not read: the answer cannot be read ({exc})") from exc
            if attempt < self.retries:
                self.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"{spec.label} not read: {type(last).__name__}: {last}")

    def read(self, spec: PublicSeries, start: str) -> pd.DataFrame:
        """``spec``'s values from ``start`` on (``date, value``), from the session's cache when
        it covers them, else from the publisher (every request of the series, joined)."""
        path = self._path(spec)
        frame = self._cached(path, start)
        if frame is not None:
            return frame
        parts = [self._fetch(url, spec) for url in source_urls(spec, start)]
        frame = pd.concat(parts, ignore_index=True)
        frame = frame[frame["date"] >= start] if spec.source in ("mof", "cboe") else frame   # whole histories
        frame = frame.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
        if frame.empty:
            raise RuntimeError(f"{spec.label} not read: no value since {start}")
        os.makedirs(self.dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(f"observation_date,{spec.series}\n")
            fh.writelines(f"{d},{v!r}\n" for d, v in zip(frame["date"], frame["value"]))
        os.replace(tmp, path)
        return frame

    def daily(self, series: str, start: str) -> pd.DataFrame:
        """A FRED series by id (the client's first use, kept)."""
        return self.read(PublicSeries("", "", series), start)


#: the earlier name of the client, when FRED was its only source
FredClient = PublicClient


@dataclass
class PublicSplice:
    symbol: str
    series: str
    source: str = ""                # the publisher (SOURCE_LABELS)
    status: str = "current"         # "filled", "refused", "current"
    last_before: str = ""
    last_after: str = ""
    bars: int = 0
    anchor: str = ""
    factor: float = math.nan        # median of catalogue / public on the checked days
    offset: float = math.nan        # |factor - 1|
    median_gap: float = math.nan    # median of |ratio / factor - 1|
    max_gap: float = math.nan       # largest of |ratio / factor - 1|
    checked_days: int = 0
    yield_gap_bp: dict = field(default_factory=dict)   # yield only: {median, max} in basis points
    alert: str = ""                 # set when the largest gap is above the alert threshold
    reason: str = ""


def splice_public(rows: pd.DataFrame, public: pd.DataFrame, spec: PublicSeries, session: str, *,
                  check_days: int = CHECK_DAYS, tolerance: float = TOLERANCE,
                  alert: float = ALERT) -> tuple[pd.DataFrame, PublicSplice]:
    """One catalogue symbol's rows continued with a public series (``date, value``) -- the
    module's doc. Returns the new rows and what was done."""
    rows = rows.copy()
    rows = rows.assign(_iso=rows["date"].map(lambda d: str(d)[:10])).sort_values("_iso")
    level_col = "adj_close" if "adj_close" in rows.columns else "close"
    last_before = str(rows["_iso"].iloc[-1])
    out = PublicSplice(spec.symbol, spec.series, SOURCE_LABELS.get(spec.source, spec.source),
                       last_before=last_before, last_after=last_before)
    pub = public[public["date"] <= session].copy()
    pub["level"] = [spec.to_catalogue(v) for v in pub["value"]]
    pub = pub[pub["level"] > 0]
    if pub.empty or pub["date"].iloc[-1] <= last_before:
        return rows.drop(columns="_iso"), out
    level = rows.set_index("_iso")[level_col]
    level = level[~level.index.duplicated(keep="last")]
    pub = pub.set_index("date")
    common = [d for d in pub.index if d in level.index and level[d] > 0]
    if not common:
        out.status, out.reason = "refused", f"no common day with {spec.label}"
        return rows.drop(columns="_iso"), out
    before_last = [d for d in common if d < last_before]
    anchor = before_last[-1] if before_last else common[-1]
    days = [d for d in common if d <= anchor][-check_days:]
    ratios = {d: float(level[d] / pub.loc[d, "level"]) for d in days}
    k = statistics.median(ratios.values())
    gaps = {d: abs(r / k - 1.0) for d, r in ratios.items()}
    out.anchor, out.factor, out.offset, out.checked_days = anchor, k, abs(k - 1.0), len(days)
    out.median_gap, out.max_gap = statistics.median(gaps.values()), max(gaps.values())
    if spec.unit == "yield":
        bp = [abs(spec.yield_of(float(level[d])) - float(pub.loc[d, "value"])) * 100.0 for d in days]
        out.yield_gap_bp = {"median": statistics.median(bp), "max": max(bp)}
    if out.offset > spec.max_offset or out.median_gap > tolerance:
        out.status = "refused"
        out.reason = (f"{spec.symbol} and {spec.label} disagree over {len(days)} common days: factor "
                      f"{k:.6f} (offset {out.offset:.2%}, at most {spec.max_offset:.2%}), median gap "
                      f"{out.median_gap:.2%} (at most {tolerance:.2%})")
        return rows.drop(columns="_iso"), out
    if out.max_gap > alert:
        bad = sorted((d for d, g in gaps.items() if g > alert), reverse=True)
        out.alert = (f"{spec.symbol} against {spec.label}: gap up to {out.max_gap:.1%} on "
                     + ", ".join(f"{d} ({gaps[d]:.1%})" for d in bad[:5])
                     + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
                     + f" (median {out.median_gap:.2%} over {len(days)} days: spliced)")
    new = pub[pub.index > anchor]
    template = rows.iloc[-1]
    records = []
    for day, bar in new.iterrows():
        rec = {}
        for col in rows.columns:
            if col == "_iso":
                continue
            v = template[col]
            rec[col] = math.nan if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        value = float(bar["level"]) * k
        for col in ("open", "high", "low", "close", "adj_close"):
            if col in rows.columns:
                rec[col] = value                      # a close-only series: one value per day
        if "volume" in rows.columns:
            rec["volume"] = 0.0
        rec["symbol"] = template["symbol"]
        rec["date"] = _like(str(day), template["date"])
        records.append(rec)
    kept = rows[rows["_iso"] <= anchor].drop(columns="_iso")
    added = pd.DataFrame(records, columns=kept.columns)
    for col in ("open", "high", "low", "close", "adj_close", "volume"):
        if col not in added:
            continue
        added[col] = pd.to_numeric(added[col], errors="coerce")
        if pd.api.types.is_integer_dtype(kept[col]):
            added[col] = added[col].fillna(0).round().astype(kept[col].dtype)
    joined = pd.concat([kept, added], ignore_index=True)
    out.status, out.bars, out.last_after = "filled", len(added), str(new.index[-1])
    return joined, out


def _like(value, template):
    from .fresh import _like as like

    return like(value, template)


__all__ = ["ALERT", "CHECK_DAYS", "NO_PUBLIC_DAILY", "PUBLIC_FALLBACKS", "PUBLIC_SERIES", "SOURCE_LABELS", "TOLERANCE",
           "AccessRefused", "FredClient", "PublicClient", "PublicSeries", "PublicSplice", "Throttled", "parse_answer",
           "parse_csv", "public_alternatives", "public_series", "source_urls", "splice_public", "user_agent"]
