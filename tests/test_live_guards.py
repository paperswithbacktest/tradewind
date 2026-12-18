"""The double lock of production, for every REST adapter at once.

A production endpoint needs ``live=True`` **and** ``TRADEWIND_<BROKER>_LIVE=1``; neither alone is enough,
a ``0`` or an empty variable is not ``1``, and an endpoint that is neither the broker's paper nor its
production URL is refused unarmed. (Each adapter's own contract suite also connects with these
combinations; this file puts them side by side so that a new adapter cannot forget the lock.)
"""

from __future__ import annotations

import importlib

import pytest

from tradewind.live.adapter import AdapterError

#: (module, name of its ``ModeGuard``); Bitfinex's key guard (a paper sub-account's key) adds to its URL guard
ADAPTERS = [
    ("alpaca", "GUARD"), ("tradestation", "GUARD"), ("webull", "GUARD"), ("public", "GUARD"), ("tradier", "GUARD"),
    ("binance", "GUARD"), ("coinbase", "GUARD"), ("bybit", "GUARD"), ("tastytrade", "GUARD"),
    ("bitfinex", "URL_GUARD"), ("dydx", "GUARD"),
]


@pytest.fixture(params=ADAPTERS, ids=[a[0] for a in ADAPTERS])
def guard(request):
    name, attr = request.param
    return getattr(importlib.import_module(f"tradewind.live.{name}"), attr)


def test_the_environment_variable_is_named_after_the_broker(guard):
    assert guard.env_name == f"TRADEWIND_{guard.broker.upper()}_LIVE"


def test_production_is_refused_unless_both_keys_are_given(guard):
    env = {guard.env_name: "1"}
    for url in guard.live_urls:
        for live, environ in ((False, {}), (True, {}), (False, env), (True, {guard.env_name: "0"}),
                              (True, {guard.env_name: ""}), (True, {guard.env_name: "true"}),
                              (True, {guard.env_name: "yes"})):
            with pytest.raises(AdapterError):
                guard.check(url, live, environ)
        assert guard.check(url, True, env) is True


def test_paper_needs_no_key_and_is_never_live(guard):
    for url in guard.paper_urls:
        for live, environ in ((False, {}), (True, {guard.env_name: "1"})):
            assert guard.check(url, live, environ) is False


def test_an_unknown_endpoint_is_refused_unless_armed(guard):
    for live, environ in ((False, {}), (True, {}), (False, {guard.env_name: "1"})):
        with pytest.raises(AdapterError):
            guard.check("https://example.invalid/v1", live, environ)


def test_a_trailing_slash_does_not_open_production(guard):
    for url in guard.live_urls:
        with pytest.raises(AdapterError):
            guard.check(url + "/", False, {})
