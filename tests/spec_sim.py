"""Simulated broker servers, written from the brokers' published specifications, for tests that
need a real HTTP stack (sockets, headers, time-outs, truncated bodies) and no account.

``SimServer`` is a small ``http.server`` on ``127.0.0.1`` that hands every request to a ``sim``
object (``handle(method, path, query, headers, body) -> (status, headers, text)``) and can be
told to misbehave: a status to answer instead, a delay, an answer cut short, a connection
dropped *after* the sim has processed the request (the order is held, the answer is lost).

``rewriting_transport`` is the adapter's own ``urllib_transport`` with the URL moved to the
server: the adapter keeps believing it talks to the broker's paper URL (the guard, the
signatures and the specification checks see that URL), and the bytes go through the real
urllib, ``http.client`` and a socket.

Nothing here is the broker: it is what the *specification* says the broker answers. What it
cannot say (latency, rejection rules, undocumented states) is listed in the validation report.
"""

from __future__ import annotations

import collections
import http.server
import json
import socket
import threading
import time
import urllib.parse

from tradewind.live.rest import urllib_transport


class Fault:
    """One misbehaviour, applied to the next matching request.

    ``kind``: ``status`` (answer ``status`` with ``body``/``headers`` instead), ``delay``
    (sleep ``seconds`` before answering), ``late`` (process the request, then sleep ``seconds`` before
    answering: the client's time-out fires with the order taken), ``truncate`` (promise a longer body than is
    sent, then close), ``drop`` (process the request, then close without answering), ``drop_before``
    (close without processing)."""

    def __init__(self, kind: str, *, match: str = "", method: str = "", status: int = 500, body: str = "{}",
                 headers: dict | None = None, seconds: float = 0.0, times: int = 1):
        self.kind, self.match, self.method = kind, match, method.upper()
        self.status, self.body, self.headers = status, body, headers or {}
        self.seconds, self.times = seconds, times

    def applies(self, method: str, path: str) -> bool:
        return self.times > 0 and (not self.method or self.method == method) and self.match in path


class SimServer:
    def __init__(self, sim):
        self.sim = sim
        self.faults: collections.deque[Fault] = collections.deque()
        self.log: list[dict] = []                       # every request as received
        self._lock = threading.Lock()
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):                  # silence
                pass

            def _serve(self):
                parts = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                headers = {k: v for k, v in self.headers.items()}
                query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
                method = self.command
                with server._lock:
                    server.log.append({"method": method, "path": parts.path, "query": query, "headers": headers,
                                       "body": body})
                    fault = next((f for f in server.faults if f.applies(method, parts.path)), None)
                    if fault is not None:
                        fault.times -= 1
                        if fault.times <= 0:
                            server.faults.remove(fault)
                if fault is not None and fault.kind == "drop_before":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if fault is not None and fault.kind == "status":
                    return self._send(fault.status, fault.headers, fault.body)
                if fault is not None and fault.kind == "delay":
                    time.sleep(fault.seconds)
                with server._lock:
                    status, rh, text = server.sim.handle(method, parts.path, query, headers, body)
                if fault is not None and fault.kind == "late":
                    time.sleep(fault.seconds)
                if fault is not None and fault.kind == "drop":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if fault is not None and fault.kind == "truncate":
                    data = text.encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data) + 40))
                    self.end_headers()
                    self.wfile.write(data[: max(1, len(data) // 2)])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self._send(status, rh, text)

            def _send(self, status, rh, text):
                data = text.encode()
                self.send_response(status)
                if not any(k.lower() == "content-type" for k in rh):
                    self.send_header("Content-Type", "application/json")
                for k, v in rh.items():
                    self.send_header(k, str(v))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def inject(self, fault: Fault) -> None:
        self.faults.append(fault)

    def transport(self, inner=None):
        """The adapter's urllib transport (or ``inner``), pointed at this server."""
        return rewriting_transport(self.port) if inner is None else rewriting_transport(self.port, inner)

    def requests(self, method: str = "", path: str = "") -> list[dict]:
        return [r for r in self.log if (not method or r["method"] == method.upper()) and path in r["path"]]


def rewriting_transport(port: int, inner=urllib_transport):
    def transport(method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        local = urllib.parse.urlunsplit(("http", f"127.0.0.1:{port}", parts.path, parts.query, ""))
        return inner(method, local, {**headers, "X-Original-Host": parts.netloc}, body, timeout)

    return transport


def allow_loopback(monkeypatch) -> None:
    """``conftest.py`` makes the shared transport's opener fail; here it is given back for 127.0.0.1
    only, so the adapter's real ``urllib_transport`` runs against the sim and nothing else is
    reachable (any other host is an ``AssertionError``)."""
    import urllib.request

    from tradewind.live import rest

    real = urllib.request.OpenerDirector.open.__get__(rest._OPENER)

    def guarded(req, *a, **k):
        host = urllib.parse.urlsplit(req.full_url if hasattr(req, "full_url") else str(req)).hostname
        if host != "127.0.0.1":
            raise AssertionError(f"a sim test reached {host}")
        return real(req, *a, **k)

    monkeypatch.setattr(rest._OPENER, "open", guarded)


def j(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))
