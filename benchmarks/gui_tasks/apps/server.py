#!/usr/bin/env python3
"""Local HTTP server for the Savvy GUI task benchmark apps (stdlib only).

Serves the four static apps and a small JSON state API:

    GET  /api/<app>/state   -> current state
    POST /api/<app>/reset   -> {"state": {...}} replaces state (optional overrides)
    POST /api/<app>/action  -> {"type": "...", ...} applies one UI action
    GET  /healthz           -> {"ok": true}

State-aware loop endpoints (used by ``harness/agent_loop.py``):

    GET  /api/<app>/probe   -> latest DOM state snapshot pushed by probe.js
    POST /api/<app>/probe   -> store a DOM state snapshot
    GET  /api/<app>/overlay -> current overlay spec + {"stopped": bool}
    POST /api/<app>/overlay -> set the target overlay spec ({"visible": false} hides it)
    POST /api/<app>/overlay/stop  -> raise the STOP flag (Esc×2 in the page)
    POST /api/<app>/overlay/reset -> clear the STOP flag and hide the overlay

Every HTML page gets ``<script src="/probe.js"></script>`` injected before
``</body>`` so the probe and overlay work without editing the app files.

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

try:
    from .state import APPS, apply_action, default_state, reset_state
except ImportError:  # run as a script: python apps/server.py
    from state import APPS, apply_action, default_state, reset_state

APPS_DIR = Path(__file__).resolve().parent
_LOCK = threading.Lock()
_STATES: dict[str, dict] = {}
_PROBES: dict[str, dict] = {}
_OVERLAYS: dict[str, dict] = {}
_STOPS: dict[str, bool] = {}
_STATE_DIR: Path | None = None
_PROBE_ENABLED = False
MAX_PROBE_BYTES = 200_000
PROBE_TAG = b'<script src="/probe.js"></script>'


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
        _PROBES.pop(app, None)
        _OVERLAYS.pop(app, None)
        _STOPS.pop(app, None)
        _persist(app)


def inject_probe(html: bytes) -> bytes:
    """Inject the probe script before </body> (idempotent)."""
    if PROBE_TAG in html:
        return html
    lower = html.lower()
    idx = lower.rfind(b"</body>")
    if idx < 0:
        return html + PROBE_TAG
    return html[:idx] + PROBE_TAG + html[idx:]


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
        if path == "/probe.js":
            target = APPS_DIR / "probe.js"
            if not target.is_file():
                return self._json(404, {"error": "not found"})
            return self._send(200, target.read_bytes(), "application/javascript; charset=utf-8")
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api":
            app, kind = parts[1], parts[2]
            if app not in APPS:
                return self._json(404, {"error": "unknown app"})
            if kind == "state":
                with _LOCK:
                    return self._json(200, _STATES[app])
            if kind == "probe":
                with _LOCK:
                    return self._json(200, _PROBES.get(app) or {})
            if kind == "overlay":
                with _LOCK:
                    spec = dict(_OVERLAYS.get(app) or {"visible": False})
                    spec["stopped"] = bool(_STOPS.get(app, False))
                    return self._json(200, spec)
        name = path.lstrip("/") or "index.html"
        if "/" in name or name.startswith("."):
            return self._json(404, {"error": "not found"})
        target = (APPS_DIR / name).resolve()
        if target.parent != APPS_DIR or not target.is_file():
            return self._json(404, {"error": "not found"})
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        body = target.read_bytes()
        if target.suffix == ".html" and _PROBE_ENABLED:
            body = inject_probe(body)
        return self._send(200, body, ctype)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "api":
            return self._json(404, {"error": "not found"})
        app = parts[1]
        if app not in APPS:
            return self._json(404, {"error": "unknown app"})
        kind = parts[2]
        sub = parts[3] if len(parts) == 4 else ""
        if len(parts) == 3:
            if kind not in ("reset", "action", "probe", "overlay"):
                return self._json(404, {"error": "not found"})
        elif len(parts) == 4:
            if kind != "overlay" or sub not in ("stop", "reset"):
                return self._json(404, {"error": "not found"})
        else:
            return self._json(404, {"error": "not found"})
        try:
            body = self._read_json()
        except Exception as exc:  # noqa: BLE001
            return self._json(400, {"error": f"bad json: {exc}"})
        if kind == "probe":
            if not isinstance(body, dict) or len(json.dumps(body)) > MAX_PROBE_BYTES:
                return self._json(400, {"error": "bad probe snapshot"})
            with _LOCK:
                _PROBES[app] = body
            return self._json(200, {"ok": True})
        if kind == "overlay":
            if sub == "stop":
                with _LOCK:
                    _STOPS[app] = True
                return self._json(200, {"ok": True, "stopped": True})
            if sub == "reset":
                with _LOCK:
                    _STOPS[app] = False
                    _OVERLAYS[app] = {"visible": False}
                return self._json(200, {"ok": True, "stopped": False})
            if sub:
                return self._json(404, {"error": "not found"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "overlay spec must be an object"})
            with _LOCK:
                _OVERLAYS[app] = body
            return self._json(200, {"ok": True})
        with _LOCK:
            try:
                if kind == "reset":
                    overrides = body.get("state") if isinstance(body, dict) else None
                    _STATES[app] = reset_state(app, overrides if isinstance(overrides, dict) else None)
                    _PROBES.pop(app, None)
                    _OVERLAYS[app] = {"visible": False}
                    _STOPS[app] = False
                else:
                    _STATES[app] = apply_action(app, _STATES[app], body)
            except ValueError as exc:
                return self._json(400, {"error": str(exc), "state": _STATES[app]})
            _persist(app)
            return self._json(200, _STATES[app])


def main() -> int:
    global _PROBE_ENABLED
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--probe", action="store_true",
                        help="inject probe.js into app pages (state-aware loop)")
    args = parser.parse_args()
    _PROBE_ENABLED = bool(args.probe)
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
