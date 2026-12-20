"""Stdlib fake NOCA controller service for tests (plain HTTP on loopback).

Mirrors the studied NOCA contract: a version-2 tool catalog with ``mutating``
and ``available`` flags, a bearer token on every controller route, health
routes, and response envelopes carrying ``session_id/seq/service/method/path/
route/mutating/status_code/headers/body``. It is a test double, not a copy of
NOCA: no NOCA code is used.

TLS note: production controllers speak HTTPS with a CA and service token. The
loopback double speaks plain HTTP so tests need no certificates; the urllib
transport's TLS context is covered separately with a patched context factory.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

#: 1x1 transparent PNG - a real image payload for artifact hashing tests.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)
TINY_PNG_B64 = base64.b64encode(TINY_PNG).decode("ascii")

TOKEN = "test-service-token-1234567890"

CATALOG = {
    "version": 2,
    "tools": [
        {"name": "computer.state", "service": "computer", "method": "GET",
         "path": "/v1/computer/state", "mutating": False, "available": True,
         "description": "Current screen state id"},
        {"name": "computer.screenshot", "service": "computer", "method": "GET",
         "path": "/v1/computer/screen", "mutating": False, "available": True,
         "description": "Screenshot of the target desktop"},
        {"name": "computer.click", "service": "computer", "method": "POST",
         "path": "/v1/computer/click", "mutating": True, "available": True,
         "description": "Click at x,y"},
        {"name": "browser.page", "service": "browser", "method": "GET",
         "path": "/v1/browser/page", "mutating": False, "available": True,
         "description": "Current page"},
        {"name": "browser.navigate", "service": "browser", "method": "POST",
         "path": "/v1/browser/navigate", "mutating": True, "available": True,
         "description": "Navigate the browser"},
        {"name": "browser.upload", "service": "browser", "method": "POST",
         "path": "/v1/browser/upload", "mutating": True, "available": False,
         "description": "File upload (not available in this deployment)"},
        {"name": "terminal.exec", "service": "terminal", "method": "POST",
         "path": "/v1/terminal/exec", "mutating": True, "available": True,
         "description": "Run a command"},
        {"name": "terminal.output", "service": "terminal", "method": "GET",
         "path": "/v1/terminal/output", "mutating": False, "available": True,
         "description": "Last command output"},
    ],
}

_TOOL_BY_PATH = {(tool["service"], tool["method"], tool["path"]): tool
                 for tool in CATALOG["tools"]}


def _service_of(path: str) -> str:
    parts = path.strip("/").split("/")
    return parts[1] if len(parts) > 1 and parts[0] == "v1" else ""


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeNOCA/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep test output clean
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        app = self.server.app
        split = urlsplit(self.path)
        path = split.path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        app.requests.append({
            "method": method,
            "path": self.path,
            "headers": dict(self.headers.items()),
            "body": raw,
        })
        status, payload = app.respond(method, path, split.query, self.headers, raw)
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeNocaService:
    """Loopback NOCA double: catalog, auth and recorded requests."""

    def __init__(self, token: str = TOKEN, catalog: dict | None = None,
                 require_auth: bool = True) -> None:
        self.token = token
        self.catalog = catalog or CATALOG
        self.require_auth = require_auth
        self.requests: list[dict] = []
        self._seq = 0
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> str:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.app = self
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True, name="fake-noca")
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("service is not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    # -- behaviour ---------------------------------------------------------
    def _authorized(self, headers) -> tuple[bool, int]:
        if not self.require_auth:
            return True, 200
        auth = headers.get("Authorization", "")
        if not auth:
            return False, 401
        if auth != f"Bearer {self.token}":
            return False, 403
        return True, 200

    def respond(self, method: str, path: str, query: str, headers, raw: bytes):
        if path in ("/health", "/health/live", "/health/ready"):
            return 200, {"status": "ok", "path": path}
        if path == "/slow":
            time.sleep(0.5)
            return 200, {"status": "slow"}
        if path == "/echo":
            return 200, {"query": query}
        if path == "/v1/tools":
            ok, status = self._authorized(headers)
            if not ok:
                return status, {"error": "unauthorized" if status == 401 else "forbidden"}
            return 200, self.catalog
        if path == "/v1/computer/boom":
            ok, status = self._authorized(headers)
            if not ok:
                return status, {"error": "unauthorized"}
            return 500, {"error": "boom"}
        tool = _TOOL_BY_PATH.get((_service_of(path), method, path))
        if tool is None:
            return 404, {"error": "not_found", "path": path}
        ok, status = self._authorized(headers)
        if not ok:
            return status, {"error": "unauthorized" if status == 401 else "forbidden"}
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return 400, {"error": "invalid_json"}
        if not isinstance(body, dict):
            return 400, {"error": "body_must_be_object"}
        return self._tool_response(tool, body)

    def _tool_response(self, tool: dict, body: dict):
        self._seq += 1
        name = tool["name"]
        if name == "computer.click" and not body.get("state_id"):
            inner_status, inner = 409, {"error": "state_id required"}
        elif name == "computer.state":
            inner_status, inner = 200, {"state_id": f"state-{self._seq}",
                                        "width": 1280, "height": 720}
        elif name == "computer.screenshot":
            inner_status, inner = 200, {"screenshot": TINY_PNG_B64, "format": "png"}
        elif name == "computer.click":
            inner_status, inner = 200, {
                "clicked": [body.get("x"), body.get("y")],
                "state_id": body.get("state_id"),
            }
        elif name == "browser.page":
            inner_status, inner = 200, {"url": "about:blank", "title": "Fake"}
        elif name == "browser.navigate":
            inner_status, inner = 200, {"url": body.get("url", "")}
        elif name == "terminal.exec":
            inner_status, inner = 200, {
                "stdout": f"ran: {body.get('command', '')}",
                "exit_code": 0,
            }
        elif name == "terminal.output":
            inner_status, inner = 200, {"stdout": ""}
        else:
            inner_status, inner = 200, {"ok": True}
        envelope = {
            "session_id": "fake-session",
            "seq": self._seq,
            "service": tool["service"],
            "method": tool["method"],
            "path": tool["path"],
            "route": tool["name"],
            "mutating": tool["mutating"],
            "status_code": inner_status,
            "headers": {},
            "body": inner,
        }
        return 200, envelope

    # -- assertions helpers ------------------------------------------------
    def request_count(self) -> int:
        return len(self.requests)

    def paths(self) -> list[str]:
        return [request["path"] for request in self.requests]
