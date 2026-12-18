"""Download the brokers' public API descriptions that ``tests/test_spec_*.py`` check the adapters
against, and print the SHA-256 of what was read. No account, no key, no form: public files only.

    python tools/fetch_broker_specs.py [directory]        # default: tests/specs (ignored by git)

* Alpaca: the OpenAPI file of the Trading API, ``docs.alpaca.markets/openapi/trading-api.json``.
* TradeStation: the OpenAPI 3.0.3 file that ``api.tradestation.com/docs/specification/`` embeds in a
  script of its page (found through the page's own script chunks, nothing else is fetched).
* Webull: the OpenAPI definition each reference page of ``developer.webull.com`` carries, merged
  into one file (``webull-reference-openapi.json``).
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


def save(directory: str, name: str, data: bytes) -> None:
    with open(os.path.join(directory, name), "wb") as fh:
        fh.write(data)
    print(f"{hashlib.sha256(data).hexdigest()}  {name}  ({len(data)} bytes)")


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


def main(argv: list[str]) -> None:
    directory = argv[1] if len(argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "specs")
    os.makedirs(directory, exist_ok=True)
    for fetch in (alpaca, tradestation, webull):
        fetch(directory)


if __name__ == "__main__":
    main(sys.argv)
