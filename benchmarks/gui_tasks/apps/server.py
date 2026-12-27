#!/usr/bin/env python3
"""Local HTTP server for the Savvy GUI task benchmark apps (stdlib only).

Serves the four static apps and a small JSON state API:

    GET  /api/<app>/state   -> current state
    POST /api/<app>/reset   -> {"state": {...}} replaces state (optional overrides)
    POST /api/<app>/action  -> {"type": "...", ...} applies one UI action
    GET  /healthz           -> {"ok": true}

State is kept in memory and mirrored to ``<state-dir>/<app>.json`` so the
benchmark can audit the exact final state of every task.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from state import APPS, apply_action, default_state, reset_state

APPS_DIR = Path(__file__).resolve().parent
_LOCK = threading.Lock()
_STATES: dict[str, dict] = {}
_STATE_DIR: Path | None = None


def _persist(app: str) -> None:
    if _STATE_DIR is None:
        return
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
    (_STATE_DIR / f"{app}.json").write_text(
        json.dumps(_STATES[app], indent=1, sort_keys=True), encoding="utf-8"
    )


def _init_state(state_dir: str | None) -> None:
    global _STATE_DIR
    _STATE_DIR = Path(state_dir) if state_dir else None
    for app in APPS:
        _STATES[app] = default_state(app)
        _persist(app)


class Handler(BaseHTTPRequestHandler):
    server_version = "SavvyGuiBench/1.0"

    def log_message(self, fmt: str, *args) -> None:  # keep the box log quiet
        return

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            return self._json(200, {"ok": True})
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api" and parts[2] == "state":
            app = parts[1]
            if app not in APPS:
                return self._json(404, {"error": "unknown app"})
            with _LOCK:
                return self._json(200, _STATES[app])
        name = path.lstrip("/") or "index.html"
        if "/" in name or name.startswith("."):
            return self._json(404, {"error": "not found"})
        target = (APPS_DIR / name).resolve()
        if target.parent != APPS_DIR or not target.is_file():
            return self._json(404, {"error": "not found"})
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        return self._send(200, target.read_bytes(), ctype)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "api" or parts[2] not in ("reset", "action"):
            return self._json(404, {"error": "not found"})
        app = parts[1]
        if app not in APPS:
            return self._json(404, {"error": "unknown app"})
        try:
            body = self._read_json()
        except Exception as exc:  # noqa: BLE001
            return self._json(400, {"error": f"bad json: {exc}"})
        with _LOCK:
            try:
                if parts[2] == "reset":
                    overrides = body.get("state") if isinstance(body, dict) else None
                    _STATES[app] = reset_state(app, overrides if isinstance(overrides, dict) else None)
                else:
                    _STATES[app] = apply_action(app, _STATES[app], body)
            except ValueError as exc:
                return self._json(400, {"error": str(exc), "state": _STATES[app]})
            _persist(app)
            return self._json(200, _STATES[app])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state-dir", default=None)
    args = parser.parse_args()
    _init_state(args.state_dir)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"serving {APPS_DIR} on http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
