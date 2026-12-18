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
import re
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
        if name.endswith((".yaml", ".yml")):
            import yaml

            _SPECS[name] = yaml.safe_load(fh)
        else:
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
        if self.strict_query:
            self._undeclared_query(method, url)
        self.seen.append((method, urllib.parse.urlsplit(url).path, None))

    #: a query parameter the description does not declare for the operation fails the request (a validator that
    #: ignores them lets an adapter send a parameter the broker may refuse)
    strict_query = True

    def _undeclared_query(self, method: str, url: str) -> None:
        parts = urllib.parse.urlsplit(url)
        server_path = urllib.parse.urlsplit(self.spec["servers"][0]["url"]).path if self.spec.get("servers") else ""
        path = parts.path[len(server_path):] if server_path and parts.path.startswith(server_path) else parts.path
        for template, item in self.spec["paths"].items():
            if re.fullmatch(re.sub(r"\\\{[^}/]+\\\}", "[^/]+", re.escape(template)), path):
                op = item.get(method.lower()) or {}
                declared = set()
                for p in list(item.get("parameters", [])) + list(op.get("parameters", [])):
                    if "$ref" in p:
                        p = self._ref(p["$ref"])
                    if p.get("in") == "query":
                        declared.add(p["name"])
                names = {k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)}
                extra = {n for n in names if n not in declared and n.split("[")[0] not in declared}
                assert not extra, f"{method} {url}: query parameters the description does not declare: {sorted(extra)}"
                return

    def _ref(self, ref: str) -> dict:
        node = self.spec
        for part in ref.lstrip("#/").split("/"):
            node = node[part]
        return node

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


class FormSpecChecker(SpecChecker):
    """A checker for an API whose description declares JSON bodies and whose adapter sends the form encoding
    the same API documents (Kraken: "Request payloads supports Json encoding as well as form-encoded"): a
    form body is read back into the JSON object it stands for -- each value typed as the request schema
    declares it (``integer``, ``number``, ``boolean``, else text) -- and that object is validated."""

    def _json_image(self, method: str, url: str, body: bytes) -> bytes:
        path = urllib.parse.urlsplit(url).path
        host = self.host_map.get(urllib.parse.urlsplit(url).netloc, urllib.parse.urlsplit(url).netloc)
        server_path = urllib.parse.urlsplit(self.spec["servers"][0]["url"]).path
        item = self.spec["paths"].get(path.removeprefix(server_path), {})
        rbody = (item.get(method.lower()) or {}).get("requestBody") or {}
        if "$ref" in rbody:                                    # a shared request body
            rbody = self.spec["components"]["requestBodies"][rbody["$ref"].rsplit("/", 1)[1]]
        schema = (rbody.get("content") or {}).get("application/json", {}).get("schema", {})
        if "$ref" in schema:
            schema = self.spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        props = schema.get("properties", {})
        out: dict = {}
        for k, v in urllib.parse.parse_qsl(body.decode(), keep_blank_values=True):
            t = (props.get(k) or {}).get("type")
            if "$ref" in (props.get(k) or {}):
                t = self.spec["components"]["schemas"][props[k]["$ref"].rsplit("/", 1)[1]].get("type")
            out[k] = (int(v) if t == "integer" else float(v) if t == "number" else v == "true" if t == "boolean" else v)
        del host
        return json.dumps(out).encode()

    #: the answers whose result maps ids to an order that is, by the description's own ``oneOf``, both an open
    #: and a closed order (a defect of the file: the two schemas are not exclusive); each one is checked as either
    either_schemas: tuple[str, ...] = ("open", "closed")
    either_paths: tuple[str, ...] = ("/private/QueryOrders",)

    def response(self, method: str, url: str, headers: dict, body: bytes | None, status: int, text: str,
                 resp_headers: dict | None = None) -> None:
        path = urllib.parse.urlsplit(url).path
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if status == 200 and isinstance(data, dict) and isinstance(data.get("error"), list) and data["error"]:
            # the file types a non-empty ``error`` as an array of arrays (its ``error`` schema is an array of strings
            # and each answer wraps it in another array): the strings are checked here, the rest as if it were empty
            assert all(isinstance(e, str) and re.fullmatch(r"[EW][A-Za-z]+:.+", e) for e in data["error"]), data["error"]
            text = json.dumps({**data, "error": []})
        if status == 200 and any(path.endswith(p) for p in self.either_paths):
            import jsonschema

            data = json.loads(text)
            assert isinstance(data.get("error"), list), f"{path}: no error list"
            for txid, order in (data.get("result") or {}).items():
                ok = False
                for name in self.either_schemas:
                    schema = {"$ref": f"#/components/schemas/{name}", "components": self.spec["components"]}
                    if not list(jsonschema.Draft202012Validator(schema).iter_errors(order)):
                        ok = True
                        break
                assert ok, f"{path}: order {txid} is neither an open nor a closed order by the description"
            return
        super().response(method, url, headers, body, status, text, resp_headers)

    def _request(self, method: str, url: str, headers: dict, body: bytes | None):
        if body is not None and "x-www-form-urlencoded" in headers.get("Content-Type", ""):
            body = self._json_image(method, url, body)
            headers = {**headers, "Content-Type": "application/json"}
        return super()._request(method, url, headers, body)
