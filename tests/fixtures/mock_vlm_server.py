"""Loopback scripted VLM server for the deterministic loop e2e.

Replays recorded VLM action replies over HTTP on 127.0.0.1 with no provider
call and no external network. Two request shapes are served:

- ``POST /v1/chat/completions`` (OpenAI-compatible, used by
  ``OpenAICompatibleTransport``) and
- ``POST /generate`` (the GUI-benchmark ``HttpModelClient`` contract),
- plus ``GET /healthz``.

A script is either a list of replies returned in order, or a mapping keyed by
the observation hash (the sha256 of the current screenshot the loop sent) so
the same screen always gets the same recorded action. Every request is kept in
``requests`` so a test can assert exactly what the loop sent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ScriptExhausted(RuntimeError):
    """The scripted model has no reply left for this request."""


class UnknownObservation(RuntimeError):
    """The observation-hash script has no reply for the screenshot sent."""


def _images_of(payload: dict) -> list[str]:
    """Every base64 image in an OpenAI chat message list, oldest first."""
    images: list[str] = []
    for message in payload.get("messages", []) or []:
        content = message.get("content")
        if isinstance(content, str):
            continue
        for part in content or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if isinstance(url, str) and "," in url:
                    images.append(url.split(",", 1)[1])
            elif part.get("type") == "image" and isinstance(part.get("data"), str):
                images.append(part["data"])
    if isinstance(payload.get("image_b64"), str):
        images.append(payload["image_b64"])
    return images


def _prompt_of(payload: dict) -> str:
    if isinstance(payload.get("prompt"), str):
        return payload["prompt"]
    texts: list[str] = []
    for message in payload.get("messages", []) or []:
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(part.get("text", "") for part in content
                         if isinstance(part, dict) and part.get("type") == "text")
    return "\n".join(texts)


class ScriptedVLM:
    """A loopback HTTP server replaying recorded VLM replies."""

    def __init__(self, script, *, host: str = "127.0.0.1", port: int = 0,
                 model: str = "scripted-vlm") -> None:
        if not isinstance(script, (list, tuple, dict)):
            raise TypeError("script must be a list of replies or an observation-hash map")
        self.host = host
        self.model = model
        self._script = list(script) if isinstance(script, (list, tuple)) else dict(script)
        self._keyed = isinstance(self._script, dict)
        self._lock = threading.Lock()
        self.requests: list[dict] = []
        self._server = ThreadingHTTPServer((host, port), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.port = self._server.server_address[1]

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> "ScriptedVLM":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "ScriptedVLM":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        """OpenAI-compatible base URL (pass straight to OpenAICompatibleTransport)."""
        return f"http://{self.host}:{self.port}/v1"

    @property
    def generate_url(self) -> str:
        """GUI-benchmark /generate base URL (pass straight to HttpModelClient)."""
        return f"http://{self.host}:{self.port}"

    # -- replay -------------------------------------------------------------

    def next_reply(self, payload: dict) -> str:
        images = _images_of(payload)
        observation = hashlib.sha256(base64.b64decode(images[-1])).hexdigest() if images else ""
        with self._lock:
            entry = {
                "step": len(self.requests) + 1,
                "prompt": _prompt_of(payload),
                "observation_sha256": observation,
                "images": len(images),
                "model": payload.get("model") or self.model,
            }
            self.requests.append(entry)
            if self._keyed:
                if observation not in self._script:
                    raise UnknownObservation(
                        f"no recorded reply for observation {observation[:12]}")
                return str(self._script[observation])
            if not self._script:
                raise ScriptExhausted("scripted model has no replies left")
            return str(self._script.pop(0))

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "SavvyScriptedVLM/1.0"

            def log_message(self, *_args):  # keep test output clean
                return

            def _send(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802 - http.server hook name
                if self.path.rstrip("/") in ("/healthz", "/v1/models"):
                    self._send(200, {"ok": True, "model": server.model})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):  # noqa: N802 - http.server hook name
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    self._send(400, {"error": "invalid JSON body"})
                    return
                try:
                    reply = server.next_reply(payload)
                except (ScriptExhausted, UnknownObservation) as exc:
                    self._send(409, {"error": str(exc)})
                    return
                path = self.path.rstrip("/")
                if path.endswith("/chat/completions"):
                    self._send(200, {
                        "id": f"scripted-{len(server.requests)}",
                        "object": "chat.completion",
                        "model": payload.get("model") or server.model,
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": reply}}],
                    })
                    return
                if path.endswith("/generate"):
                    self._send(200, {"text": reply, "model": server.model,
                                     "latency_ms": 0})
                    return
                self._send(404, {"error": "not found"})

        return Handler


def write_script(path: str, script) -> str:
    """Persist a recorded script as JSON so a fixture can be checked in."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(script, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path
