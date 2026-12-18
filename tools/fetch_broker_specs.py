"""Download the brokers' public API descriptions that ``tests/test_spec_*.py`` check the adapters
against, and print the SHA-256 of what was read. No account, no key, no form: public files only.

    python tools/fetch_broker_specs.py [directory]        # default: tests/specs (ignored by git)
    python tools/fetch_broker_specs.py --check [directory]   # also compare with tools/broker_specs.sha256

* Alpaca: the OpenAPI file of the Trading API, ``docs.alpaca.markets/openapi/trading-api.json``.
* TradeStation: the OpenAPI 3.0.3 file that ``api.tradestation.com/docs/specification/`` embeds in a
  script of its page (found through the page's own script chunks, nothing else is fetched).
* Webull: the OpenAPI definition each reference page of ``developer.webull.com`` carries, merged
  into one file (``webull-reference-openapi.json``).
* Kraken (spot): the OpenAPI 3.0 file ``docs.kraken.com/openapi/spot-rest.yaml`` (the file the REST introduction
  page links to), and two prose pages of the same site (authentication, rate limits) as Markdown.
* OANDA (v20): the Swagger 2.0 file OANDA publishes at ``github.com/oanda/v20-openapi`` (MIT licence, v3.0.25,
  last changed 2018), saved as it is (``oanda-v20-swagger.json``) and converted to OpenAPI 3.0
  (``oanda-v20-openapi3.json``: the converter is ``swagger2_to_openapi3`` below, deterministic, hashed too) so
  that the same validator reads it. OANDA's HTML reference pages carry per-request markup and are not hashed.
* Public has no file: its tests use the official SDK's models (``pip install publicdotcom-py``).

Files are re-downloaded each run; the printed hashes say whether the broker changed its description
since the one the tests were last validated against (see the validation report).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.request

UA = {"User-Agent": "tradewind-spec-fetch"}
WEBULL_PAGES = ("account-list", "account-balance", "account-position", "common-order-place", "common-order-replace",
                "common-order-cancel", "order-open", "order-detail", "order-history")


def get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as resp:
        return resp.read()


HASHES: dict[str, str] = {}
EXPECTED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "broker_specs.sha256")


def save(directory: str, name: str, data: bytes) -> None:
    with open(os.path.join(directory, name), "wb") as fh:
        fh.write(data)
    HASHES[name] = hashlib.sha256(data).hexdigest()
    print(f"{HASHES[name]}  {name}  ({len(data)} bytes)")


def check() -> int:
    """0 when every description has the SHA-256 the tests were last validated against (``broker_specs.sha256``)."""
    with open(EXPECTED, encoding="utf-8") as fh:
        want = dict(reversed(line.split()[:2]) for line in fh if line.strip() and not line.startswith("#"))
    bad = [n for n, h in want.items() if HASHES.get(n) != h]
    for n in bad:
        print(f"CHANGED: {n}: expected {want[n]}, read {HASHES.get(n)}")
    return 1 if bad else 0


def kraken(directory: str) -> None:
    save(directory, "kraken-spot-rest.yaml", get("https://docs.kraken.com/openapi/spot-rest.yaml"))
    save(directory, "kraken-authentication.md", get("https://docs.kraken.com/exchange/guides/rest/authentication.md"))
    save(directory, "kraken-ratelimits.md", get("https://docs.kraken.com/exchange/guides/rest/ratelimits.md"))


OANDA_SWAGGER = "https://raw.githubusercontent.com/oanda/v20-openapi/master/json/v20.json"
_TYPES = {"int": "integer"}                  # OANDA's file writes ``"type": "int"`` (not a JSON Schema type)


def _s2o_schema(node):
    """A Swagger 2.0 schema (or parameter/header type information) as an OpenAPI 3.0 one: ``$ref``s moved,
    ``type: int`` fixed, and ``format`` dropped where OANDA uses it as prose (``"format": "A decimal number
    encoded as a string..."``), which no validator may interpret."""
    if isinstance(node, list):
        return [_s2o_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k == "$ref" and isinstance(v, str):
            out[k] = v.replace("#/definitions/", "#/components/schemas/").replace(
                "#/responses/", "#/components/responses/").replace("#/parameters/", "#/components/parameters/")
        elif k == "format" and isinstance(v, str) and (" " in v or v not in (
                "int32", "int64", "float", "double", "date", "date-time", "byte", "binary", "password")):
            continue
        elif k == "type" and isinstance(v, str):
            out[k] = _TYPES.get(v, v)
        else:
            out[k] = _s2o_schema(v)
    return out


def _s2o_param(p: dict) -> dict:
    if "$ref" in p:
        return {"$ref": p["$ref"].replace("#/parameters/", "#/components/parameters/")}
    out = {"name": p["name"], "in": p["in"], "required": bool(p.get("required", p["in"] == "path"))}
    if p.get("description"):
        out["description"] = p["description"]
    schema = {k: p[k] for k in ("type", "items", "enum", "default") if k in p}
    out["schema"] = _s2o_schema(schema or {"type": "string"})
    if p.get("collectionFormat") == "csv":
        out.update(style="form", explode=False)
    return out


def _s2o_response(r: dict) -> dict:
    if "$ref" in r:
        return {"$ref": r["$ref"].replace("#/responses/", "#/components/responses/")}
    out = {"description": r.get("description", "")}
    if "schema" in r:
        out["content"] = {"application/json": {"schema": _s2o_schema(r["schema"])}}
    if r.get("headers"):
        out["headers"] = {h: {"description": v.get("description", ""), "schema": _s2o_schema({"type": v.get("type", "string")})}
                          for h, v in r["headers"].items()}
    return out


def swagger2_to_openapi3(sw: dict) -> dict:
    """The part of Swagger 2.0 that OANDA's file uses, as OpenAPI 3.0 (paths, parameters, JSON bodies,
    responses with schemas and headers, definitions). Deterministic; keys are sorted when saved."""
    doc = {"openapi": "3.0.3", "info": sw["info"], "servers": [{"url": "https://api-fxpractice.oanda.com" + sw["basePath"]}],
           "paths": {}, "components": {"schemas": _s2o_schema(sw["definitions"]),
                                       "parameters": {k: _s2o_param(v) for k, v in sw.get("parameters", {}).items()},
                                       "responses": {k: _s2o_response(v) for k, v in sw.get("responses", {}).items()}}}
    for path, item in sw["paths"].items():
        out: dict = {}
        for method, op in item.items():
            if method == "parameters":
                out["parameters"] = [_s2o_param(p) for p in op]
                continue
            new = {k: v for k, v in op.items() if k in ("summary", "description", "operationId")}
            new["parameters"] = []
            for p in op.get("parameters", []):
                if p.get("in") == "body":
                    new["requestBody"] = {"required": bool(p.get("required")),
                                          "content": {"application/json": {"schema": _s2o_schema(p["schema"])}}}
                else:
                    new["parameters"].append(_s2o_param(p))
            new["responses"] = {str(code): _s2o_response(r) for code, r in op.get("responses", {}).items()}
            out[method] = new
        doc["paths"][path] = out
    return doc


def oanda(directory: str) -> None:
    raw = get(OANDA_SWAGGER)
    save(directory, "oanda-v20-swagger.json", raw)
    save(directory, "oanda-v20-openapi3.json",
         json.dumps(swagger2_to_openapi3(json.loads(raw)), sort_keys=True, indent=1).encode())


def alpaca(directory: str) -> None:
    save(directory, "alpaca-trading-api.json", get("https://docs.alpaca.markets/openapi/trading-api.json"))


def tradestation(directory: str) -> None:
    base = "https://api.tradestation.com/docs/"
    page = get(base + "specification/").decode()
    runtime = re.search(r'src="(/docs/assets/js/runtime~main\.[0-9a-f]+\.js)"', page).group(1)
    rt = get("https://api.tradestation.com" + runtime).decode()
    names = re.search(r'c\.u=e=>"assets/js/"\+\((\{.*?\})\[e\]\|\|e\)\+"\."\+(\{.*?\})\[e\]\+"\.js"', rt)
    if names is None:
        raise SystemExit("TradeStation: the page's script layout changed; the extraction needs updating")
    name_of, hash_of = (dict(re.findall(r'(\d+):"([0-9a-f]+)"', g)) for g in names.groups())
    for chunk in sorted(hash_of, key=int):
        js = get(f"{base}assets/js/{name_of.get(chunk, chunk)}.{hash_of[chunk]}.js").decode()
        i = js.find("JSON.parse('{\"openapi\"")
        if i < 0:
            continue
        i += len("JSON.parse('")
        j = i
        while True:                                               # the end of a JS string literal
            j = js.index("')", j)
            k, back = j - 1, 0
            while js[k] == "\\":
                back, k = back + 1, k - 1
            if back % 2 == 0:
                break
            j += 1
        spec = json.loads(re.sub(r"\\(['\\])", r"\1", js[i:j]))
        save(directory, "tradestation-openapi.json", json.dumps(spec, sort_keys=True, indent=1).encode())
        return
    raise SystemExit("TradeStation: no OpenAPI file in the page's scripts")


def webull(directory: str) -> None:
    out = {"openapi": "3.0.1", "info": {"title": "Webull reference pages, merged", "version": "2.0"},
           "servers": [{"url": "https://api.sandbox.webull.com"}], "paths": {}, "components": {"schemas": {}}}
    for page in WEBULL_PAGES:
        text = get(f"https://developer.webull.com/apis/docs/reference/{page}.md").decode()
        m = re.search(r"# OpenAPI definition\s*```json\s*(\{.*?\n\})\s*```", text, re.DOTALL)
        if m is None:
            raise SystemExit(f"Webull: no OpenAPI definition in {page}")
        d = json.loads(m.group(1))
        op = {k: v for k, v in d.items() if k not in ("info", "servers", "path", "method", "components")}
        out["paths"].setdefault(d["path"], {})[d["method"]] = op
        for k, v in (d.get("components") or {}).get("schemas", {}).items():
            out["components"]["schemas"].setdefault(k, v)
    save(directory, "webull-reference-openapi.json", json.dumps(out, sort_keys=True, indent=1).encode())


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if a != "--check"]
    directory = args[0] if args else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "specs")
    os.makedirs(directory, exist_ok=True)
    for fetch in (alpaca, tradestation, webull, kraken, oanda):
        fetch(directory)
    return check() if "--check" in argv else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
