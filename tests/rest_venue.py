"""What the in-memory venues of the REST broker tests share: a response builder, a scripted
transport, and the base of a contract harness (``broker_contract.py``).

A broker's test module writes its ``Venue`` (a transport answering that broker's documented
shapes from memory) and a harness subclass naming the adapter, the secrets and the production
URL; everything else is here.
"""

from __future__ import annotations

import json
import urllib.parse

from tradewind.live.messages import OrderRequest
from tradewind.live.rest import HttpResponse

#: where the venues' fixtures start (2026-12-10T00:00:00Z)
SINCE_NS = 1_796_860_800 * 1_000_000_000


def ok(body, status=200, headers=None) -> HttpResponse:
    return HttpResponse(status, body if isinstance(body, str) else json.dumps(body), headers or {})


class Script:
    """A transport that plays ``steps`` in order (a response, or an exception to raise); the last
    step repeats. It records ``(method, url, headers, body)``."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls: list[tuple[str, str, dict, bytes | None]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body))
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step

    @property
    def paths(self) -> list[tuple[str, str]]:
        return [(m, urllib.parse.urlsplit(u).path) for m, u, _h, _b in self.calls]

    def count(self, method: str) -> int:
        return [m for m, _ in self.paths].count(method)


class BaseVenue:
    """The switches every venue offers the contract (``reject_next`` and the rest)."""

    def __init__(self):
        self.requests: list[tuple[str, str]] = []
        self.posted: list[str] = []
        self._reject: str | None = None
        self._net: bool | None = None
        self._throttle: int | None = None
        self._echo = False

    def take_throttle(self):
        """A 429 to answer now (and only once), or ``None``."""
        if self._throttle is None:
            return None
        retry, self._throttle = self._throttle, None
        return retry


class BaseHarness:
    """The contract's harness. A subclass sets ``secrets``, ``real_hosts``, ``paper_url``,
    ``live_url``, ``host`` (a substring of every URL the adapter may call) and ``symbol``, and
    writes ``make_venue()``, ``make_adapter(base_url)``, ``fill``, ``cancel_at_venue``."""

    secrets: tuple[str, ...] = ()
    real_hosts: tuple[str, ...] = ()
    paper_url = live_url = host = ""
    symbol = "AAPL"

    def __init__(self, *, live=False, environ=None, limits=None, base_url=None, **kw):
        self.venue = self.make_venue()
        self.slept: list[float] = []
        self.environ = {} if environ is None else environ
        self.limits = limits
        self.live = live
        # the venues' fixtures are stamped 2026-12-11: a ``since`` left to the wall clock (a week back) drifts
        # past them and the full-sync tests fail from 2026-12-18 on; a fixed one does not
        self.kw = {"poll_every": 0.0, "since": SINCE_NS, **kw}
        self.adapter = self.make_adapter(base_url or self.paper_url)

    def make_venue(self):                       # pragma: no cover - overridden
        raise NotImplementedError

    def make_adapter(self, base_url):           # pragma: no cover - overridden
        raise NotImplementedError

    @property
    def requests(self):
        return [(m, u) for m, u in self.venue.requests if self.host in u]

    def production(self, live, environ):
        self.live, self.environ = live, environ
        return self.make_adapter(self.live_url)

    def request(self, client_id, quantity, **fields):
        return OrderRequest(client_id, fields.pop("symbol", self.symbol), float(quantity), **fields)

    def orders_sent(self):
        return list(self.venue.posted)

    def reject_next(self, text):
        self.venue._reject = text

    def break_network_on_next_order(self, still_accepted):
        self.venue._net = still_accepted

    def throttle_next_read(self, retry_after):
        self.venue._throttle = retry_after

    def make_failures_echo_secrets(self):
        self.venue._echo = True
