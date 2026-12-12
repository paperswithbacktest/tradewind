"""``pwb``: the day's daily bars from the PWB data API (a built-in ``DailySource``).

``--fresh-prices ibkr,pwb`` (``fresh_prices: ibkr,pwb``): what IB (and Kraken) do not serve
is asked of the PWB data API, ``GET {base}/v1/prices/daily``, with the account's key
``PWB_API_KEY`` (the variable the ``pwb`` package reads; Tradewind never writes it to a file
or a message). Tradewind talks to no data provider: the data API asks its own, keeps the
answers of the session, paces and retries the requests, and says in its answer what it did
meanwhile (``log``), which this source logs as the run's own lines.

* ``TRADEWIND_PWB_API_URL``: the data API's base URL (default
  ``https://data.paperswithbacktest.com``).
* The route is reserved to admin accounts for now: ``check()`` (called by the run before any
  strategy) stops the run when the key is missing, refused or not an admin's.
* Answers are kept on disk per session (``CACHE/SESSION/PWB_EQUITY|PWB_FX|PWB_CRYPTO/SYMBOL.json``,
  the listing in ``PWB_LISTING.json``), with the time the data API read them
  (``fetched_at``). The session's bar is kept only when it was read after it is final (the
  close plus the grace, ``ib_prices.drop_unfinished``); an answer read before is asked again
  once that time has passed (``since``: the data API asks its source again too).
* ``fresh_close_grace``: the plain keys, overridden for this source by ``source_equity`` /
  ``source_fx`` (``sources.source_grace``).
* A data API out of reach or too slow never holds the run: a network error, a 429, a 502 / 504
  or a CDN error (520-524) is asked again (``retries``; 504, 524 and a time-out, which mean the
  data API is still at work and keeps its answer, ``slow_retries``), then the symbol is a
  ``FetchError`` (stale, ``fetch_error``) and the data API is taken as out of reach for
  ``down_for`` seconds (``PWB_UNREACHABLE.json`` in the session's cache, read by every
  strategy's worker): the other symbols fail at once with the same reason instead of waiting
  their own time-outs, and the run goes on with the prices it has, each stale one reported.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import ClassVar

import pandas as pd

from .sources import FetchError, source_grace

KEY_ENV = "PWB_API_KEY"
BASE_URL_ENV = "TRADEWIND_PWB_API_URL"
DEFAULT_BASE_URL = "https://data.paperswithbacktest.com"
KINDS = ("equity", "fx", "crypto")
COLUMNS = ("date", "open", "high", "low", "close", "adj_close", "volume")
_FOLDERS = {"equity": "PWB_EQUITY", "fx": "PWB_FX", "crypto": "PWB_CRYPTO"}

#: answers asked again: the network (0), the data API's rate limit (429), its gateway (502, 504)
#: and the CDN in front of it (520-524; 524: the origin took longer than the CDN waits, about
#: 100 s, but goes on and keeps its answer, which the next request reads)
RETRIED = frozenset({0, 429, 502, 504, 520, 521, 522, 523, 524})
#: the data API is still at work: asked again longer (``slow_retries``)
SLOW = frozenset({504, 524})
#: after the retries, the data API is out of reach: the run's other symbols are not asked
DOWN = frozenset({0, 502, 504, 520, 521, 522, 523, 524})
DOWN_FILE = "PWB_UNREACHABLE.json"

#: ``get(url, headers, timeout) -> (status, text)``
Getter = Callable[[str, dict, float], "tuple[int, str]"]


def _user_agent() -> str:
    from tradewind import __version__

    return f"tradewind/{__version__} (+https://github.com/paperswithbacktest/tradewind)"


def _http_get(url: str, headers: dict, timeout: float) -> tuple[int, str]:
    # The data API sits behind a CDN that refuses the default "Python-urllib" agent
    # (error 1010); name the client instead.
    req = urllib.request.Request(url, headers={"User-Agent": _user_agent(), **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # the configured data API
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except OSError:
            body = ""
        return exc.code, body


def _base_url(base_url: str | None = None) -> str:
    return (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")


def _error_of(text: str) -> tuple[str, str]:
    """``(error, code)`` of a data API error answer."""
    try:
        body = json.loads(text)
    except ValueError:
        return text[:200], ""
    if not isinstance(body, dict):
        return str(body)[:200], ""
    return str(body.get("error") or ""), str(body.get("code") or "")


def refusal(status: int, text: str) -> str | None:
    """Why the data API refused the key (a 401, 403 or 503 answer), or None."""
    error, code = _error_of(text)
    if status == 403 and code == "admin_only":
        return (f"{KEY_ENV} is not an admin key: the PWB data API serves daily prices to admin accounts only "
                f"for now ({error})")
    if status in (401, 403):
        return f"the PWB data API refused {KEY_ENV} ({error or status})"
    if status == 503 and code == "not_configured":
        return f"the PWB data API serves no daily prices ({error})"
    return None


class PwbDaily:
    """Daily bars from the PWB data API, kept per session (``sources.DailySource``).

    ``get``: ``(url, headers, timeout) -> (status, text)`` (tests pass a fake one); ``sleep``
    and ``wall`` too. ``grace``: the meta-portfolio's ``fresh_close_grace``.
    """

    name = "pwb"
    label = "PWB"
    listing_label = "PWB listing"
    #: the cache folders this source writes, and the kind of the symbols in them
    #: (``ib_prices.universe``: the symbols the strategies loaded in the last sessions)
    cache_folders: ClassVar[dict[str, str]] = {v: k for k, v in _FOLDERS.items()}

    @staticmethod
    def check(base_url: str | None = None, get: Getter | None = None) -> None:
        """Called by the run before any strategy: the key is in the environment and the data API
        accepts it for daily prices. A data API out of reach does not stop the run (the symbols
        then stay stale, each with its reason)."""
        key = os.environ.get(KEY_ENV, "")
        if not key:
            raise RuntimeError(f"fresh prices from PWB need the account's key in {KEY_ENV}")
        try:
            status, text = (get or _http_get)(_base_url(base_url) + "/v1/prices/daily",
                                              {"pwb-api-key": key, "Accept": "application/json"}, 60.0)
        except (urllib.error.URLError, TimeoutError, OSError):
            return
        why = refusal(status, text)
        if why:
            raise RuntimeError(f"fresh prices from PWB: {why}")

    def __init__(self, cache_dir: str, session: str, *, log=print, grace: dict | None = None,
                 key: str | None = None, base_url: str | None = None, get: Getter | None = None,
                 sleep: Callable[[float], None] = time.sleep, wall: Callable[[], float] = time.time,
                 retries: int = 2, slow_retries: int = 5, backoff: float = 5.0, timeout: float = 150.0,
                 down_for: float = 600.0, adjusted: bool = True):
        self.key = key if key is not None else os.environ.get(KEY_ENV, "")
        self.base_url = _base_url(base_url)
        self.cache_dir = os.path.join(os.path.expanduser(cache_dir), session)
        self.session = session
        self.log = log
        self.grace = source_grace(grace)        # minutes after the close before the day's bar is final
        self.get = get or _http_get
        self.sleep, self.wall = sleep, wall
        self.retries, self.backoff, self.timeout = retries, backoff, timeout
        self.slow_retries, self.down_for = slow_retries, down_for
        self.adjusted = adjusted
        self.calls = 0                          # requests the data API made to its source for this run

    # -- plumbing ----------------------------------------------------------------------------
    def _ask(self, route: str, params: dict) -> dict:
        """The data API's JSON answer; ``FetchError`` when it cannot be had. A network error, a
        429 (the data API's rate limit) or a 502/504 is asked again (``retries`` times,
        ``backoff`` doubling)."""
        if not self.key:
            raise FetchError(f"no PWB key: set {KEY_ENV}")
        down = self._down()
        if down:
            raise FetchError(down)
        url = self.base_url + route + "?" + urllib.parse.urlencode(params)
        headers = {"pwb-api-key": self.key, "Accept": "application/json"}
        attempt = slow = 0
        while True:
            timed_out = False
            try:
                status, text = self.get(url, headers, self.timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                status, text = 0, f"{type(exc).__name__}: {exc}"
                timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            if status in SLOW or timed_out:
                if slow < self.slow_retries:
                    slow += 1
                    self.sleep(min(self.backoff * 2.0 ** (slow - 1), 30.0))
                    continue
            elif status in RETRIED and attempt < self.retries:
                attempt += 1
                self.sleep(self.backoff * 2.0 ** (attempt - 1))
                continue
            break
        if status == 0:
            why = f"the PWB data API could not be reached: {text}".replace(self.key, "***")
        elif status != 200:
            why = refusal(status, text) or f"the PWB data API answered {status} ({_error_of(text)[0][:200]})"
            why = why.replace(self.key, "***")
        if status in DOWN:
            self._mark_down(why)
        if status != 200:
            raise FetchError(why)
        try:
            body = json.loads(text)
        except ValueError:
            raise FetchError("the PWB data API's answer is not JSON") from None
        if not isinstance(body, dict):
            raise FetchError("the PWB data API's answer is not an object")
        return body

    def _down(self) -> str | None:
        """Why the data API was found out of reach less than ``down_for`` seconds ago (by this
        process or another strategy's worker of the session), or None."""
        item = self._read(os.path.join(self.cache_dir, DOWN_FILE))
        if not item:
            return None
        try:
            at = float(item.get("at") or 0.0)
        except (TypeError, ValueError):
            return None
        if not 0.0 <= self.wall() - at < self.down_for:
            return None
        reason = item.get("reason") or "the PWB data API could not be reached"
        return f"{reason} (not asked again for {self.down_for:g} s after that)"

    def _mark_down(self, reason: str) -> None:
        self.log(f"[prices] {reason}: the other symbols are not asked for {self.down_for:g} s")
        try:
            self._write(os.path.join(self.cache_dir, DOWN_FILE), {"at": self.wall(), "reason": reason})
        except OSError:
            pass

    def _path(self, kind: str, symbol: str) -> str:
        return os.path.join(self.cache_dir, _FOLDERS[kind], re.sub(r"[^A-Za-z0-9._-]", "_", symbol) + ".json")

    @staticmethod
    def _read(path: str) -> dict | None:
        try:
            with open(path, encoding="utf-8") as fh:
                item = json.load(fh)
        except (OSError, ValueError):
            return None
        return item if isinstance(item, dict) else None

    @staticmethod
    def _write(path: str, item: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(item, fh)
        os.replace(tmp, path)

    @staticmethod
    def frame(bars: list) -> pd.DataFrame | None:
        """``date, open, high, low, close, adj_close, volume`` (dates as ISO strings, oldest first)
        from the data API's bars; None when there are none."""
        if not bars:
            return None
        frame = pd.DataFrame([[b.get(c) for c in COLUMNS] for b in bars], columns=list(COLUMNS))
        for c in COLUMNS[1:]:
            frame[c] = frame[c].astype(float)
        return frame.sort_values("date").reset_index(drop=True)

    def _final(self, kind: str, item: dict) -> pd.DataFrame | None:
        """The bars without the session's bar when it was read before that bar is final
        (``ib_prices.bar_complete_at``: the close plus the grace)."""
        from .ib_prices import drop_unfinished

        return drop_unfinished(self.frame(item.get("bars") or []), kind, self.session,
                               float(item.get("fetched_at") or 0.0), self.grace)

    # -- the bars ----------------------------------------------------------------------------
    def cached(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """The bars already in the cache for ``symbol``, or None; never asks the data API."""
        if kind not in KINDS:
            return None
        item = self._read(self._path(kind, symbol))
        if item is None or item.get("status") != "ok":
            return None
        return self._final(kind, item)

    def daily(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """The symbol's recent daily bars, or None when the data API's source does not know it.
        Raises ``FetchError`` when it could not be read (nothing is cached then). The session's
        bar is kept only when it was read after it is final; a cached answer read before is
        asked again once that time has passed."""
        from .ib_prices import bar_complete_at

        if kind not in KINDS:
            return None
        path = self._path(kind, symbol)
        done = bar_complete_at(kind, self.session, self.grace) if kind in ("equity", "fx") else None
        item = self._read(path) if os.path.exists(path) else None
        if item is not None and done is not None and float(item.get("fetched_at") or 0.0) < done <= self.wall():
            os.remove(path)                         # read before the bar was final: ask again
            item = None
        if item is None:
            params: dict = {"kind": kind, "symbols": symbol, "date": self.session}
            if done is not None and done <= self.wall():
                params["since"] = repr(float(done))
            if not self.adjusted:
                params["adjusted"] = "false"
            answer = self._ask("/v1/prices/daily", params)
            found = [r for r in answer.get("results") or [] if isinstance(r, dict) and r.get("symbol") == symbol]
            if not found:
                raise FetchError(f"the PWB data API's answer has no {symbol}")
            item = found[0]
            self.calls += int(item.get("requests") or 0)
            for line in item.get("log") or []:
                self.log(str(line))
            if item.get("status") == "error":
                raise FetchError(str(item.get("error") or "not read"))
            if item.get("status") not in ("ok", "unknown"):
                raise FetchError(f"the PWB data API's answer for {symbol} has no status")
            if item.get("fetched_at") is not None:
                self._write(path, {k: item[k] for k in ("symbol", "status", "fetched_at", "bars") if k in item})
        if item.get("status") != "ok":
            return None
        return self._final(kind, item)

    def listing(self) -> dict[str, dict]:
        """The data API's list of active and delisted symbols, ``{symbol: row}``. Read once a
        session (cached when complete); raises ``FetchError`` when it cannot be had."""
        path = os.path.join(self.cache_dir, "PWB_LISTING.json")
        item = self._read(path) if os.path.exists(path) else None
        if item is None:
            answer = self._ask("/v1/prices/listing", {"date": self.session})
            self.calls += int(answer.get("requests") or 0)
            for line in answer.get("log") or []:
                self.log(str(line))
            item = {"rows": answer.get("rows") or {}}
            if answer.get("complete"):
                self._write(path, item)
        rows = item.get("rows") or {}
        return {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}


__all__ = ["BASE_URL_ENV", "DEFAULT_BASE_URL", "DOWN", "KEY_ENV", "RETRIED", "SLOW", "PwbDaily", "refusal"]
