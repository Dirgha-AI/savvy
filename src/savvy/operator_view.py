"""Live operator view (frame stream) and takeover lease with receipts.

The operator view is a bounded, cursor-based frame ring plus a single-holder
takeover lease:

- ``grab(width, height)`` calls an injected capture callable (fail closed; no
  callable means no frames), hashes the frame, keeps only the newest bounded
  frames in memory and receipts the digest -- never the pixels.
- ``events(after, limit, include_bytes)`` and ``sse(after)`` page frames for
  an SSE client; a cursor older than the ring fails closed (``cursor_expired``)
  so the operator resyncs instead of silently skipping frames.
- ``acquire`` / ``heartbeat`` / ``release`` manage one active lease with a TTL
  and optional on-acquire/on-release hooks (e.g. pause and resume the agent).
- ``inject`` routes a manual takeover action through the safety gate while the
  lease is active: dry-run plan by default, optional dispatcher for live
  execution. Every state change and action writes a hash-chained receipt
  (operator and lease digests, action-kind and action-text digest/length, never
  the raw text or the lease id).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog

MAX_FRAMES = 32
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
DEFAULT_TTL_S = 60
MAX_TTL_S = 3600


class OperatorError(ValueError):
    """Base class for typed operator-view failures."""

    code = "operator_error"


class FrameCaptureError(OperatorError):
    code = "frame_capture_failed"


class CursorExpired(OperatorError):
    code = "cursor_expired"


class TakeoverRequired(OperatorError):
    code = "takeover_required"


class TakeoverConflict(OperatorError):
    code = "takeover_conflict"


class LeaseExpired(OperatorError):
    code = "lease_expired"


class TakeoverDenied(OperatorError):
    code = "takeover_denied"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def parse_action(action: Action | Mapping[str, Any]) -> Action:
    """Validate an operator action (an ``Action`` or ``{kind, text, target}``)."""
    if isinstance(action, Action):
        return action
    if not isinstance(action, Mapping):
        raise OperatorError("action must be an Action or an object")
    unknown = set(action) - {"kind", "text", "target"}
    if unknown:
        raise OperatorError(f"action has unknown fields: {sorted(unknown)}")
    kind, text, target = action.get("kind"), action.get("text", ""), action.get("target", "")
    if not isinstance(kind, str) or not isinstance(text, str) or not isinstance(target, str):
        raise OperatorError("action kind, text and target must be strings")
    if not kind.strip():
        raise OperatorError("action kind must be a non-empty string")
    return Action(kind=kind.strip(), text=text, target=target)


@dataclass(frozen=True)
class FrameRecord:
    seq: int
    sha256: str
    width: int
    height: int
    captured_at_ms: int
    bytes_len: int
    payload: bytes = field(repr=False, default=b"")

    def to_event(self, include_bytes: bool = False) -> dict:
        event: dict[str, Any] = {
            "seq": self.seq, "sha256": self.sha256, "width": self.width,
            "height": self.height, "captured_at_ms": self.captured_at_ms,
            "bytes": self.bytes_len,
        }
        if include_bytes:
            event["image_b64"] = base64.b64encode(self.payload).decode("ascii")
        return event


@dataclass(frozen=True)
class TakeoverLease:
    lease_id: str = field(repr=False)
    operator: str
    acquired_at_ms: int
    expires_at_ms: int
    actions: int = 0

    def to_public_dict(self, now_ms: int) -> dict:
        return {
            "active": True,
            "operator": _digest(self.operator),
            "lease": _digest(self.lease_id),
            "acquired_at_ms": self.acquired_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "remaining_ms": max(0, self.expires_at_ms - now_ms),
            "actions": self.actions,
        }


@dataclass(frozen=True)
class TakeoverPlan:
    decision: str
    status: str
    reason: str
    action_kind: str
    operator: str

    def to_dict(self) -> dict:
        return {
            "decision": self.decision, "status": self.status, "reason": self.reason,
            "action_kind": self.action_kind, "operator": self.operator,
        }


class OperatorView:
    """Bounded frame stream plus single-holder takeover lease."""

    def __init__(
        self,
        capture: Callable[[int, int], bytes] | None = None,
        *,
        receipts: ReceiptLog | None = None,
        clock_ms: Callable[[], int] | None = None,
        dispatcher: Callable[[Action], Any] | None = None,
        on_acquire: Callable[[TakeoverLease], None] | None = None,
        on_release: Callable[[TakeoverLease, str], None] | None = None,
        max_frames: int = MAX_FRAMES,
        max_bytes: int = MAX_PAYLOAD_BYTES,
    ) -> None:
        if capture is not None and not callable(capture):
            raise OperatorError("capture must be callable")
        if dispatcher is not None and not callable(dispatcher):
            raise OperatorError("dispatcher must be callable")
        if not isinstance(max_frames, int) or not 1 <= max_frames <= MAX_FRAMES:
            raise OperatorError(f"max_frames must be in [1, {MAX_FRAMES}]")
        if not isinstance(max_bytes, int) or not 1024 <= max_bytes <= MAX_PAYLOAD_BYTES:
            raise OperatorError(f"max_bytes must be in [1024, {MAX_PAYLOAD_BYTES}]")
        self.capture = capture
        self.receipts = receipts
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.dispatcher = dispatcher
        self.on_acquire = on_acquire
        self.on_release = on_release
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self._frames: deque[FrameRecord] = deque()
        self._bytes_held = 0
        self._next_seq = 0
        self._lease: TakeoverLease | None = None
        # The task HTTP server is a ThreadingHTTPServer, so every public
        # method may run concurrently on different request threads.
        self._lock = threading.RLock()

    # -- frame stream --------------------------------------------------------
    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._next_seq - 1

    def grab(self, width: int, height: int) -> FrameRecord:
        with self._lock:
            if self.capture is None:
                raise FrameCaptureError("no capture backend configured")
            for name, value in (("width", width), ("height", height)):
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise FrameCaptureError(f"{name} must be a positive integer")
            try:
                data = self.capture(width, height)
            except Exception as exc:
                raise FrameCaptureError(f"capture failed: {type(exc).__name__}") from None
            if not isinstance(data, (bytes, bytearray)):
                raise FrameCaptureError("capture must return bytes")
            data = bytes(data)
            if not data:
                raise FrameCaptureError("capture returned an empty frame")
            if len(data) > MAX_FRAME_BYTES:
                raise FrameCaptureError(f"frame exceeds {MAX_FRAME_BYTES} bytes")
            record = FrameRecord(
                seq=self._next_seq, sha256=hashlib.sha256(data).hexdigest(),
                width=width, height=height, captured_at_ms=int(self.clock_ms()),
                bytes_len=len(data), payload=data)
            self._next_seq += 1
            self._frames.append(record)
            self._bytes_held += len(data)
            while len(self._frames) > self.max_frames or (
                    self._bytes_held > self.max_bytes and len(self._frames) > 1):
                dropped = self._frames.popleft()
                self._bytes_held -= len(dropped.payload)
            self._receipt("operator.frame", {
                "seq": record.seq, "sha256": record.sha256,
                "width": width, "height": height, "bytes": record.bytes_len})
            return record

    def events(self, after: int = -1, limit: int = 50,
               include_bytes: bool = False) -> list[dict]:
        with self._lock:
            if isinstance(after, bool) or not isinstance(after, int) or after < -1:
                raise OperatorError("after must be an integer >= -1")
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0 or limit > 200:
                raise OperatorError("limit must be in [0, 200]")
            if self._frames and after < self._frames[0].seq - 1:
                raise CursorExpired(
                    f"cursor {after} predates retained frames from seq {self._frames[0].seq}")
            selected = [frame for frame in self._frames if frame.seq > after][:limit]
            return [frame.to_event(include_bytes=include_bytes) for frame in selected]

    def sse(self, after: int = -1, limit: int = 50,
            include_bytes: bool = False) -> str:
        chunks = []
        for event in self.events(after=after, limit=limit, include_bytes=include_bytes):
            payload = json.dumps(event, sort_keys=True, ensure_ascii=True)
            chunks.append(f"id: {event['seq']}\nevent: operator.frame\ndata: {payload}\n\n")
        return "".join(chunks)

    # -- takeover lease ------------------------------------------------------
    def _now(self) -> int:
        return int(self.clock_ms())

    def expire(self) -> None:
        with self._lock:
            lease = self._lease
            if lease is not None and self._now() >= lease.expires_at_ms:
                self._lease = None
                self._fire_release(lease, "expired")
                self._receipt("operator.takeover.expired", {
                    "lease": _digest(lease.lease_id), "operator": _digest(lease.operator),
                    "actions": lease.actions})

    def status(self) -> dict:
        with self._lock:
            self.expire()
            lease = self._lease
            if lease is None:
                return {"active": False, "latest_seq": self.latest_seq}
            out = lease.to_public_dict(self._now())
            out["latest_seq"] = self.latest_seq
            return out

    def acquire(self, operator: str, ttl_s: int = DEFAULT_TTL_S) -> TakeoverLease:
        with self._lock:
            if not isinstance(operator, str) or not operator.strip():
                raise OperatorError("operator must be a non-empty string")
            if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or not 1 <= ttl_s <= MAX_TTL_S:
                raise OperatorError(f"ttl_s must be in [1, {MAX_TTL_S}]")
            self.expire()
            if self._lease is not None:
                raise TakeoverConflict("a takeover lease is already active")
            now = self._now()
            lease = TakeoverLease(
                lease_id=secrets.token_hex(16), operator=operator.strip(),
                acquired_at_ms=now, expires_at_ms=now + ttl_s * 1000)
            self._lease = lease
            if self.on_acquire is not None:
                try:
                    self.on_acquire(lease)
                except Exception:
                    self._lease = None
                    raise OperatorError("on_acquire hook failed") from None
            self._receipt("operator.takeover.acquired", {
                "lease": _digest(lease.lease_id), "operator": _digest(lease.operator),
                "acquired_at_ms": lease.acquired_at_ms, "expires_at_ms": lease.expires_at_ms})
            return lease

    def _active(self, lease_id: str) -> TakeoverLease:
        with self._lock:
            self.expire()
            if self._lease is None:
                raise TakeoverRequired("no active takeover lease")
            if not isinstance(lease_id, str) or not hmac.compare_digest(
                    self._lease.lease_id, lease_id):
                raise TakeoverRequired("lease id does not match the active lease")
            return self._lease

    def heartbeat(self, lease_id: str, extend_s: int | None = None) -> TakeoverLease:
        with self._lock:
            lease = self._active(lease_id)
            if extend_s is not None:
                if isinstance(extend_s, bool) or not isinstance(extend_s, int) or not 1 <= extend_s <= MAX_TTL_S:
                    raise OperatorError(f"extend_s must be in [1, {MAX_TTL_S}]")
                lease = TakeoverLease(
                    lease_id=lease.lease_id, operator=lease.operator,
                    acquired_at_ms=lease.acquired_at_ms,
                    expires_at_ms=self._now() + extend_s * 1000, actions=lease.actions)
                self._lease = lease
            return lease

    def release(self, lease_id: str) -> None:
        with self._lock:
            lease = self._active(lease_id)
            self._lease = None
            self._fire_release(lease, "released")
            self._receipt("operator.takeover.released", {
                "lease": _digest(lease.lease_id), "operator": _digest(lease.operator),
                "actions": lease.actions})

    def force_release(self, reason: str = "revoked") -> bool:
        """Embedding-side stop: release any active lease and record why."""
        with self._lock:
            self.expire()
            lease = self._lease
            if lease is None:
                return False
            self._lease = None
            self._fire_release(lease, reason[:64] or "revoked")
            self._receipt("operator.takeover.released", {
                "lease": _digest(lease.lease_id), "operator": _digest(lease.operator),
                "actions": lease.actions, "reason": reason[:64] or "revoked"})
            return True

    def inject(self, lease_id: str, action: Action | Mapping[str, Any], *,
               approval_id: str | None = None) -> TakeoverPlan:
        with self._lock:
            lease = self._active(lease_id)
            parsed = self._parse_action(action)
            _risk, decision, reason = classify(parsed)
            status = "planned"
            detail = reason
            if decision is GateDecision.BLOCK:
                self._action_receipt(lease, parsed, decision, "blocked")
                raise TakeoverDenied(f"gate blocked takeover action: {reason}")
            if decision is GateDecision.CONFIRM and not approval_id:
                status = "needs_approval"
            elif self.dispatcher is None:
                detail = "no dispatcher configured; dry-run plan only"
            else:
                status, detail = self._dispatch(parsed)
            lease = TakeoverLease(
                lease_id=lease.lease_id, operator=lease.operator,
                acquired_at_ms=lease.acquired_at_ms, expires_at_ms=lease.expires_at_ms,
                actions=lease.actions + (1 if status == "executed" else 0))
            self._lease = lease
            self._action_receipt(lease, parsed, decision, status)
            return TakeoverPlan(decision=decision.value, status=status, reason=detail,
                                action_kind=parsed.kind, operator=_digest(lease.operator))

    @staticmethod
    def _parse_action(action: Action | Mapping[str, Any]) -> Action:
        return parse_action(action)

    def _dispatch(self, action: Action) -> tuple[str, str]:
        assert self.dispatcher is not None
        try:
            outcome = self.dispatcher(action)
        except Exception as exc:
            return "refused", f"dispatcher error: {type(exc).__name__}"
        if isinstance(outcome, Mapping):
            ok = bool(outcome.get("ok", True))
            detail = str(outcome.get("detail", ""))[:200]
        elif outcome is False:
            ok, detail = False, "dispatcher refused"
        elif outcome is True or outcome is None:
            ok, detail = True, "dispatched"
        else:
            ok, detail = False, f"dispatcher returned {type(outcome).__name__}"
        return ("executed" if ok else "refused"), (detail or ("dispatched" if ok else "refused"))

    def _fire_release(self, lease: TakeoverLease, reason: str) -> None:
        if self.on_release is None:
            return
        try:
            self.on_release(lease, reason)
        except Exception:
            pass

    def _action_receipt(self, lease: TakeoverLease, action: Action,
                        decision: GateDecision, status: str) -> None:
        self._receipt("operator.takeover.action", {
            "lease": _digest(lease.lease_id), "operator": _digest(lease.operator),
            "kind": action.kind,
            "text_sha256": _digest(action.text),
            "text_len": len(action.text),
            "target_sha256": _digest(action.target),
            "decision": decision.value, "status": status,
            "actions": lease.actions,
        })

    def _receipt(self, kind: str, payload: dict) -> None:
        if self.receipts is not None:
            self.receipts.append(kind, payload)
