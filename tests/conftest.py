"""The shared REST toolkit's default transport never reaches the network in a test: its opener
fails. (A test of it gives the client a fake transport. ``urlopen`` itself is left alone here:
other modules' tests run a local server through it; ``broker_contract.py`` fails it too.)"""

from __future__ import annotations

import pytest

from tradewind.live import rest


@pytest.fixture(autouse=True)
def _no_rest_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test reached the network through tradewind.live.rest's transport")

    monkeypatch.setattr(rest._OPENER, "open", refuse)
