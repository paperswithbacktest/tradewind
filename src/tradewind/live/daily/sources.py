"""Daily-bars sources for the fresh prices: the interface, and how a source is found.

The fresh prices (``fresh.py``) are served, symbol by symbol, by the bars the run collected
itself (``ibkr``: IB's, ``ib_prices.py``; ``kraken``: Kraken's public data, for crypto), then
by **one** external daily-bars source when one is listed in ``fresh_prices`` /
``--fresh-prices``. Tradewind talks to no data provider itself. It ships one external source,
``pwb`` (``pwb_source.py``: the PWB data API, with the account's ``PWB_API_KEY``; the data API
asks its own provider). Another source is a separate package that implements ``DailySource``
and makes itself known

* by an entry point of the group ``tradewind.price_sources`` (``name = "package.module:Factory"``
  in the package's ``pyproject.toml``): installing the package is enough, and ``name`` is what
  ``fresh_prices`` lists; or
* by the environment variable ``TRADEWIND_PRICE_SOURCE``: ``name=package.module:Factory``
  (several separated by commas; a bare ``package.module:Factory`` takes the factory's ``name``
  attribute). It is read by the run and by the strategies' workers (they inherit the
  environment), and wins over an entry point of the same name; or
* by ``register(name, factory)`` in the process (tests).

Without one, the symbols that IB / Kraken / the public series do not serve stay stale
(``fresh.py``), as before with no source listed.

**The factory** is called ``factory(cache_dir, session, *, log=print, grace={...}, **kwargs)``
in every worker and returns a ``DailySource``. ``grace`` is the meta-portfolio's whole
``fresh_close_grace`` table: ``source_grace`` gives the source its own (the keys prefixed with
``source_`` override the others for it alone). An optional ``check()`` on the factory (a
class's static or class method) is called once by the run's parent process before any strategy
runs, and raises ``RuntimeError`` when the source cannot work (missing credentials): the run
stops there, as it would on a bad option. The source reads its own credentials; Tradewind never
sees them.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

import pandas as pd

ENTRY_POINT_GROUP = "tradewind.price_sources"
SOURCE_ENV = "TRADEWIND_PRICE_SOURCE"
#: the sources Tradewind collects itself (``ib_prices.py``, ``kraken_prices.py``)
BUILTIN_SOURCES = ("ibkr", "kraken")
#: the prefix of the ``fresh_close_grace`` keys meant for the external source alone
GRACE_PREFIX = "source_"
#: the external sources shipped with Tradewind (a package, ``TRADEWIND_PRICE_SOURCE`` or
#: ``register`` of the same name wins over them)
SHIPPED_SOURCES = {"pwb": "tradewind.live.daily.pwb_source:PwbDaily"}

_registered: dict[str, Callable[..., Any]] = {}


class FetchError(RuntimeError):
    """A source could not be read for a symbol (network, throttle, refused request)."""


@runtime_checkable
class DailySource(Protocol):
    """What ``FreshPrices`` asks of an external daily-bars source.

    ``daily`` and ``cached`` return ``date, open, high, low, close, adj_close, volume`` (dates as
    ISO strings, oldest first; ``adj_close`` equal to ``close`` where the source has no adjusted
    close), without a bar of the session that is not final yet (``ib_prices.drop_unfinished``).
    """

    name: str                       # the name ``fresh_prices`` lists, and the key of ``served``
    label: str                      # how the run's messages name it
    calls: int                      # requests made in this process

    def daily(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """The recent bars of ``symbol`` (``kind``: ``equity``, ``fx`` or ``crypto``), or None
        when the source does not know it; raises ``FetchError`` when it could not be read."""

    def cached(self, kind: str, symbol: str) -> pd.DataFrame | None:
        """The bars already at hand for ``symbol``, or None; never asks the source."""

    def listing(self) -> dict[str, dict]:
        """``{symbol: row}``, ``row`` with ``state`` (``active`` / ``delisted``),
        ``delistingDate``, ``ipoDate`` and ``name``: why a stock is stale. ``{}`` when the source
        has no such list."""


def source_grace(grace: Mapping | None, prefixes: tuple[str, ...] = (GRACE_PREFIX,)) -> dict:
    """The source's own ``fresh_close_grace``: the plain keys, overridden by the keys with one
    of ``prefixes`` (prefix removed); ``{"equity": 15, "source_equity": 60}`` -> ``{"equity": 60}``."""
    grace = dict(grace or {})
    out = {k: v for k, v in grace.items() if not any(k.startswith(p) for p in prefixes)}
    for p in prefixes:
        out.update({k[len(p):]: v for k, v in grace.items() if k.startswith(p)})
    return out


def register(name: str, factory: Callable[..., Any] | None) -> None:
    """Make ``factory`` the source ``name`` in this process (None: forget it)."""
    if factory is None:
        _registered.pop(name.lower(), None)
    else:
        _registered[name.lower()] = factory


def _load(spec: str) -> Callable[..., Any]:
    module, _, attr = spec.strip().partition(":")
    if not module or not attr:
        raise ValueError(f"{SOURCE_ENV}: {spec!r} is not 'package.module:Factory'")
    obj: Any = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def _from_env() -> dict[str, str | Callable[..., Any]]:
    out: dict[str, str | Callable[..., Any]] = {}
    for item in (os.environ.get(SOURCE_ENV) or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, eq, spec = item.partition("=")
        if eq:
            out[name.strip().lower()] = spec.strip()
        else:
            factory = _load(item)
            out[str(getattr(factory, "name", item.rpartition(":")[2])).lower()] = factory
    return out


def _entry_points() -> dict[str, Any]:
    from importlib.metadata import entry_points

    try:
        found = entry_points(group=ENTRY_POINT_GROUP)
    except TypeError:  # Python 3.10a: the dict interface
        found = entry_points().get(ENTRY_POINT_GROUP, [])  # type: ignore[attr-defined]
    return {ep.name.lower(): ep for ep in found}


def available() -> list[str]:
    """The names of the external sources this process can use."""
    return sorted(set(_registered) | set(_from_env()) | set(_entry_points()) | set(SHIPPED_SOURCES))


def resolve(name: str) -> Callable[..., Any]:
    """The factory of the source ``name``: registered in the process, else
    ``TRADEWIND_PRICE_SOURCE``, else an entry point, else a source shipped with Tradewind
    (``SHIPPED_SOURCES``). Raises ``ValueError`` when none has it."""
    key = name.lower()
    if key in _registered:
        return _registered[key]
    env = _from_env()
    if key in env:
        found = env[key]
        return _load(found) if isinstance(found, str) else found
    eps = _entry_points()
    if key in eps:
        return eps[key].load()
    if key in SHIPPED_SOURCES:
        return _load(SHIPPED_SOURCES[key])
    raise ValueError(f"no daily-bars source named {name!r} is installed: install the package that provides it "
                     f"(entry point group {ENTRY_POINT_GROUP}) or set {SOURCE_ENV}=name=package.module:Factory")


def external(sources) -> str | None:
    """The external source among ``sources`` (the names that are not ``BUILTIN_SOURCES``), or
    None; more than one is a ``ValueError``."""
    names = [s for s in (sources or ()) if s not in BUILTIN_SOURCES]
    if len(names) > 1:
        raise ValueError(f"fresh_prices lists one external daily-bars source at most, not {names}")
    return names[0] if names else None


def label_of(factory: Any, name: str) -> str:
    return str(getattr(factory, "label", None) or name)


__all__ = ["BUILTIN_SOURCES", "ENTRY_POINT_GROUP", "GRACE_PREFIX", "SHIPPED_SOURCES", "SOURCE_ENV", "DailySource",
           "FetchError", "available", "external", "label_of", "register", "resolve", "source_grace"]
