"""Where the sleeves' books come from: a strategy run in signal mode up to a close.

``EngineProvider`` runs Tradewind strategies the caller builds (a function that returns a
ready engine for a given last date): tests, and any strategy written for Tradewind.

``PwbProvider`` runs catalogue strategies (``strategy.py`` of Papers With Backtest) through
pwb-toolbox on the Tradewind engine, one subprocess per strategy so that memory comes back
after each and a strategy that exits hard does not take the run down; the environment that
has pwb-toolbox is ``python`` (``pwb_worker.py`` is what it executes). Books are cached per
day in ``cache_dir``: a second run of the same day (propose, then send) reuses them. With
``fresh_prices`` each strategy's price loads are completed up to the last close first
(``fresh.py``); with ``"ibkr"`` among them the provider first collects the daily bars of every
symbol the strategies are expected to load from IB, on one read-only connection of its own
(``ib_prices.py``), and the strategies' workers read them from the session's cache, the
external daily-bars source listed, if any (``sources.py``), giving the rest. A symbol still stale is listed per sleeve (``stale``,
``stale_info``) and the books are kept; the runner decides what to do with it
(``stale_symbol_policy``). With ``stale_symbol_policy: block`` it stops the run
(``StaleData``), as before. A sleeve whose run fails is listed in ``errors``; under
``sleeve_error_policy: skip`` (the default) the others' books are returned and the runner sets
it aside, under ``block`` the call raises. The last date of the point-in-time universe each sleeve loaded is
kept too (``universe_last``; the session's ``universe_age`` alert).

A worker is stopped after ``worker_timeout_minutes`` (45 by default) and its sleeve is in
error for the day; after ``session_deadline_minutes`` (180) from the provider's start, the
sleeves not yet run are in error without running (``not_run``), and a worker still running
then is stopped at the deadline. Each worker writes its stdout and stderr, unbuffered, to
``logs/workers/TAG/SLUG.log`` next to ``cache_dir``, and dumps the stacks of its threads there
(``faulthandler``) a minute before its time is up: a worker that hangs says where.

``ReplayProvider`` runs each strategy once up to ``until`` and serves every earlier day from
that run: a strategy is causal, so its book at a past close is the same whether the run
stopped there or went on (look-ahead is the exception, and the reason a strategy reading
``data.close[1]`` cannot trade live).

A provider's ``books(as_of, last_n)`` returns ``{slug: {date: SleeveBook}}``: the last
``last_n`` closes up to ``as_of`` (the last close of the data when None).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable

from .books import SleeveBook, record_books
from .meta import MetaPortfolio
from .runner import StaleData

DUMP_BEFORE_TIMEOUT = 60.0          # seconds: the worker's stacks are dumped this long before it is stopped


class DeadlinePassed(RuntimeError):
    """The session's deadline came before this sleeve ran: it is in error without running."""


def parse_sources(text: str | None) -> tuple[str, ...]:
    """``"ibkr,NAME"`` -> ``("ibkr", "NAME")``: the fresh-price sources in the order they are
    asked; ``""`` / ``"none"``: none. ``ibkr`` and ``kraken`` are Tradewind's; any other name is
    an external daily-bars source that must be installed (``sources.resolve``), one at most.
    Raises ``ValueError`` on an unknown one."""
    from .sources import BUILTIN_SOURCES, available, external

    items = tuple(x.strip().lower() for x in str(text or "").split(",") if x.strip() and x.strip().lower() != "none")
    known = (*BUILTIN_SOURCES, *available())
    bad = [x for x in items if x not in known]
    if bad or len(set(items)) != len(items):
        raise ValueError(f"fresh_prices is a list of {known} (in the order they are asked), not {text!r}"
                         + (f"; {', '.join(bad)}: no such source is installed (sources.py)" if bad else ""))
    external(items)
    return items


def since_for(as_of: str | None, last_n: int) -> str:
    """A start for the recorder that covers ``last_n`` sessions before ``as_of`` (calendar
    days, with room for holidays)."""
    end = _dt.date.fromisoformat(as_of) if as_of else _dt.date.today()
    # without a date the data may end before today (a dataset not yet updated): a month more
    slack = 10 if as_of else 40
    return (end - _dt.timedelta(days=int(last_n * 7 / 5) + slack)).isoformat()


def _cut(history: dict[str, SleeveBook], as_of: str | None, last_n: int) -> dict[str, SleeveBook]:
    days = sorted(d for d in history if as_of is None or d <= as_of)[-last_n:]
    return {d: history[d] for d in days}


def _behind(payload: dict, until: str | None) -> bool:
    """A run up to ``until`` whose books end before it (the data end earlier)."""
    if not until:
        return False
    dates = [b["date"] for b in payload.get("books", [])]
    return not dates or max(dates) < until


class EngineProvider:
    """``builders``: ``{slug: f(until) -> engine}``, ``until`` an ISO date or None; the
    engine is run inside ``record_books`` and its books kept. ``prices``: an optional
    ``f(symbols, start, end) -> {symbol: {date: (open, close)}}`` for the substitutes of
    indices."""

    def __init__(self, builders: dict[str, Callable], prices: Callable | None = None):
        self.builders = builders
        self.seconds: dict[str, float] = {}
        self._prices = prices

    def prices(self, symbols, start, end):
        """``prices(symbols, start, end)`` given at construction (the substitutes' prices)."""
        if self._prices is None:
            raise RuntimeError("no price loader given to this EngineProvider")
        return self._prices(symbols, start, end)

    def books(self, as_of: str | None = None, last_n: int = 2) -> dict[str, dict[str, SleeveBook]]:
        out = {}
        for slug, build in self.builders.items():
            t0 = time.perf_counter()
            engine = build(as_of)
            since = since_for(as_of, last_n) if as_of else None     # no date: every bar (small books)
            with record_books(since=since, last_n=last_n + 5) as rec:
                engine.run()
            out[slug] = _cut(rec.books, as_of, last_n)
            self.seconds[slug] = time.perf_counter() - t0
        return out


class PwbProvider:
    """Catalogue strategies through pwb-toolbox, one subprocess each (see the module doc)."""

    #: the external daily-bars source listed in the fresh-price sources (``sources.py``), if any
    source: str | None = None
    source_label: str = "the daily-bars source"

    def __init__(self, meta: MetaPortfolio, cache_dir: str, *, python: str | None = None,
                 papers_dir: str | None = None, timeout: float | None = None, log=print,
                 fresh_prices: str | None = None, fresh_cache: str | None = None, ib: dict | None = None,
                 ib_factory=None, kraken_factory=None, deadline_minutes: float | None = None,
                 log_dir: str | None = None):
        self.meta = meta
        # one worker's time (seconds) and the session's deadline (a time.monotonic() instant)
        minutes = getattr(meta, "worker_timeout_minutes", 45.0)
        self.timeout = float(timeout) if timeout is not None else float(minutes) * 60.0
        if not self.timeout > 0:
            raise ValueError("the worker timeout is a number of seconds, above 0")
        if deadline_minutes is None:
            deadline_minutes = getattr(meta, "session_deadline_minutes", 0.0)
        self.deadline: float | None = (time.monotonic() + float(deadline_minutes) * 60.0
                                       if deadline_minutes and deadline_minutes > 0 else None)
        self.not_run: list[str] = []                # the sleeves the deadline left unrun
        self.done: list[str] = []                   # the sleeves whose book this call has
        self.timed_out: list[str] = []              # the sleeves whose worker was stopped
        self.worker_logs: dict[str, str] = {}       # {slug: its worker's log}
        self.fresh_sources = parse_sources(fresh_prices if fresh_prices is not None else meta.fresh_prices)
        self.fresh_prices = ",".join(self.fresh_sources) or None
        # the external daily-bars source (sources.py): its name, how it is called, its own check
        from .sources import external, label_of, resolve

        self.source = external(self.fresh_sources)
        self.source_folders: dict[str, str] = {}
        if self.source:
            factory = resolve(self.source)
            self.source_label = label_of(factory, self.source)
            self.source_folders = dict(getattr(factory, "cache_folders", None) or {})
            check = getattr(factory, "check", None)
            if callable(check):
                check()
        # the IB price connection: {host, port, client_id, account_client_id}; ib_factory(session,
        # cache, **ib) -> an object with collect({symbol: kind}) (tests); default IBDailyPrices
        self.ib = dict(ib or {})
        self.ib_factory = ib_factory
        self.ib_stats: dict = {}
        self._ib_session: str | None = None
        # Kraken's public daily bars for the crypto symbols (no key); kraken_factory(session,
        # cache) -> an object with collect({symbol: kind}) (tests); default KrakenDailyPrices
        self.kraken_factory = kraken_factory
        self.kraken_stats: dict = {}
        self._kraken_session: str | None = None
        if "ibkr" in self.fresh_sources:
            from .ib_prices import IBDataConfig

            conf = IBDataConfig.from_dict(meta.fresh_ib)
            if self.ib.get("client_id") is not None:
                conf.client_id = int(self.ib["client_id"])
            acct = self.ib.get("account_client_id")
            if acct is not None and int(acct) == conf.client_id:
                raise ValueError(f"the IB price connection's client id {conf.client_id} is the account's: give it "
                                 "its own (--ib-data-client-id, fresh_ib client_id)")
            self.ib_config = conf
        self.fresh_cache = fresh_cache or os.path.join(os.path.dirname(os.path.abspath(cache_dir)), "prices")
        self.fresh: dict[str, dict] = {}
        self.warnings: list[str] = []
        # absolute: the worker changes its directory to the papers' before writing its book
        self.cache_dir = os.path.abspath(os.path.expanduser(cache_dir))
        self.python = os.path.expanduser(python or meta.python or sys.executable)
        self.papers_dir = os.path.expanduser(papers_dir or meta.papers_dir)
        self.log_dir = os.path.abspath(os.path.expanduser(
            log_dir or os.path.join(os.path.dirname(self.cache_dir), "logs", "workers")))
        self._log_folder: str | None = None
        self.log = log
        self.seconds: dict[str, float] = {}
        self.errors: dict[str, str] = {}            # the sleeves of the last books() that failed
        self.stale: dict[str, dict[str, str]] = {}  # their live symbols still behind, when stale
        self.stale_info: dict[str, dict[str, dict]] = {}    # {slug: {symbol: {dataset, last, cause, reason}}}
        self.universe_last: dict[str, str] = {}     # {slug: last date of its point-in-time universe}
        if self.source:
            self._check_source_in_workers()

    def _check_source_in_workers(self) -> None:
        """The strategies' ``python`` finds the external source too, or the run stops here: the
        workers resolve it in their own environment, and without it every sleeve would fail one
        by one (asked even of this interpreter: a venv's ``python`` is a link to the same base
        interpreter as another venv's). Not asked for a source registered in this process only
        (``sources.register``: tests)."""
        from . import sources

        if self.source in sources._registered:
            return
        code = "import sys; from tradewind.live.daily.sources import resolve; resolve(sys.argv[1])"
        try:
            proc = subprocess.run([self.python, "-c", code, self.source], env=self._env(), capture_output=True,
                                  text=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"the strategies' python {self.python} could not be asked for the daily-bars source "
                               f"{self.source!r}: {type(exc).__name__}: {exc}") from None
        if proc.returncode != 0:
            last = ((proc.stderr or "").strip().splitlines() or [f"exit {proc.returncode}"])[-1][:500]
            raise RuntimeError(f"the strategies' python {self.python} does not find the daily-bars source "
                               f"{self.source!r} ({last}): install its package in that environment too")

    def _env(self) -> dict:
        env = dict(os.environ)
        src = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env.update({"PWB_BACKTEST_ENGINE": "tradewind", "TQDM_DISABLE": "1", "MPLBACKEND": "Agg",
                    "PAPERS_DIR": self.papers_dir, "PYTHONUNBUFFERED": "1"})
        return env

    def remaining(self) -> float | None:
        """Seconds left before the session's deadline (None: no deadline)."""
        return None if self.deadline is None else self.deadline - time.monotonic()

    def run_one(self, slug: str, path: str, out: str, *, since: str, last_n: int, until: str | None) -> dict:
        cmd = [self.python, "-m", "tradewind.live.daily.pwb_worker", path, out, "--slug", slug,
               "--since", since, "--last-n", str(last_n), "--papers", self.papers_dir]
        if until:
            cmd += ["--until", until]
        if self.fresh_prices:
            cmd += ["--fresh-prices", self.fresh_cache, "--fresh-config", json.dumps(self._fresh_config())]
            if not until and self._ib_session:      # the session the IB bars were collected for
                cmd += ["--session", self._ib_session]
        timeout, cause = self.timeout, f"worker timeout {self.timeout / 60:g} min"
        left = self.remaining()
        if left is not None and left < timeout:
            if left <= 0:
                raise DeadlinePassed(f"{slug}: not run, the session's deadline has passed")
            timeout, cause = left, "the session's deadline"
        cmd += ["--faulthandler-after", f"{max(1.0, timeout - DUMP_BEFORE_TIMEOUT):.0f}"]
        folder = self._log_folder or os.path.join(self.log_dir, "adhoc")
        os.makedirs(folder, exist_ok=True)
        log_path = os.path.join(folder, slug + ".log")
        self.worker_logs[slug] = log_path
        t0 = time.perf_counter()
        try:
            with open(log_path, "w", encoding="utf-8") as log_fh:
                proc = subprocess.run(cmd, env=self._env(), stdout=log_fh, stderr=subprocess.STDOUT, text=True,
                                      timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            self.seconds[slug] = time.perf_counter() - t0
            self.timed_out.append(slug)
            raise RuntimeError(f"{slug}: stopped after {timeout / 60:.1f} min ({cause}); "
                               f"its log and stacks: {log_path}") from None
        self.seconds[slug] = time.perf_counter() - t0
        if not os.path.exists(out):
            tail = (_tail(log_path) or getattr(proc, "stderr", None) or getattr(proc, "stdout", None) or "")[-1500:]
            raise RuntimeError(f"{slug}: the strategy run wrote no book (exit {proc.returncode}):\n{tail}")
        with open(out, encoding="utf-8") as fh:
            payload = json.load(fh)
        if payload.get("fresh"):
            self.fresh[slug] = payload["fresh"]
        if payload.get("error"):
            os.remove(out)                          # not cached: the next run tries again
            if payload.get("stale"):
                stale = payload["stale"]
                self.stale[slug] = dict(stale)
                raise StaleData(f"{slug}: {len(stale)} symbol(s) still stale after the fresh-price top-up "
                                "(nothing is proposed):\n" + "\n".join(f"  {s}: {why}" for s, why in stale.items()))
            raise RuntimeError(f"{slug}: {payload['error']}")
        return payload

    def _fresh_config(self) -> dict:
        return dict(self.meta.fresh_config(), sources=list(self.fresh_sources))

    def collect_ib(self, session: str | None) -> dict:
        """The IB pre-collection of ``session`` (once per session and provider): the union of
        the symbols the strategies are expected to load (``ib_prices.universe``) asked on one
        read-only connection, written to the session's cache. An IB that cannot be reached is
        a warning: the external source then serves every symbol."""
        if "ibkr" not in self.fresh_sources:
            return {}
        from .fresh import last_close_session
        from .ib_prices import IBDailyPrices, universe

        session = session or last_close_session()
        if self._ib_session == session:
            return self.ib_stats
        self._ib_session = session
        extra = sorted({"SPY"} | {sub.symbol for sub in self.meta.substitutes.values() if sub.kind == "etf"}
                       | set(self.meta.index_proxies.values()))
        wanted = universe(self.fresh_cache, session, self.cache_dir, [s.slug for s in self.meta.sleeves], extra,
                          folders=self.source_folders)
        t0 = time.perf_counter()
        try:
            if self.ib_factory is not None:
                collector = self.ib_factory(session, self.fresh_cache, config=self.ib_config, **self.ib)
            else:
                collector = IBDailyPrices(self.fresh_cache, session, host=self.ib.get("host", "127.0.0.1"),
                                          port=int(self.ib.get("port", 4002)), config=self.ib_config,
                                          account_client_id=self.ib.get("account_client_id"), log=self.log)
            self.ib_stats = dict(collector.collect(wanted))
        except Exception as exc:  # noqa: BLE001 - the next source takes over, said in the warnings
            msg = f"IB prices not collected ({type(exc).__name__}: {exc}): {self.source_label} serves every symbol"
            self.log(f"[prices] {msg}")
            self.warnings.append(msg)
            self.ib_stats = {"error": f"{type(exc).__name__}: {exc}"}
        self.ib_stats.setdefault("seconds", round(time.perf_counter() - t0, 1))
        self.ib_stats["candidates"] = len(wanted)
        return self.ib_stats

    def collect_kraken(self, session: str | None) -> dict:
        """The Kraken pre-collection of ``session`` (public data, once per session): the crypto
        symbols the strategies are expected to load, written to the session's cache. Kraken
        unreachable is a warning: the next source listed serves them."""
        if "kraken" not in self.fresh_sources:
            return {}
        from .fresh import last_close_session
        from .ib_prices import universe
        from .kraken_prices import KrakenDailyPrices

        session = session or last_close_session()
        if self._kraken_session == session:
            return self.kraken_stats
        self._kraken_session = session
        wanted = universe(self.fresh_cache, session, self.cache_dir, [s.slug for s in self.meta.sleeves],
                          folders=self.source_folders)
        try:
            collector = (self.kraken_factory(session, self.fresh_cache) if self.kraken_factory is not None
                         else KrakenDailyPrices(self.fresh_cache, session, log=self.log))
            self.kraken_stats = dict(collector.collect(wanted))
        except Exception as exc:  # noqa: BLE001 - the next source takes over, said in the warnings
            msg = f"Kraken prices not collected ({type(exc).__name__}: {exc})"
            self.log(f"[prices] {msg}")
            self.warnings.append(msg)
            self.kraken_stats = {"error": f"{type(exc).__name__}: {exc}"}
        return self.kraken_stats

    def price_report(self) -> dict:
        """Who served the fresh prices of the last ``books()`` (unique symbols over the
        sleeves): IB, Kraken, the external source, stale; and the IB collection's statistics."""
        from .ib_prices import summarize

        served: dict[str, set] = {"ibkr": set(), "kraken": set(), **({self.source: set()} if self.source else {})}
        stale: set = set()
        fallbacks: dict[str, str] = {}
        cross: dict[str, dict] = {}
        public: dict[str, dict] = {}
        public_alerts: dict[str, str] = {}
        for fresh in self.fresh.values():
            for src, syms in (fresh.get("served") or {}).items():
                served.setdefault(src, set()).update(syms)
            stale.update(fresh.get("stale") or {})
            fallbacks.update(fresh.get("ib_fallbacks") or {})
            cross.update(fresh.get("crosscheck") or {})
            public.update(fresh.get("public") or {})
            public_alerts.update(fresh.get("public_alerts") or {})
        out = summarize(served, stale, source=self.source, label=self.source_label)
        gaps = sorted((abs(v["gap"]), s) for s, v in cross.items() if isinstance(v.get("gap"), (int, float)))
        out.update(sources=list(self.fresh_sources), ib=dict(self.ib_stats), kraken=dict(self.kraken_stats),
                   ib_fallbacks=len([s for s in fallbacks if s in served.get(self.source or "", set()) | stale]),
                   crosscheck={"n": len(gaps), "max": (gaps[-1][1], gaps[-1][0]) if gaps else None,
                               "over_0.5%": [s for g, s in gaps if g > 0.005]},
                   public_series={s: {k: v.get(k) for k in ("source", "series", "status", "anchor", "last_after", "factor",
                                                             "median_gap", "max_gap", "yield_gap_bp", "reason")}
                                  for s, v in sorted(public.items())},
                   public_alerts=dict(sorted(public_alerts.items())))
        return out

    def _note_stale(self, slug: str, payload: dict) -> None:
        """A sleeve's books that came with stale symbols (not strict): listed, kept."""
        if payload.get("stale"):
            self.stale[slug] = dict(payload["stale"])
            self.stale_info[slug] = {k: dict(v) for k, v in (payload.get("stale_info") or {}).items()}
            self.log(f"[prices] {slug}: {len(self.stale[slug])} symbol(s) still stale, left to the "
                     f"stale-symbol policy ({self.meta.stale_symbol_policy}): " + ", ".join(sorted(self.stale[slug])))

    def _note_fresh(self, slug: str, fresh: dict) -> None:
        served = fresh.get("served") or {}
        label = fresh.get("source_label") or self.source_label
        by = (f", {len(served.get('ibkr', []))} from IB, {len(served.get(self.source or '', []))} from {label}"
              if served.get("ibkr") else "")
        msg = (f"[prices] {slug}: {fresh['filled']} symbol(s) completed to {fresh['last']} "
               f"({fresh['requests']} {label} request(s){by}), largest gap of the chain factor "
               f"{(fresh['max_spread'] or 0.0):.3%}")
        self.log(msg)
        if fresh.get("partial_last_bars"):
            self.warnings.append(f"{slug}: the dataset's last bar differed from {label}'s by more than "
                                 "0.5% (a partial bar, replaced): " + ", ".join(fresh["partial_last_bars"][:20]))

    def prices(self, symbols: list[str], start: str, end: str) -> dict[str, dict[str, tuple[float, float]]]:
        """Daily ``(open, close)`` of ``symbols`` from the PWB datasets, ``{symbol: {date: ...}}``
        (the substitutes of indices that no sleeve holds); completed from the fresh-price sources
        like the strategies' loads when fresh prices are on."""
        folder = os.path.join(self.cache_dir, "prices")
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, f"{'_'.join(symbols)}_{start}_{end}{'-fresh' if self.fresh_prices else ''}.json")
        if not os.path.exists(out):
            cmd = [self.python, "-m", "tradewind.live.daily.pwb_prices", out, ",".join(symbols),
                   "--start", start, "--end", end]
            if self.fresh_prices:
                cmd += ["--fresh-prices", self.fresh_cache, "--session", end,
                        "--fresh-config", json.dumps(self._fresh_config())]
            proc = subprocess.run(cmd, env=self._env(), capture_output=True, text=True, timeout=1800, check=False)
            if not os.path.exists(out):
                raise RuntimeError(f"prices of {symbols}: nothing written (exit {proc.returncode}): "
                                   f"{(proc.stderr or proc.stdout or '')[-800:]}")
        with open(out, encoding="utf-8") as fh:
            payload = json.load(fh)
        if payload.get("error"):
            os.remove(out)
            raise RuntimeError(f"prices of {symbols}: {payload['error']}")
        return {sym: {d: (float(v[0]), float(v[1])) for d, v in rows.items()}
                for sym, rows in payload.get("prices", {}).items()}

    def books(self, as_of: str | None = None, last_n: int = 2, *, until: str | None = None
              ) -> dict[str, dict[str, SleeveBook]]:
        until = until or as_of
        tag = until or f"latest-{_dt.date.today().isoformat()}"
        if self.fresh_prices:
            tag += "-fresh"                         # books on the monthly data are not these
        folder = os.path.join(self.cache_dir, tag)
        os.makedirs(folder, exist_ok=True)
        self._log_folder = os.path.join(self.log_dir, tag)
        out: dict[str, dict[str, SleeveBook]] = {}
        self.errors, self.stale, self.stale_info, self.universe_last = {}, {}, {}, {}
        self.not_run, self.timed_out, self.done = [], [], []
        self.fresh = {}
        if "ibkr" in self.fresh_sources:
            self.collect_ib(until)
        if "kraken" in self.fresh_sources:
            self.collect_kraken(until)
        failures: list[BaseException] = []
        for sleeve in self.meta.sleeves:
            try:
                out[sleeve.slug] = self._one(sleeve, folder, as_of, last_n, until)
                self.done.append(sleeve.slug)
            except DeadlinePassed as exc:
                self.errors[sleeve.slug] = str(exc)
                self.not_run.append(sleeve.slug)
                failures.append(exc)
                self.log(f"[signal] {sleeve.slug}: NOT RUN (the session's deadline has passed)")
            except (StaleData, RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
                # the next sleeves still run: one run lists every sleeve in error, and their
                # books are cached for the rerun
                self.errors[sleeve.slug] = str(exc).splitlines()[0][:500]
                failures.append(exc)
                self.log(f"[signal] {sleeve.slug}: ERROR {self.errors[sleeve.slug]}")
        if failures:
            text = "\n".join(str(e) for e in failures)
            strict = any(isinstance(e, StaleData) for e in failures) and self.meta.stale_symbol_policy == "block"
            if self.meta.sleeve_error_policy == "skip" and not strict:
                # the runner sets the sleeves in error aside (self.errors) and proposes the
                # others, unless they weigh too much (sleeve_error_max_weight)
                return out
            if all(isinstance(e, StaleData) for e in failures):
                raise StaleData(text)
            raise RuntimeError(f"{len(failures)} sleeve(s) in error (nothing is proposed):\n{text}")
        return out

    def _one(self, sleeve, folder: str, as_of: str | None, last_n: int, until: str | None
             ) -> dict[str, SleeveBook]:
        path = sleeve.strategy_path(self.papers_dir)
        target = os.path.join(folder, sleeve.slug + ".json")
        payload = None
        if os.path.exists(target):
            with open(target, encoding="utf-8") as fh:
                payload = json.load(fh)
            if payload.get("error") or _behind(payload, until):
                payload = None                      # the data may have caught up since: run again
            elif any("outside" not in b for b in payload.get("books", [])):
                payload = None                      # written before the books said what is outside
        cached = payload is not None
        if cached and self.fresh_prices and payload.get("fresh"):
            self.fresh[sleeve.slug] = payload["fresh"]
        if payload is None:
            if not os.path.exists(path):
                raise FileNotFoundError(f"{sleeve.slug}: no strategy file at {path}")
            self.log(f"[signal] {sleeve.slug} ...")
            payload = self.run_one(sleeve.slug, path, target, since=since_for(until, last_n),
                                   last_n=last_n + 5, until=until)
            if _behind(payload, until):
                os.remove(target)                   # not cached: the next run tries again
        if self.fresh_prices and payload.get("fresh"):
            self._note_fresh(sleeve.slug, payload["fresh"])
        self._note_stale(sleeve.slug, payload)
        if payload.get("universe_last"):            # absent: no universe, or a book cached before
            self.universe_last[sleeve.slug] = str(payload["universe_last"])[:10]
        history = {b["date"]: SleeveBook.from_dict(b) for b in payload["books"]}
        last = max(history) if history else "none"
        self.log(f"[signal] {sleeve.slug}: last close {last}"
                 + (" (cached)" if cached else f" in {self.seconds.get(sleeve.slug, 0):.0f} s"))
        return _cut(history, as_of, last_n)


def _tail(path: str, size: int = 4000) -> str:
    """The end of a worker's log ("" when it cannot be read)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


class ReplayProvider:
    """Serve past closes from one run per strategy up to ``until`` (``last_n`` closes)."""

    def __init__(self, inner, until: str | None, last_n: int):
        self.inner = inner
        self.until = until
        self.last_n = last_n
        self._history: dict[str, dict[str, SleeveBook]] | None = None

    @property
    def history(self) -> dict[str, dict[str, SleeveBook]]:
        if self._history is None:
            if isinstance(self.inner, PwbProvider):
                self._history = self.inner.books(self.until, self.last_n, until=self.until)
            else:
                self._history = self.inner.books(self.until, self.last_n)
        return self._history

    @property
    def stale(self) -> dict:
        """The inner provider's stale symbols by sleeve (none for one that has no fresh prices)."""
        return getattr(self.inner, "stale", None) or {}

    @property
    def stale_info(self) -> dict:
        return getattr(self.inner, "stale_info", None) or {}

    @property
    def universe_last(self) -> dict:
        """The inner provider's last date of each sleeve's point-in-time universe."""
        return getattr(self.inner, "universe_last", None) or {}

    @property
    def errors(self) -> dict:
        errors = getattr(self.inner, "errors", None)
        return errors if isinstance(errors, dict) else {}

    def prices(self, symbols, start, end):
        loader = getattr(self.inner, "prices", None)
        if loader is None:
            raise RuntimeError("this provider loads no prices")
        return loader(symbols, start, end)

    def dates(self) -> list[str]:
        """The closes every strategy has a book for, oldest first."""
        sets = [set(h) for h in self.history.values()]
        return sorted(set.intersection(*sets)) if sets else []

    def books(self, as_of: str | None = None, last_n: int = 2) -> dict[str, dict[str, SleeveBook]]:
        return {slug: _cut(h, as_of, last_n) for slug, h in self.history.items()}


__all__ = ["DUMP_BEFORE_TIMEOUT", "DeadlinePassed", "EngineProvider", "PwbProvider", "ReplayProvider", "parse_sources", "since_for"]
