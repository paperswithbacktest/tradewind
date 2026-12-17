"""Known upstream defects of the optional tear-sheet libraries: a one-time UserWarning."""

from __future__ import annotations

import importlib.metadata as md

import pytest

from tradewind import tearsheets as ts


def _patched(monkeypatch, versions: dict[str, str]):
    def version(name: str) -> str:
        if name in versions:
            return versions[name]
        raise md.PackageNotFoundError(name)

    monkeypatch.setattr(ts.metadata, "version", version)
    monkeypatch.setattr(ts, "_warned", set())


def test_version_tuple():
    assert ts._version_tuple("0.10.3") == (0, 10, 3)
    assert ts._version_tuple("0.10.3.post1") == (0, 10, 3)
    assert ts._version_tuple("0.10.4") > (0, 10, 3)


def test_warns_once_for_an_affected_version(monkeypatch):
    _patched(monkeypatch, {"pyfolio-reloaded": "0.10.3", "empyrical-reloaded": "0.7.3"})
    with pytest.warns(UserWarning, match="pyfolio-reloaded 0.10.3") as record:
        ts._warn_known_defects("pyfolio-reloaded", "empyrical-reloaded")
    assert len(record) == 2
    with _no_warning():
        ts._warn_known_defects("pyfolio-reloaded", "empyrical-reloaded")


def test_silent_for_a_fixed_or_missing_version(monkeypatch, recwarn):
    _patched(monkeypatch, {"pyfolio-reloaded": "0.10.4"})
    ts._warn_known_defects("pyfolio-reloaded", "empyrical-reloaded", "alphalens-reloaded")
    assert len(recwarn) == 0


class _no_warning:
    def __enter__(self):
        import warnings
        self._ctx = warnings.catch_warnings(record=True)
        self.record = self._ctx.__enter__()
        warnings.simplefilter("always")
        return self

    def __exit__(self, *exc):
        self._ctx.__exit__(*exc)
        assert len(self.record) == 0
        return False
