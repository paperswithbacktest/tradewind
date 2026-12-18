"""Validation of an adapter's traffic against the broker's published OpenAPI specification.

The specifications are public files (``tools/fetch_broker_specs.py`` downloads them and prints
their SHA-256; nothing is read that needs an account). They are not vendored: a test that needs
one is skipped when the file is absent (``TRADEWIND_SPEC_DIR``, default ``tests/specs``), and the
tests that use this module need ``openapi-core`` (``pip install openapi-core``), which is not a
dependency of the package.

``SpecChecker.request`` / ``.response`` raise ``AssertionError`` with the validator's own words, so
a request an adapter builds that the specification would refuse (a wrong parameter, a missing
header, a field of the wrong type) fails a test instead of reaching a broker.
"""

from __future__ import annotations

import json
import os
import urllib.parse

import pytest

SPEC_DIR = os.environ.get("TRADEWIND_SPEC_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "specs")


_SPECS: dict = {}


def load_spec(name: str) -> dict:
    if name in _SPECS:
        return _SPECS[name]
    path = os.path.join(SPEC_DIR, name)
    if not os.path.exists(path):
        pytest.skip(f"{name} not in {SPEC_DIR} (python tools/fetch_broker_specs.py)", allow_module_level=True)
    with open(path, encoding="utf-8") as fh:
        _SPECS[name] = json.load(fh)
    return _SPECS[name]


_APIS: dict = {}


class SpecChecker:
    """``host_map``: ``{host the adapter uses: host the specification names}`` (a simulator whose
    specification is the production one)."""

    def __init__(self, spec: dict, host_map: dict[str, str] | None = None,
                 element_schemas: dict[str, str] | None = None, object_schemas: dict[tuple[str, str], str] | None = None):
        pytest.importorskip("openapi_core")
        from openapi_core import OpenAPI

        self.spec = spec
        if id(spec) not in _APIS:                       # building the validator of a 300 kB file takes seconds
            try:
                _APIS[id(spec)] = OpenAPI.from_dict(spec)
            except Exception:  # noqa: BLE001 - TradeStation's file is not a valid OpenAPI document
                from openapi_core import Config

                _APIS[id(spec)] = OpenAPI.from_dict(spec, config=Config(spec_validator_cls=None))
        self.api = _APIS[id(spec)]
        self.host_map = host_map or {}
        #: ``{path prefix: schema name}``: a 2xx list whose items are checked one by one against
        #: that schema, where the specification's own ``oneOf`` is ambiguous (an Alpaca fill
        #: activity is valid under both of its branches, which ``oneOf`` forbids)
        self.element_schemas = element_schemas or {}
        #: ``{(method, path): schema name}``: a 2xx answer checked as one object against that schema, where
        #: the specification's own response schema contradicts its own example (TradeStation's Place Order
        #: declares an array and shows an object)
        self.object_schemas = object_schemas or {}
        self.seen: list[tuple[str, str, int | None]] = []     # (method, path template-less path, status)

    def _target(self, url: str):
        parts = urllib.parse.urlsplit(url)
        host = self.host_map.get(parts.netloc, parts.netloc)
        args: dict = {}
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            args.setdefault(k, []).append(v)
        return f"{parts.scheme}://{host}", parts.path, args

    def _request(self, method: str, url: str, headers: dict, body: bytes | None):
        from openapi_core.testing import MockRequest

        host_url, path, args = self._target(url)
        lowered = {k: v for k, v in headers.items()}
        mimetype = lowered.get("Content-Type", "application/json").split(";")[0]
        return MockRequest(host_url, method.lower(), path, args=args or None, headers=lowered,
                           data=body, content_type=mimetype)

    def request(self, method: str, url: str, headers: dict, body: bytes | None) -> None:
        from openapi_core.exceptions import OpenAPIError

        try:
            self.api.validate_request(self._request(method, url, headers, body))
        except OpenAPIError as exc:
            raise AssertionError(f"{method} {url} body={body!r}: {_why(exc)}") from None
        self.seen.append((method, urllib.parse.urlsplit(url).path, None))

    def response(self, method: str, url: str, headers: dict, body: bytes | None, status: int, text: str,
                 resp_headers: dict | None = None) -> None:
        from openapi_core.exceptions import OpenAPIError
        from openapi_core.testing import MockResponse

        path = urllib.parse.urlsplit(url).path
        if (method.upper(), path) in self.object_schemas and 200 <= status < 300:
            self._object(self.object_schemas[(method.upper(), path)], text, f"{status} answer to {method} {url}")
            return
        for prefix, name in self.element_schemas.items():
            if path.startswith(prefix) and 200 <= status < 300:
                self._elements(name, text, f"{status} answer to {method} {url}")
                return
        resp = MockResponse(text.encode(), status_code=status, headers=dict(resp_headers or {}),
                            content_type=(resp_headers or {}).get("Content-Type", "application/json"))
        try:
            self.api.validate_response(self._request(method, url, headers, body), resp)
        except OpenAPIError as exc:
            raise AssertionError(f"{status} answer to {method} {url}: {_why(exc)}") from None

    def _object(self, name: str, text: str, where: str) -> None:
        import jsonschema

        schema = {"$ref": f"#/components/schemas/{name}", "components": self.spec["components"]}
        errors = sorted(jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
                        .iter_errors(json.loads(text)), key=lambda e: list(e.path))
        assert not errors, f"{where}: {errors[0].message}"

    def _elements(self, name: str, text: str, where: str) -> None:
        import jsonschema

        schema = {"$ref": f"#/components/schemas/{name}", "components": self.spec["components"]}
        validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
        rows = json.loads(text)
        assert isinstance(rows, list), f"{where}: not a list"
        for i, row in enumerate(rows):
            errors = sorted(validator.iter_errors(row), key=lambda e: list(e.path))
            assert not errors, f"{where}: item {i}: {errors[0].message}"

    def response_of(self, method: str, url: str, status: int, text: str, headers: dict | None = None,
                    resp_headers: dict | None = None) -> None:
        self.response(method, url, headers or {}, None, status, text, resp_headers)


def _why(exc: Exception) -> str:
    """The deepest validation message of an openapi-core error."""
    seen: list[str] = []
    cur: BaseException | None = exc
    while cur is not None and len(seen) < 6:
        seen.append(f"{type(cur).__name__}: {cur}")
        cur = cur.__cause__
    return " <- ".join(seen)[:1500]


class RecordingTransport:
    """Wraps a transport (an in-memory venue's, or a real one): every request is validated
    against the specification before it is answered, and every answer after. Violations are
    collected, not raised, so one run reports all of them (``assert_clean``)."""

    def __init__(self, inner, checker: SpecChecker, *, check_responses: bool = True, hosts: tuple[str, ...] = ()):
        self.inner, self.checker, self.check_responses = inner, checker, check_responses
        self.hosts = hosts                      # when given, only these hosts are in the specification
        self.requests: list[tuple[str, str, dict, bytes | None]] = []
        self.violations: list[str] = []
        #: statuses the specification does not document (a 429, a 5xx, a 401): not violations, but listed
        self.undocumented: list[tuple[str, str, int]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append((method, url, dict(headers), body))
        if self.hosts and urllib.parse.urlsplit(url).netloc not in self.hosts:
            return self.inner(method, url, headers, body, timeout)          # not in the specification (a token endpoint)
        try:
            self.checker.request(method, url, headers, body)
        except AssertionError as exc:
            self.violations.append(f"REQUEST {exc}")
        out = self.inner(method, url, headers, body, timeout)
        status, text = out[0], out[1]
        rh = dict(out[2]) if len(out) > 2 and out[2] else {}
        if self.check_responses:
            try:
                self.checker.response(method, url, headers, body, int(status), text, rh)
            except AssertionError as exc:
                if "Unknown response http status" in str(exc):
                    self.undocumented.append((method, urllib.parse.urlsplit(url).path, int(status)))
                else:
                    self.violations.append(f"RESPONSE {exc}")
        return out

    def assert_clean(self) -> None:
        assert not self.violations, "\n".join(self.violations)
