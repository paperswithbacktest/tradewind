"""Fresh closes for the daily run: the PWB price datasets completed up to the last close.

The PWB daily price datasets are refreshed once a month, and the runner refuses to propose on
data more than a few days old. With ``--fresh-prices`` each strategy's price loads are
completed, in its own process, with the bars of the listed sources after the dataset's last
day -- for the symbols the strategies ask for, nothing else: IB's bars collected by the run
(``ibkr``, ``ib_prices.py``), Kraken's public data for crypto (``kraken``), then the one
external daily-bars source listed, if any (a separate package, ``sources.py``: Tradewind
ships none).

How a series is continued (the rule of the data pipeline's vendor tail):

* the bars are the source's recent daily bars with an adjusted close for stocks and ETFs, the
  daily rates for currency pairs, the daily closes in USD for crypto. Commodities have no
  source here; a bond or an index has one only through IB's own index levels, a public daily
  series of the same quantity (``public_prices.py``: ``US10Y`` from FRED's ``DGS10``,
  ``DE10Y``, ``CA10Y``, ``JP10Y``, ``GB10Y`` from their central bank or finance ministry,
  ``VIX`` from ``VIXCLS``; off with ``fresh_public_series: false``) or its *proxy* ETF
  (below). When IB's own index levels are refused, the public series is still tried before
  the symbol is left stale;
* the chain factor ``k`` is the ratio of the two adjusted closes on the *anchor*, the last
  common day before the dataset's last bar (that bar may be a partial one: the monthly source
  is sometimes downloaded during the session). The dataset's history up to the anchor is
  divided by ``k``, as a whole: its returns are kept, and a dividend or a split between the
  two cut-offs is chained the way an adjusted series takes a new event -- nothing is
  "un-adjusted" at the junction. The bars after the anchor are the source's own, so the last
  close is the price the account trades at (a split since the dataset's cut-off would
  otherwise size every order in pre-split shares);
* the check: ``k`` must agree to the tolerance of the symbol's kind (``DEFAULT_TOLERANCE``:
  0.5 % for stocks, ETFs, crypto and the major currencies, 1.5 % for the other currencies,
  whose two sources fix at different hours; ``fresh_price_tolerance`` in the meta-portfolio
  changes it, by kind or by symbol) on the anchor and the common days before it. When it does
  not, the two sources do not quote the same series (a reused ticker, a split one of them
  missed) and the symbol is refused;
* the dataset's last bar and everything after the anchor are replaced by the source's bars;
  bars after the last completed US session are never taken.

**Indices through a proxy ETF.** ``Indices-Daily-Price`` has no daily source, but an index
with a proxy (``proxies``: by default the ETF substitutes of the meta-portfolio, ``SPX`` ->
``SPY``, ``VIX`` -> ``VIXY``) is continued with the ETF's adjusted returns chained on the
index's own level at the anchor (``chain_proxy``): the history keeps its levels, the new bars
are ``level(anchor) x ETF(day) / ETF(anchor)``. An ETF that *tracks* its index
(``TRACKING_PROXIES``: SPY, IVV, VOO for SPX, QQQ for NDX, IWM for RUT, DIA for the Dow) is
checked like a splice (tolerance ``index``, 1 %: the ETF's returns carry its dividends). An
ETF that does not -- VIXY holds VIX futures, its level and its returns are not the VIX's
(roughly half its daily moves, and the roll's decay) -- is chained only for the indices listed
in ``approximate`` (``fresh_index_proxy_approximate``), unchecked; otherwise the index stays
stale with that reason: a strategy that reads the VIX's *level* (a 15 / 30 / 50 gate) would
be fed a level that drifts away from it.

A symbol is *live* when its last bar is within ``LIVE_WINDOW_DAYS`` of the session asked for
(older: a delisted name, left as it is). A live symbol that still ends before the market's
last close after the top-up is *stale*, with a cause (``CAUSES``): delisted or listed anew
according to the source's listing (``DailySource.listing``, read once a session, only when a
stock is stale), the two sources disagree, the source does not know it or has no recent bar
(a silent source), no source for the dataset. With ``strict`` (the meta-portfolio's
``stale_symbol_policy: block``) the strategy is stopped (``StalePrices``) and the run proposes
nothing; otherwise its rows are left as they are (the strategy runs on them, the symbol's
price frozen at its last bar) and the run decides what to do with the symbol
(``runner.py``).
"""


from __future__ import annotations

import datetime as _dt
import math
import numbers
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

import pandas as pd

from .sources import DailySource, FetchError, external, resolve

TOLERANCE = 0.005           # the chain factor must agree to this on the common days (stocks)
CHECK_DAYS = 5              # common days, up to the anchor, the factor is checked on
LIVE_WINDOW_DAYS = 45       # a series ending earlier than this before the session is not live
CLOSE_TIME = _dt.time(16, 30)   # New York: a session's daily bar is taken after this time

KIND = {
    "Stocks-Daily-Price": "equity",
    "ETFs-Daily-Price": "equity",
    "Forex-Daily-Price": "fx",
    "Cryptocurrencies-Daily-Price": "crypto",
}
INDEX_REPO = "Indices-Daily-Price"
NOT_COVERED = (INDEX_REPO, "Commodities-Daily-Price", "Bonds-Daily-Price")
PRICE_REPOS = tuple(KIND) + NOT_COVERED

#: the largest move of the chain factor accepted on the checked days, by kind (``fx``: the
#: major currencies, ``fx_minor``: the others; ``index``: an index against its tracking ETF)
DEFAULT_TOLERANCE = {"equity": TOLERANCE, "fx": TOLERANCE, "fx_minor": 0.015, "crypto": TOLERANCE, "index": 0.01}
#: the currencies whose pair against USD counts as major for the tolerance
FX_MAJORS = frozenset({"EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "NOK", "SEK", "DKK"})
#: ETFs that track their index: chained and checked; any other proxy is an approximation
TRACKING_PROXIES = {"SPX": ("SPY", "IVV", "VOO", "SPLG"), "NDX": ("QQQ", "QQQM"), "RUT": ("IWM",),
                    "DJI": ("DIA",), "INDU": ("DIA",)}
#: why a symbol stays stale (``FreshPrices.causes``)
CAUSES = {
    "delisted": "delisted (the source's listing)",
    "relisted": "the ticker was listed anew (the source's listing): another security",
    "diverged": "the two sources disagree",
    "unknown": "unknown to the daily-bars source",
    "silent": "the daily-bars source has no bar after it either (a silent source: halted, renamed?)",
    "no_source": "no fresh source for this dataset",
    "fetch_error": "the daily-bars source could not be read",
    "lagged": "the public daily source publishes a day's value a business day or more later (public_prices.py)",
}


def tolerance_for(kind: str, symbol: str, table: dict | None = None) -> float:
    """The tolerance of ``symbol``: the table's entry for the symbol, else for its kind
    (``fx`` split into the major currencies and ``fx_minor``), else the default."""
    t = dict(DEFAULT_TOLERANCE)
    t.update(table or {})
    if symbol in t:
        return float(t[symbol])
    if kind == "fx":
        cur = symbol[:3] if symbol[3:] == "USD" else symbol[3:]
        return float(t["fx"] if cur in FX_MAJORS else t["fx_minor"])
    return float(t.get(kind, TOLERANCE))


class StalePrices(RuntimeError):
    """Live symbols still behind the market's last close after the top-up."""


def last_close_session(now: _dt.datetime | None = None) -> str:
    """The last weekday session whose close has passed in New York (holidays: the data's
    business, see ``FreshPrices.market_close``)."""
    try:
        from zoneinfo import ZoneInfo

        ny = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 - no tz database: UTC-5 is close enough for a cut-off
        ny = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone(_dt.timedelta(hours=-5)))
    day = ny.date()
    if ny.time() < CLOSE_TIME:
        day -= _dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= _dt.timedelta(days=1)
    return day.isoformat()


# --------------------------------------------------------------------------------------------- #
# The splice                                                                                    #
# --------------------------------------------------------------------------------------------- #
@dataclass
class Splice:
    symbol: str
    status: str                     # "filled", "refused", "unknown", "current"
    last_before: str = ""
    last_after: str = ""
    bars: int = 0
    anchor: str = ""
    factor: float = math.nan        # PWB adjusted close / the source's adjusted close on the anchor
    spread: float = math.nan        # largest relative gap of the factor on the checked common days
    last_bar_gap: float = math.nan  # the dataset's last bar against the source's, once chained
    reason: str = ""
    source: str = ""                # an index: the proxy ETF whose returns continue it
    approximate: bool = False       # an index chained on a proxy that does not track it (unchecked)


def _like(value, template):
    """``value`` (an ISO date) in the type of the frame's date column."""
    if isinstance(template, pd.Timestamp):
        return pd.Timestamp(value)
    if isinstance(template, _dt.datetime):
        return _dt.datetime.fromisoformat(value)
    if isinstance(template, _dt.date):
        return _dt.date.fromisoformat(value)
    return value


def splice(rows: pd.DataFrame, fresh: pd.DataFrame, session: str, *, tolerance: float = TOLERANCE,
           check_days: int = CHECK_DAYS) -> tuple[pd.DataFrame, Splice]:
    """One symbol's dataset rows continued with ``fresh`` (a source's bars, ``DailySource.daily``).

    ``rows`` is adjusted (``close`` is the adjusted close) unless it has an ``adj_close``
    column (a load with ``adjust=False``). Returns the new rows and what was done.
    """
    symbol = str(rows["symbol"].iloc[0])
    rows = rows.copy()
    iso = rows["date"].map(lambda d: str(d)[:10])
    rows = rows.assign(_iso=iso).sort_values("_iso")
    level_col = "adj_close" if "adj_close" in rows.columns else "close"
    last_before = str(rows["_iso"].iloc[-1])
    out = Splice(symbol, "current", last_before=last_before, last_after=last_before)
    fresh = fresh[fresh["date"] <= session]
    fresh = fresh[(fresh["adj_close"] > 0) & (fresh["close"] > 0)]
    if fresh.empty or fresh["date"].iloc[-1] <= last_before:
        return rows.drop(columns="_iso"), out
    pwb_level = rows.set_index("_iso")[level_col]
    pwb_level = pwb_level[~pwb_level.index.duplicated(keep="last")]
    bars = fresh.set_index("date")
    common = [d for d in bars.index if d in pwb_level.index and pwb_level[d] > 0]
    if not common:
        out.status, out.reason = "refused", "no common day with the dataset"
        return rows.drop(columns="_iso"), out
    before_last = [d for d in common if d < last_before]
    anchor = before_last[-1] if before_last else common[-1]
    checked = [d for d in common if d <= anchor][-check_days:]
    factors = [float(pwb_level[d] / bars.loc[d, "adj_close"]) for d in checked]
    k = factors[-1]
    out.anchor, out.factor = anchor, k
    out.spread = max(abs(f / k - 1.0) for f in factors)
    if last_before in bars.index and last_before != anchor:
        out.last_bar_gap = float(pwb_level[last_before] / (k * bars.loc[last_before, "adj_close"]) - 1.0)
    if out.spread > tolerance:
        out.status = "refused"
        out.reason = (f"the two sources disagree: chain factor {k:.6f} moves by {out.spread:.2%} "
                      f"over {len(checked)} common days (tolerance {tolerance:.2%})")
        return rows.drop(columns="_iso"), out
    new = bars[bars.index > anchor]
    template = rows.iloc[-1]
    adjusted = level_col == "close"
    records = []
    for day, bar in new.iterrows():
        rec = {}
        for col in rows.columns:
            if col == "_iso":
                continue
            v = template[col]
            rec[col] = math.nan if isinstance(v, numbers.Number) and not isinstance(v, bool) else v
        ratio = bar["adj_close"] / bar["close"]
        scale = ratio if adjusted else 1.0
        for col in ("open", "high", "low", "close"):
            if col in rows.columns:
                rec[col] = float(bar[col]) * scale
        if not adjusted:
            rec["adj_close"] = float(bar["adj_close"])
        if "volume" in rows.columns:
            rec["volume"] = float(bar["volume"])
        rec["symbol"] = template["symbol"]
        rec["date"] = _like(str(day), template["date"])
        records.append(rec)
    kept = rows[rows["_iso"] <= anchor].drop(columns="_iso")
    for col in (("open", "high", "low", "close") if adjusted else ("adj_close",)):
        if col in kept.columns:
            kept[col] = kept[col] / k            # the history onto the source's adjustment
    added = pd.DataFrame(records, columns=kept.columns)
    for col in ("open", "high", "low", "close", "adj_close", "volume"):
        if col not in added:
            continue
        added[col] = pd.to_numeric(added[col], errors="coerce")
        if pd.api.types.is_integer_dtype(kept[col]):       # an integer volume stays one (FX: 0)
            added[col] = added[col].fillna(0).round().astype(kept[col].dtype)
    joined = pd.concat([kept, added], ignore_index=True)
    out.status, out.bars, out.last_after = "filled", len(added), str(new.index[-1])
    return joined, out


def chain_proxy(rows: pd.DataFrame, proxy: pd.DataFrame, session: str, *, proxy_symbol: str,
                tolerance: float = DEFAULT_TOLERANCE["index"], check_days: int = CHECK_DAYS,
                checked: bool = True) -> tuple[pd.DataFrame, Splice]:
    """An index's dataset rows continued with ``proxy``'s returns (an ETF's daily bars,
    ``DailySource.daily``), chained on the index's level at the anchor.

    The anchor is chosen as in ``splice`` (the last common day before the index's last bar);
    the history up to it keeps its levels, every later bar is the ETF's bar times
    ``level(anchor) / ETF adjusted close(anchor)`` (open, high and low scaled like the close).
    ``checked``: the ratio must not move by more than ``tolerance`` over the checked common
    days (an ETF that tracks the index); unchecked, the bars are an approximation
    (``Splice.approximate``)."""
    symbol = str(rows["symbol"].iloc[0])
    rows = rows.copy()
    rows = rows.assign(_iso=rows["date"].map(lambda d: str(d)[:10])).sort_values("_iso")
    level_col = "adj_close" if "adj_close" in rows.columns else "close"
    last_before = str(rows["_iso"].iloc[-1])
    out = Splice(symbol, "current", last_before=last_before, last_after=last_before, source=proxy_symbol,
                 approximate=not checked)
    proxy = proxy[proxy["date"] <= session]
    proxy = proxy[(proxy["adj_close"] > 0) & (proxy["close"] > 0)]
    if proxy.empty or proxy["date"].iloc[-1] <= last_before:
        return rows.drop(columns="_iso"), out
    level = rows.set_index("_iso")[level_col]
    level = level[~level.index.duplicated(keep="last")]
    bars = proxy.set_index("date")
    common = [d for d in bars.index if d in level.index and level[d] > 0]
    if not common:
        out.status, out.reason = "refused", f"no common day with {proxy_symbol}"
        return rows.drop(columns="_iso"), out
    before_last = [d for d in common if d < last_before]
    anchor = before_last[-1] if before_last else common[-1]
    days = [d for d in common if d <= anchor][-check_days:]
    ratios = [float(level[d] / bars.loc[d, "adj_close"]) for d in days]
    k = ratios[-1]
    out.anchor, out.factor = anchor, k
    out.spread = max(abs(r / k - 1.0) for r in ratios)
    if checked and out.spread > tolerance:
        out.status = "refused"
        out.reason = (f"{symbol} and {proxy_symbol} disagree: their ratio moves by {out.spread:.2%} over "
                      f"{len(days)} common days (tolerance {tolerance:.2%})")
        return rows.drop(columns="_iso"), out
    new = bars[bars.index > anchor]
    template = rows.iloc[-1]
    records = []
    for day, bar in new.iterrows():
        rec = {}
        for col in rows.columns:
            if col == "_iso":
                continue
            v = template[col]
            rec[col] = math.nan if isinstance(v, numbers.Number) and not isinstance(v, bool) else v
        scale = k * bar["adj_close"] / bar["close"]
        for col in ("open", "high", "low", "close"):
            if col in rows.columns:
                rec[col] = float(bar[col]) * scale
        if "adj_close" in rows.columns:
            rec["adj_close"] = float(bar["close"]) * scale
        if "volume" in rows.columns:
            rec["volume"] = 0.0                     # an index has no volume of its own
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


# --------------------------------------------------------------------------------------------- #
# The top-up of whole loads                                                                     #
# --------------------------------------------------------------------------------------------- #
@dataclass
class FreshPrices:
    """Completes the price frames ``pwb_toolbox.datasets.load_dataset`` returns.

    ``strict``: a live symbol still stale stops the load (``StalePrices``); otherwise its rows
    are left as they are and it is listed (``stale``, ``stale_info``). ``tolerance``: by kind
    or symbol (``tolerance_for``). ``proxies``: ``{index: ETF}`` continued with the ETF's
    returns; ``approximate``: the indices whose proxy is chained although it does not track
    them (``TRACKING_PROXIES``). ``ib``: the bars the run collected from IB
    (``ib_prices.IBPriceCache``), asked first for stocks, ETFs, forex and the indices it has;
    ``client``: the external daily-bars source (``sources.DailySource``), asked for what IB
    and Kraken do not give (None: nothing else)."""

    client: DailySource | None
    session: str
    log: Callable = print
    strict: bool = True
    tolerance: dict = field(default_factory=dict)
    proxies: dict = field(default_factory=dict)
    approximate: set = field(default_factory=set)
    splices: dict = field(default_factory=dict)        # symbol -> Splice
    stale: dict = field(default_factory=dict)          # symbol -> why
    stale_info: dict = field(default_factory=dict)     # symbol -> {dataset, last, cause, reason}
    not_covered: dict = field(default_factory=dict)    # symbol -> dataset
    inactive: set = field(default_factory=set)
    ib: object | None = None                           # ib_prices.IBPriceCache
    kraken: object | None = None                       # kraken_prices.KrakenPriceCache (crypto)
    served: dict = field(default_factory=dict)         # symbol -> "ibkr" | "kraken" | the source's name
    ib_fallbacks: dict = field(default_factory=dict)   # symbol -> why IB did not serve it
    crosscheck: dict = field(default_factory=dict)     # symbol -> {date, ib, source, gap}: both sources at hand
    fred: object | None = None                         # public_prices.PublicClient: public daily signal series
    public: dict = field(default_factory=dict)         # symbol -> public_prices.PublicSplice
    _market: str | None = None
    _memo: dict = field(default_factory=dict)
    _listing: dict | None = None

    @classmethod
    def from_env(cls, cache_dir: str, session: str | None = None, log=print, *, strict: bool = True,
                 tolerance: dict | None = None, proxies: dict | None = None, approximate=(),
                 sources=(), grace: dict | None = None, public: bool = True,
                 **client_kwargs) -> FreshPrices:
        """``sources``: ``ibkr``, ``kraken`` and at most one external source, found by its name
        (``sources.resolve``) and built with ``client_kwargs`` and the whole ``grace`` table."""
        from .ib_prices import IBPriceCache
        from .public_prices import PublicClient

        session = session or last_close_session()
        sources = tuple(sources or ())
        name = external(sources)
        ib = IBPriceCache(cache_dir, session, grace) if "ibkr" in sources else None
        kraken = None
        if "kraken" in sources:
            from .kraken_prices import KrakenPriceCache

            kraken = KrakenPriceCache(cache_dir, session, float((grace or {}).get("crypto", 5.0)))
        client = (resolve(name)(cache_dir, session, log=log, grace=dict(grace or {}), **client_kwargs)
                  if name else None)
        return cls(client, session, log=log,
                   strict=strict, tolerance=dict(tolerance or {}), proxies=dict(proxies or {}),
                   approximate=set(approximate), ib=ib, kraken=kraken,
                   fred=PublicClient(cache_dir, session, log=log) if public else None)

    @property
    def label(self) -> str:
        """How the messages name the external source."""
        return str(getattr(self.client, "label", None) or "the daily-bars source")

    @property
    def listing_label(self) -> str:
        """How the messages name the source's listing (``DailySource.listing``)."""
        return str(getattr(self.client, "listing_label", None) or f"{self.label} listing")

    def _ib(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """IB's bars for ``symbol`` when the run collected them and they reach the session."""
        if self.ib is None:
            return None
        frame, why = self.ib.bars(kind, symbol)  # type: ignore[attr-defined]
        if frame is None:
            self.ib_fallbacks[symbol] = why
        return frame

    def _cross(self, kind: str, symbol: str, ib: pd.DataFrame) -> None:
        """IB's last close against the external source's when its answer is already in the
        cache (never asked for it): logged, kept in the summary."""
        bars = self.client.cached(kind, symbol) if self.client is not None and kind in ("equity", "fx") else None
        if bars is None or bars.empty:
            return
        common = sorted(set(ib["date"]) & set(bars["date"]))
        if not common:
            return
        day = common[-1]
        a = float(bars.loc[bars["date"] == day, "close"].iloc[-1])
        b = float(ib.loc[ib["date"] == day, "close"].iloc[-1])
        if not (a > 0 and b > 0):
            return
        gap = b / a - 1.0
        self.crosscheck[symbol] = {"date": day, "ib": b, "source": a, "gap": gap}
        if abs(gap) > TOLERANCE:
            self.log(f"[prices] {symbol}: IB {b:g} against {self.label} {a:g} on {day} ({gap:+.2%})")

    def _kraken(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """Kraken's daily bars for a crypto ``symbol`` when the run collected them."""
        if self.kraken is None or kind != "crypto":
            return None
        frame, why = self.kraken.bars(kind, symbol)  # type: ignore[attr-defined]
        if frame is None:
            self.ib_fallbacks[symbol] = why
        return frame

    def _bars(self, kind: str, symbol: str) -> pd.DataFrame | None:
        if (kind, symbol) not in self._memo:
            bars = self._ib(kind, symbol) if kind in ("equity", "fx") else self._kraken(kind, symbol)
            if bars is not None:
                if kind == "crypto":
                    self.served[symbol] = "kraken"
                else:
                    self.served[symbol] = "ibkr"
                    self._cross(kind, symbol, bars)
            elif self.client is None:
                raise FetchError(f"no listed source served it ({self.ib_fallbacks.get(symbol, 'not asked')}) and "
                                 "no daily-bars source is in --fresh-prices")
            else:
                bars = self.client.daily(kind, symbol)
                if bars is not None:
                    self.served[symbol] = self.client.name
            self._memo[(kind, symbol)] = bars
        return self._memo[(kind, symbol)]

    def market_close(self) -> str:
        """The market's last close: SPY's last bar (a holiday has none), capped
        at the session."""
        if self._market is None:
            try:
                spy = self._bars("equity", "SPY")
            except FetchError as exc:
                raise StalePrices(f"the market's last close could not be read (SPY): {exc}") from None
            last = str(spy["date"].iloc[-1]) if spy is not None and len(spy) else self.session
            self._market = min(last, self.session)
        return self._market

    def _mark_stale(self, symbol: str, repo: str, last: str, cause: str, reason: str) -> None:
        self.stale[symbol] = f"{repo}: last bar {last}, {reason}"
        self.stale_info[symbol] = {"dataset": repo, "last": last, "cause": cause, "reason": reason}

    def _explain(self, symbols: list[str]) -> None:
        """Put the delisted and relisted stocks among ``symbols`` under their cause
        (the source's listing, read once and only when needed)."""
        if not symbols:
            return
        if self._listing is None:
            try:
                listing = getattr(self.client, "listing", None)
                self._listing = dict(listing() or {}) if listing is not None else {}
            except Exception as exc:  # noqa: BLE001 - an explanation, never a reason to stop
                self.log(f"[prices] {self.listing_label} not read: {type(exc).__name__}: {exc}")
                self._listing = {}
        for s in symbols:
            info = self.stale_info[s]
            row = self._listing.get(s) or self._listing.get(s.replace(".", "-"))
            if row is None:
                continue
            delisted, ipo = str(row.get("delistingDate") or ""), str(row.get("ipoDate") or "")
            if row.get("state") == "delisted" and delisted[:4].isdigit():
                self._mark_stale(s, info["dataset"], info["last"], "delisted",
                                 f"delisted on {delisted} ({self.listing_label})")
            elif ipo[:4].isdigit() and ipo > info["last"]:
                self._mark_stale(s, info["dataset"], info["last"], "relisted",
                                 f"the ticker was listed anew on {ipo} ({self.listing_label}: "
                                 f"{row.get('name', '')}), another series: {info['reason']}")

    def _public(self, repo: str, frame: pd.DataFrame, s: str, lasts, parts: list, replaced: set,
                prior: str = "") -> bool:
        """``s`` continued with its public daily series (``public_prices.py``) when it has one;
        False when it has none, or no public source could be read or has anything newer (the
        next source is tried). The alternatives of a symbol (``PUBLIC_FALLBACKS``) are asked in
        turn: until one answers, and while the best answer so far is ``lagged`` (it ends before
        the market's last close), so that the most recent series is kept -- on a tie, the
        first one asked. ``prior``: why an earlier source was refused, kept in the reason when
        the public series is refused too."""
        from .public_prices import public_alternatives, splice_public

        specs = public_alternatives(repo, s) if self.fred is not None else []
        last = str(lasts[s])[:10]
        start = (_dt.date.fromisoformat(last) - _dt.timedelta(days=120)).isoformat()
        best = None                                  # (spec, rows, splice) of the most recent filled answer
        for spec in specs:
            if best is not None and best[2].last_after >= self.market_close():
                break
            try:
                series = self.fred.read(spec, start)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - the next source is tried, said in the log
                self.log(f"[prices] {s}: {spec.label} not read: {exc}")
                continue
            new_rows, done = splice_public(frame[frame["symbol"] == s], series, spec, self.session)
            if done.status == "current":
                if best is None:
                    self.public[s] = done
                continue
            if done.alert:
                self.log(f"[prices] {done.alert}")
            if done.status == "refused":
                if best is not None:                 # a lagged answer is at hand: kept, the refusal said
                    self.log(f"[prices] {s}: {spec.label} not used: {done.reason}")
                    continue
                self.public[s] = done
                self._mark_stale(s, repo, last, "diverged", done.reason + (f"; {prior}" if prior else ""))
                return True
            if best is None or done.last_after > best[2].last_after:
                if best is not None:
                    self.log(f"[prices] {s}: {spec.label} reaches {done.last_after}, {best[0].label} only "
                             f"{best[2].last_after}: the most recent is kept")
                best = (spec, new_rows, done)
        if best is None:
            return False
        spec, new_rows, done = best
        self.public[s] = done
        parts.append(new_rows)
        replaced.add(s)
        self.served[s] = "public"
        self.stale.pop(s, None)                     # an earlier source's refusal is superseded
        self.stale_info.pop(s, None)
        self.log(f"[prices] {s}: continued with {spec.label} since {done.anchor} (factor {done.factor:.6f}, "
                 f"median gap {done.median_gap:.3%} over {done.checked_days} days)"
                 + (f" -- {prior}" if prior else ""))
        if done.last_after < self.market_close():
            self._mark_stale(s, repo, done.last_after, "lagged",
                             f"{spec.label} ends on {done.last_after} (a day's value is published after the "
                             "session's close)")
        return True

    def _index(self, repo: str, frame: pd.DataFrame, behind: list[str], lasts) -> tuple[list, set]:
        """The indices and bonds behind: IB's own index levels, then a public daily series
        (``public_prices.py``), then a proxy ETF. IB's levels refused, the public series is
        still tried; without one, the symbol stays stale (cause ``diverged``)."""
        from .public_prices import NO_PUBLIC_DAILY

        parts, replaced = [], set()
        for s in behind:
            levels = self._ib("index", s) if repo == INDEX_REPO else None
            if levels is not None:                  # IB's own levels (SPX, VIX): no proxy needed
                new_rows, done = splice(frame[frame["symbol"] == s], levels, self.session,
                                        tolerance=tolerance_for("index", s, self.tolerance))
                done.source = "IB index"
                self.splices[s] = done
                if done.status == "filled":
                    parts.append(new_rows)
                    replaced.add(s)
                    self.served[s] = "ibkr"
                if done.last_after >= self.market_close():
                    continue
                if done.status == "refused":        # the levels disagree with the dataset's: the public
                    why = f"IB index levels refused: {done.reason}"    # series of the index is tried
                    self._mark_stale(s, repo, done.last_after, "diverged", why)
                    self._public(repo, frame, s, lasts, parts, replaced, prior=why)
                    continue
            if self._public(repo, frame, s, lasts, parts, replaced):
                continue
            proxy = self.proxies.get(s) if repo == INDEX_REPO else None
            if not proxy:
                self.not_covered[s] = repo
                why = NO_PUBLIC_DAILY.get((repo, s)) if self.fred is not None else None
                self._mark_stale(s, repo, str(lasts[s]), "no_source",
                                 "no fresh source for this dataset" + (f" ({why})" if why else ""))
                continue
            tracks = proxy in TRACKING_PROXIES.get(s, ())
            if not tracks and s not in self.approximate:
                self.not_covered[s] = repo
                self._mark_stale(s, repo, str(lasts[s]), "no_source",
                                 f"its proxy {proxy} does not track {s} in level (it is not chained unless "
                                 f"{s} is listed in fresh_index_proxy_approximate)")
                continue
            try:
                bars = self._bars("equity", proxy)
            except FetchError as exc:
                self._mark_stale(s, repo, str(lasts[s]), "fetch_error", f"its proxy {proxy} not read: {exc}")
                continue
            if bars is None:
                self._mark_stale(s, repo, str(lasts[s]), "unknown", f"its proxy {proxy} is unknown to {self.label}")
                continue
            new_rows, done = chain_proxy(frame[frame["symbol"] == s], bars, self.session, proxy_symbol=proxy,
                                         tolerance=tolerance_for("index", s, self.tolerance), checked=tracks)
            self.splices[s] = done
            if done.status == "filled":
                parts.append(new_rows)
                replaced.add(s)
                if done.approximate:
                    self.log(f"[prices] {s}: continued with {proxy}'s returns since {done.anchor} "
                             "(an approximation: the proxy does not track the index)")
            if done.last_after < self.market_close():
                self._mark_stale(s, repo, done.last_after, "diverged" if done.status == "refused" else "silent",
                                 f"through {proxy} after the top-up" + (f" ({done.reason})" if done.reason else ""))
        return parts, replaced

    def extend(self, path, frame):
        repo = str(path).rsplit("/", 1)[-1]
        if (repo not in PRICE_REPOS or not isinstance(frame, pd.DataFrame) or frame.empty
                or not {"symbol", "date"} <= set(frame.columns)):
            return frame
        horizon = (_dt.date.fromisoformat(self.session) - _dt.timedelta(days=LIVE_WINDOW_DAYS)).isoformat()
        iso = frame["date"].map(lambda d: str(d)[:10])
        lasts = iso.groupby(frame["symbol"]).max()
        live = lasts[lasts >= horizon]
        self.inactive.update(str(s) for s in lasts.index if s not in live.index)
        kind = "index" if repo in NOT_COVERED else KIND.get(repo, "crypto")
        target = self.session if kind == "crypto" else self.market_close()
        behind = [str(s) for s, last in live.items() if last < target]
        if not behind:
            return frame
        if repo in NOT_COVERED:
            parts, replaced = self._index(repo, frame, behind, lasts)
        else:
            parts, replaced = [], set()
            for s in behind:
                rows = frame[frame["symbol"] == s]
                try:
                    bars = self._bars(kind, s)
                except FetchError as exc:
                    self._mark_stale(s, repo, str(lasts[s]), "fetch_error", f"{self.label} not read: {exc}")
                    continue
                if bars is None:
                    self.splices[s] = Splice(s, "unknown", last_before=str(lasts[s]), last_after=str(lasts[s]),
                                             reason=f"{self.label} does not know the symbol")
                    self._mark_stale(s, repo, str(lasts[s]), "unknown", f"unknown to {self.label}")
                    continue
                new_rows, done = splice(rows, bars, self.session, tolerance=tolerance_for(kind, s, self.tolerance))
                self.splices[s] = done
                if done.status == "filled":
                    parts.append(new_rows)
                    replaced.add(s)
                if done.last_after < target:
                    cause = "diverged" if "disagree" in done.reason else "silent"
                    if done.status == "refused" and "no common day" in done.reason:
                        cause = "silent"
                    self._mark_stale(s, repo, done.last_after, cause,
                                     "after the top-up" + (f" ({done.reason})" if done.reason else ""))
            if kind == "equity":
                self._explain([s for s in behind if s in self.stale_info
                               and self.stale_info[s]["cause"] in ("silent", "unknown")])
        if self.stale and self.strict:
            raise StalePrices(self.message())
        if not parts:
            return frame
        out = pd.concat([frame[~frame["symbol"].isin(replaced)], *parts], ignore_index=True)
        return out.reset_index(drop=True)

    def message(self) -> str:
        names = sorted(self.stale)
        lines = [f"{len(names)} symbol(s) still stale at the close of {self.session}:"]
        lines += [f"  {s}: {self.stale[s]}" for s in names[:50]]
        if len(names) > 50:
            lines.append(f"  ... and {len(names) - 50} more")
        return "\n".join(lines)

    def summary(self) -> dict:
        filled = [s for s in self.splices.values() if s.status == "filled"]
        return {
            "session": self.session,
            "market_close": self._market,
            "requests": self.client.calls if self.client is not None else 0,
            "source": self.client.name if self.client is not None else None,
            "source_label": self.label,
            "filled": len(filled),
            "last": max((s.last_after for s in filled), default=None),
            "max_spread": max((s.spread for s in filled if not s.approximate), default=None),
            "partial_last_bars": sorted(s.symbol for s in filled
                                        if not math.isnan(s.last_bar_gap) and abs(s.last_bar_gap) > TOLERANCE),
            "refused": {s.symbol: s.reason for s in self.splices.values() if s.status in ("refused", "unknown")},
            "proxied": {s.symbol: {"proxy": s.source, "anchor": s.anchor, "approximate": s.approximate}
                        for s in filled if s.source},
            "stale": dict(sorted(self.stale.items())),
            "stale_info": dict(sorted(self.stale_info.items())),
            "not_covered": dict(sorted(self.not_covered.items())),
            "inactive": len(self.inactive),
            "served": {src: sorted(s for s, v in self.served.items() if v == src)
                       for src in ("ibkr", "kraken", *((self.client.name,) if self.client is not None else ()), "public")
                       if (src != "kraken" or self.kraken is not None)
                       and (src != "public" or "public" in self.served.values())},
            "ib_fallbacks": dict(sorted(self.ib_fallbacks.items())),
            "crosscheck": dict(sorted(self.crosscheck.items())),
            "splices": {name: asdict(done) for name, done in self.splices.items()},
            "public": {name: asdict(done) for name, done in sorted(self.public.items())},
            "public_alerts": {name: done.alert for name, done in sorted(self.public.items()) if done.alert},
        }


def install(fresh: FreshPrices, module=None):
    """Wrap ``pwb_toolbox.datasets.load_dataset`` (and so ``get_pricing``, which calls it)
    so that every price load goes through ``fresh.extend``. Returns the original.

    Only the outermost load is completed: the loads ``load_dataset`` makes for itself (the
    forex table of ``to_usd``, the index proxies of ``extend``) are conversions and history,
    not the strategy's symbols, and pass through."""
    if module is None:
        import pwb_toolbox.datasets as module
    original = module.load_dataset
    depth = [0]

    def load_dataset(path, *args, **kwargs):
        depth[0] += 1
        try:
            frame = original(path, *args, **kwargs)
        finally:
            depth[0] -= 1
        return fresh.extend(path, frame) if depth[0] == 0 else frame

    load_dataset.__wrapped__ = original  # type: ignore[attr-defined]
    module.load_dataset = load_dataset
    return original


__all__ = ["CAUSES", "DEFAULT_TOLERANCE", "FX_MAJORS", "TRACKING_PROXIES", "DailySource", "FetchError",
           "FreshPrices", "Splice", "StalePrices", "chain_proxy", "install", "last_close_session", "splice",
           "tolerance_for"]
