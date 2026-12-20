"""NOCA-style task event stream, control semantics and trace export.

A task is an append-only stream of typed events persisted as JSONL (stdlib
only). Control verbs mirror the studied task surface:

* ``start`` / ``pause`` / ``resume`` / ``stop`` with explicit state rules --
  an illegal transition is a typed refusal, never a silent no-op;
* ``inject`` adds an operator message while the task is live;
* ``request_input`` / ``respond`` model the input-request handshake: a
  response must name a pending request id, and a request is answered once;
* ``feedback`` records reviewer notes separately from events.

Storage discipline (matches the studied task store): request bodies are
redacted and truncated before persistence, and response bodies are never
stored -- only their SHA-256 when the caller supplies one.

``export_trace`` writes ``traj.jsonl`` + ``summary.json`` in the NOCA trace
shape so :func:`savvy.noca_trace.import_trace` can round-trip the run.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .noca_trace import redact_value
from .privacy import redact_for_model

MAX_TEXT_CHARS = 2048
MAX_EVENT_BYTES = 16 * 1024 * 1024
LIVE_STATES = ("running", "paused")
STOP_STATUSES = ("stopped", "succeeded", "failed", "interrupted")


class TaskError(RuntimeError):
    """Base for task control refusals; ``code`` is the stable typed name."""

    code = "task_error"


class InvalidTransition(TaskError):
    code = "invalid_transition"


class UnknownRequest(TaskError):
    code = "unknown_request"


class RequestAlreadyAnswered(TaskError):
    code = "request_already_answered"


class TaskStoreError(TaskError):
    code = "store_error"


def _truncate(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) <= MAX_TEXT_CHARS:
            return value
        return value[:MAX_TEXT_CHARS] + f"...[truncated {len(value) - MAX_TEXT_CHARS}]"
    if isinstance(value, Mapping):
        return {key: _truncate(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_truncate(item) for item in value]
    return value


# Cryptographic digest field names (``*_sha256``, ``*_hash``) and hex shape.
# Textual identifier redaction must not corrupt a 64-hex digest that happens
# to contain a 10/12-digit substring.
_HASH_KEY = re.compile(r"(?:^|_)(?:hash|sha256)$", re.IGNORECASE)
_HEX_DIGEST = re.compile(r"^[0-9a-fA-F]{16,128}$")


def _scrub_strings(value: Any, key: str = "") -> Any:
    """Apply the privacy boundary (identifiers, secret assignments) to strings.

    Digest fields holding a pure hex string are preserved verbatim: redaction
    patterns are for user identifiers, not content hashes, and a random digest
    can accidentally contain a phone/Aadhaar-shaped digit run.
    """
    if isinstance(value, str):
        if _HASH_KEY.search(key) and _HEX_DIGEST.match(value):
            return value
        return redact_for_model(value)
    if isinstance(value, Mapping):
        return {k: _scrub_strings(item, key=str(k)) for k, item in value.items()}
    if isinstance(value, list):
        return [_scrub_strings(item, key="") for item in value]
    return value


def sanitize_event_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Redact secrets, truncate long text, drop response bodies."""
    if not isinstance(data, Mapping):
        raise TypeError("event data must be a mapping")
    cleaned, _ = redact_value(dict(data))
    for key in ("response_body", "body_response", "response"):
        cleaned.pop(key, None)
    return _truncate(_scrub_strings(cleaned))


class TaskStore:
    """Append-only JSONL task event store with monotonic per-task seq."""

    def __init__(self, path: str | Path,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._events: list[dict[str, Any]] = []
        if self.path.exists():
            self._load()

    def _load(self) -> None:
        for number, line in enumerate(
                self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise TaskStoreError(f"line {number}: corrupt event JSON") from exc
            if not isinstance(record, dict) or "seq" not in record:
                raise TaskStoreError(f"line {number}: malformed event record")
            self._events.append(record)

    def append(self, task_id: str, kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        seq = sum(1 for event in self._events if event["task_id"] == task_id)
        record = {
            "seq": seq,
            "task_id": task_id,
            "kind": kind.strip(),
            "ts": round(float(self._clock()), 3),
            "data": sanitize_event_data(data),
        }
        encoded = json.dumps(record, sort_keys=True, ensure_ascii=True)
        if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
            raise TaskStoreError("event exceeds the size limit")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(encoded + "\n")
        self._events.append(record)
        return record

    def events(self, task_id: str | None = None,
               limit: int | None = None) -> list[dict[str, Any]]:
        selected = [event for event in self._events
                    if task_id is None or event["task_id"] == task_id]
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be >= 0")
            selected = selected[-limit:] if limit else []
        return [dict(event) for event in selected]

    def task_ids(self) -> list[str]:
        seen: list[str] = []
        for event in self._events:
            if event["task_id"] not in seen:
                seen.append(event["task_id"])
        return seen


class TaskControl:
    """Typed control verbs over one task's event stream."""

    def __init__(self, store: TaskStore, task_id: str) -> None:
        if not isinstance(store, TaskStore):
            raise TypeError("store must be a TaskStore")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        self.store = store
        self.task_id = task_id.strip()

    # -- derived state -----------------------------------------------------
    def _events(self) -> list[dict[str, Any]]:
        return self.store.events(self.task_id)

    def state(self) -> dict[str, Any]:
        events = self._events()
        status = "not_started"
        pending: dict[str, dict[str, Any]] = {}
        answered: set[str] = set()
        request_count = error_count = feedback_count = 0
        for event in events:
            kind, data = event["kind"], event["data"]
            if kind == "task.started":
                status = "running"
            elif kind == "task.paused":
                status = "paused"
            elif kind == "task.resumed":
                status = "running"
            elif kind == "task.stopped":
                status = str(data.get("status") or "stopped")
            elif kind == "task.input_requested":
                pending[str(data.get("request_id", ""))] = data
            elif kind == "task.responded":
                answered.add(str(data.get("request_id", "")))
                pending.pop(str(data.get("request_id", "")), None)
            elif kind == "action.requested":
                request_count += 1
            elif kind == "action.result":
                request_count += 1
                code = data.get("status_code")
                if isinstance(code, int) and not 200 <= code < 300:
                    error_count += 1
            elif kind == "task.feedback":
                feedback_count += 1
        return {
            "task_id": self.task_id,
            "status": status,
            "event_count": len(events),
            "request_count": request_count,
            "error_count": error_count,
            "feedback_count": feedback_count,
            "pending_requests": sorted(pending),
            "answered_requests": sorted(answered),
        }

    def _require_live(self, action: str) -> str:
        status = self.state()["status"]
        if status not in LIVE_STATES:
            raise InvalidTransition(
                f"cannot {action} task {self.task_id!r} in state {status!r}")
        return status

    # -- lifecycle ---------------------------------------------------------
    def start(self, query: str = "") -> dict[str, Any]:
        if self.state()["status"] != "not_started":
            raise InvalidTransition(f"task {self.task_id!r} already started")
        return self.store.append(self.task_id, "task.started", {"query": query})

    def pause(self) -> dict[str, Any]:
        if self._require_live("pause") != "running":
            raise InvalidTransition("task is already paused")
        return self.store.append(self.task_id, "task.paused", {})

    def resume(self) -> dict[str, Any]:
        if self._require_live("resume") != "paused":
            raise InvalidTransition("task is not paused")
        return self.store.append(self.task_id, "task.resumed", {})

    def stop(self, status: str = "stopped") -> dict[str, Any]:
        if status not in STOP_STATUSES:
            raise ValueError(f"status must be one of {STOP_STATUSES}, got {status!r}")
        self._require_live("stop")
        return self.store.append(self.task_id, "task.stopped", {"status": status})

    # -- operator controls -------------------------------------------------
    def inject(self, message: str) -> dict[str, Any]:
        self._require_live("inject into")
        return self.store.append(self.task_id, "task.injected", {"message": message})

    def request_input(self, prompt: str) -> str:
        self._require_live("request input from")
        existing = self.state()["pending_requests"]
        request_id = f"req-{len(existing) + len(self.state()['answered_requests']) + 1}"
        self.store.append(self.task_id, "task.input_requested",
                          {"request_id": request_id, "prompt": prompt})
        return request_id

    def respond(self, request_id: str, message: str) -> dict[str, Any]:
        state = self.state()
        if request_id in state["answered_requests"]:
            raise RequestAlreadyAnswered(f"request {request_id!r} was already answered")
        if request_id not in state["pending_requests"]:
            raise UnknownRequest(f"no pending input request {request_id!r}")
        return self.store.append(self.task_id, "task.responded",
                                 {"request_id": request_id, "message": message})

    def feedback(self, text: str, *, kind: str = "note") -> dict[str, Any]:
        return self.store.append(self.task_id, "task.feedback",
                                 {"kind": kind, "text": text})

    def record_action(self, service: str, method: str, path: str, route: str,
                      *, mutating: bool = False, request_body: Mapping[str, Any] | None = None,
                      status_code: int | None = None,
                      response_sha256: str = "") -> dict[str, Any]:
        """Record a dispatched action: request summary now, result when known."""
        self._require_live("record an action for")
        requested = self.store.append(self.task_id, "action.requested", {
            "service": service, "method": method, "path": path, "route": route,
            "mutating": bool(mutating), "request_body": request_body,
        })
        if status_code is not None:
            self.store.append(self.task_id, "action.result", {
                "service": service, "method": method, "path": path, "route": route,
                "mutating": bool(mutating), "status_code": status_code,
                "response_sha256": response_sha256,
            })
        return requested


def export_trace(store: TaskStore, task_id: str, out_dir: str | Path) -> dict[str, Any]:
    """Write traj.jsonl + summary.json for one task (NOCA trace shape)."""
    events = store.events(task_id)
    if not events:
        raise TaskError(f"task {task_id!r} has no events to export")
    control = TaskControl(store, task_id)
    state = control.state()
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    traj_path = target / "traj.jsonl"
    summary_path = target / "summary.json"
    lines: list[str] = []
    for event in events:
        data = event["data"]
        mapped: dict[str, Any] = {
            "kind": event["kind"],
            "type": event["kind"],
            "seq": event["seq"],
            "ts": event["ts"],
        }
        for key in ("service", "route", "method", "path", "mutating",
                    "status_code", "request_body", "response_sha256",
                    "request_id", "status", "message", "prompt", "text"):
            if key in data:
                mapped[key] = data[key]
        cleaned, _ = redact_value(mapped)
        lines.append(json.dumps(cleaned, sort_keys=True, ensure_ascii=True))
    text = "\n".join(lines) + "\n"
    traj_path.write_text(text, encoding="utf-8")
    summary = {
        "task_id": task_id,
        "status": state["status"],
        "event_count": len(events),
        "request_count": state["request_count"],
        "error_count": state["error_count"],
        "feedback_count": state["feedback_count"],
        "events_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "exported_by": "savvy-noca",
    }
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
    return {"traj_path": str(traj_path), "summary_path": str(summary_path),
            "event_count": len(events), "summary": summary}
