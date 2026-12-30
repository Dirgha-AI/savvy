"""Signed webhook triggers for the unattended loop.

Inbound webhook deliveries are authenticated with HMAC-SHA256 over
``"{timestamp}.{len(event_id)}:{event_id}.{len(event_type)}:{event_type}." + body``
(length-prefixed so fields cannot be re-split) carried in the headers
``X-Savvy-Timestamp``, ``X-Savvy-Signature: v1=<hex>``, ``X-Savvy-Event-Id``
(idempotency key) and optional ``X-Savvy-Event-Type``. Every delivery is checked
against a replay window (default +/- 300 s), a constant-time signature compare,
a body size limit and a durable idempotency store so a replayed or retried
``event_id`` never fires twice. Accepted deliveries are written to the
hash-chained receipt log as hash-only ``webhook.delivery`` records, never
payload text and never the signing secret. Dispatching is caller-supplied
(dry run by default); a loopback-only stdlib server is included.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

from .receipts import ReceiptLog

HEADER_TIMESTAMP = "X-Savvy-Timestamp"
HEADER_SIGNATURE = "X-Savvy-Signature"
HEADER_EVENT_ID = "X-Savvy-Event-Id"
HEADER_EVENT_TYPE = "X-Savvy-Event-Type"
SIGNATURE_SCHEME = "v1"
DEFAULT_TOLERANCE_S = 300
DEFAULT_EVENT_TYPE = "trigger"
MAX_BODY_BYTES = 64 * 1024
STORE_VERSION = 1
RETENTION_S = 24 * 3600
MAX_SEEN_ENTRIES = 4096

_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class WebhookError(ValueError):
    """Typed webhook failure with a stable machine code."""

    def __init__(self, message: str, *, code: str = "webhook_error") -> None:
        self.code = code
        super().__init__(message)


class WebhookConfigError(WebhookError):
    pass


class SignatureError(WebhookError):
    pass


class ReplayError(WebhookError):
    pass


def _secret_bytes(secret: object) -> bytes:
    if not isinstance(secret, (str, bytes, bytearray)):
        raise WebhookConfigError("webhook secret must be text or bytes",
                                 code="webhook_secret_invalid")
    key = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if not key:
        raise WebhookConfigError("webhook secret must not be empty",
                                 code="webhook_secret_invalid")
    return key


def signed_message(timestamp_s: int, event_id: str, event_type: str,
                   body: bytes) -> bytes:
    """Canonical signed bytes: timestamp, length-prefixed id and type, body."""
    head = f"{int(timestamp_s)}.{len(event_id)}:{event_id}.{len(event_type)}:{event_type}."
    return head.encode("utf-8") + bytes(body)


def compute_signature(secret: str | bytes, *, timestamp_s: int, event_id: str,
                      event_type: str, body: bytes) -> str:
    """Hex HMAC-SHA256 of :func:`signed_message`."""
    key = _secret_bytes(secret)
    message = signed_message(timestamp_s, event_id, event_type, body)
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def validate_event_id(event_id: object) -> str:
    if not isinstance(event_id, str) or not _EVENT_ID_RE.match(event_id):
        raise WebhookError("event id must be 1-128 chars of [A-Za-z0-9._:-]",
                           code="webhook_event_id_invalid")
    return event_id


def validate_event_type(event_type: object) -> str:
    if not isinstance(event_type, str) or not _EVENT_TYPE_RE.match(event_type):
        raise WebhookError("event type must be 1-64 chars of [A-Za-z0-9._:-]",
                           code="webhook_event_type_invalid")
    return event_type


def build_headers(secret: str | bytes, *, event_id: str, event_type: str,
                  body: bytes, timestamp_s: int) -> dict[str, str]:
    """Sign a delivery and return the headers a sender must include."""
    validate_event_id(event_id)
    validate_event_type(event_type)
    if isinstance(timestamp_s, bool) or not isinstance(timestamp_s, int):
        raise WebhookConfigError("timestamp must be an integer",
                                 code="webhook_timestamp_invalid")
    digest = compute_signature(secret, timestamp_s=timestamp_s, event_id=event_id,
                               event_type=event_type, body=body)
    return {HEADER_TIMESTAMP: str(timestamp_s), HEADER_SIGNATURE: f"{SIGNATURE_SCHEME}={digest}",
            HEADER_EVENT_ID: event_id, HEADER_EVENT_TYPE: event_type}


def _header(headers: Mapping[str, str], name: str) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    return next((v for k, v in headers.items() if isinstance(k, str) and isinstance(v, str)
                 and k.casefold() == name.casefold()), None)


def _parse_signatures(raw: str) -> list[str]:
    digests = []
    for part in raw.split(","):
        scheme, sep, digest = part.strip().partition("=")
        if sep and scheme.strip() == SIGNATURE_SCHEME and _DIGEST_RE.match(digest.strip()):
            digests.append(digest.strip())
    if not digests:
        raise SignatureError("malformed signature header", code="webhook_signature_malformed")
    return digests


class ReplayStore:
    """Single-file, atomic, 0600 idempotency store of accepted event ids."""

    def __init__(self, path: str | Path, *, retention_s: int = RETENTION_S,
                 max_entries: int = MAX_SEEN_ENTRIES) -> None:
        self.path = Path(path)
        self.retention_s = int(retention_s)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, int]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WebhookError(f"cannot read replay store: {exc}",
                               code="webhook_store_error") from exc
        if (not isinstance(data, dict) or data.get("version") != STORE_VERSION
                or not isinstance(data.get("seen"), dict)):
            raise WebhookError("unsupported replay store format", code="webhook_store_error")
        return {k: v for k, v in data["seen"].items()
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)}

    def _save(self, seen: dict[str, int]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": STORE_VERSION, "seen": seen}
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, sort_keys=True, indent=2)
            fh.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def _prune(self, seen: dict[str, int], now_s: int) -> None:
        cutoff = int(now_s) - self.retention_s
        for key in [k for k, ts in seen.items() if ts < cutoff]:
            del seen[key]
        if len(seen) > self.max_entries:
            for key, _ in sorted(seen.items(), key=lambda item: item[1])[: len(seen) - self.max_entries]:
                del seen[key]

    def contains(self, event_id: str) -> bool:
        with self._lock:
            return event_id in self._load()

    def claim(self, event_id: str, now_s: int) -> bool:
        """Record a fresh event id; False when it was already accepted."""
        with self._lock:
            seen = self._load()
            self._prune(seen, now_s)
            if event_id in seen:
                return False
            seen[event_id] = int(now_s)
            self._save(seen)
            return True


@dataclass(frozen=True)
class WebhookEvent:
    event_id: str
    event_type: str
    timestamp_s: int
    received_ms: int
    body_sha256: str
    payload: dict


@dataclass(frozen=True)
class Delivery:
    outcome: str
    event_id_sha256: str
    event_type: str
    body_sha256: str
    timestamp_s: int
    error_code: str | None = None

    def to_dict(self) -> dict:
        return {"outcome": self.outcome, "event_id_sha256": self.event_id_sha256,
                "event_type": self.event_type, "body_sha256": self.body_sha256,
                "timestamp_s": self.timestamp_s, "error_code": self.error_code}


class WebhookReceiver:
    """Verify, deduplicate, dispatch and receipt signed webhook deliveries."""

    def __init__(self, secret: str | bytes, *, store: ReplayStore,
                 receipts: ReceiptLog | None = None,
                 tolerance_s: int = DEFAULT_TOLERANCE_S,
                 max_body_bytes: int = MAX_BODY_BYTES,
                 now_ms: Callable[[], int] | None = None) -> None:
        self._secret = _secret_bytes(secret)
        for name, value in (("tolerance_s", tolerance_s), ("max_body_bytes", max_body_bytes)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise WebhookConfigError(f"{name} must be a positive integer",
                                         code=f"webhook_{name}_invalid")
        self.store = store
        self.store.retention_s = max(self.store.retention_s, tolerance_s * 2)
        self.receipts, self.tolerance_s, self.max_body_bytes = receipts, tolerance_s, max_body_bytes
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))

    def verify(self, headers: Mapping[str, str], body: bytes,
               *, now_ms: int | None = None) -> WebhookEvent:
        if not isinstance(body, (bytes, bytearray)):
            raise WebhookError("webhook body must be bytes", code="webhook_body_invalid")
        body = bytes(body)
        if len(body) > self.max_body_bytes:
            raise WebhookError("webhook body exceeds the size limit", code="webhook_body_too_large")
        raw_timestamp, raw_signature, raw_event_id = (
            _header(headers, HEADER_TIMESTAMP), _header(headers, HEADER_SIGNATURE),
            _header(headers, HEADER_EVENT_ID))
        if raw_timestamp is None or raw_signature is None or raw_event_id is None:
            raise SignatureError("missing required webhook headers", code="webhook_header_missing")
        try:
            timestamp_s = int(raw_timestamp.strip())
        except ValueError as exc:
            raise SignatureError("timestamp header is not an integer", code="webhook_timestamp_malformed") from exc
        if str(timestamp_s) != raw_timestamp.strip():
            raise SignatureError("timestamp header is not an integer", code="webhook_timestamp_malformed")
        now = int(self._now_ms() if now_ms is None else now_ms)
        now_s = now // 1000
        if timestamp_s < now_s - self.tolerance_s:
            raise ReplayError("webhook timestamp is outside the replay window", code="webhook_stale")
        if timestamp_s > now_s + self.tolerance_s:
            raise ReplayError("webhook timestamp is in the future", code="webhook_future")
        event_id = validate_event_id(raw_event_id.strip())
        event_type = validate_event_type(
            (_header(headers, HEADER_EVENT_TYPE) or DEFAULT_EVENT_TYPE).strip())
        expected = compute_signature(self._secret, timestamp_s=timestamp_s, event_id=event_id,
                                     event_type=event_type, body=body)
        candidates = _parse_signatures(raw_signature)
        if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
            raise SignatureError("webhook signature does not match", code="webhook_signature_invalid")
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookError("webhook body is not valid JSON", code="webhook_payload_invalid") from exc
        if not isinstance(payload, dict):
            raise WebhookError("webhook body must be a JSON object", code="webhook_payload_invalid")
        if self.store.contains(event_id):
            raise ReplayError("event id was already delivered", code="webhook_replayed")
        return WebhookEvent(event_id, event_type, timestamp_s, now,
                            hashlib.sha256(body).hexdigest(), payload)

    def handle(self, headers: Mapping[str, str], body: bytes, *,
               now_ms: int | None = None,
               run: Callable[[WebhookEvent], object] | None = None) -> Delivery:
        event = self.verify(headers, body, now_ms=now_ms)
        now = event.received_ms
        event_hash = hashlib.sha256(event.event_id.encode("utf-8")).hexdigest()
        if run is None:
            return Delivery("dry_run", event_hash, event.event_type, event.body_sha256, event.timestamp_s)
        if not self.store.claim(event.event_id, now // 1000):
            raise ReplayError("event id was already delivered", code="webhook_replayed")
        error_code: str | None = None
        try:
            run(event)
            outcome = "ok"
        except Exception as exc:  # a failed dispatch is receipted; the id stays claimed
            outcome = "error"
            error_code = str(getattr(exc, "code", type(exc).__name__))[:64]
        delivery = Delivery(outcome, event_hash, event.event_type,
                            event.body_sha256, event.timestamp_s, error_code)
        if self.receipts is not None:
            self.receipts.append("webhook.delivery", {
                **delivery.to_dict(), "received_ms": now,
                "event_id_chars": len(event.event_id), "payload_keys": len(event.payload)})
        return delivery


class WebhookHTTPHandler(BaseHTTPRequestHandler):
    """POST /webhook handler; rejects everything else and hides failure detail."""

    receiver: WebhookReceiver | None = None
    runner: Callable[[WebhookEvent], object] | None = None
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _send(self, status: int, payload: Mapping[str, Any]) -> None:
        data = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] not in ("/webhook", "/webhooks"):
            self._send(404, {"ok": False, "code": "not_found"})
            return
        receiver = self.receiver
        if receiver is None:
            self._send(500, {"ok": False, "code": "webhook_unconfigured"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            self._send(400, {"ok": False, "code": "webhook_body_invalid"})
            return
        if length > receiver.max_body_bytes:
            self._send(413, {"ok": False, "code": "webhook_body_too_large"})
            return
        body = self.rfile.read(length)
        headers = dict(self.headers.items())
        try:
            delivery = receiver.handle(headers, body, run=self.runner)
        except WebhookError as exc:
            status = 401 if isinstance(exc, SignatureError) else 409 if isinstance(exc, ReplayError) else 400
            self._send(status, {"ok": False, "code": exc.code})
        else:
            self._send(202, {"ok": True, **delivery.to_dict()})


class WebhookServer:
    """Loopback-only HTTP receiver around ``WebhookReceiver``."""

    def __init__(self, receiver: WebhookReceiver, *, host: str = "127.0.0.1",
                 port: int = 0, runner: Callable[[WebhookEvent], object] | None = None) -> None:
        host = "127.0.0.1" if host == "localhost" else host
        if host != "127.0.0.1":
            raise WebhookConfigError("webhook server binds to loopback only", code="webhook_host_invalid")
        handler = type("BoundWebhookHandler", (WebhookHTTPHandler,),
                       {"receiver": receiver, "runner": staticmethod(runner) if runner else None})
        self._server = ThreadingHTTPServer((host, int(port)), handler)
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/webhook"

    def start(self) -> "WebhookServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def serve_forever(self) -> None:
        try:
            self._server.serve_forever()
        finally:
            self._server.server_close()

    def __enter__(self) -> "WebhookServer":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()
