"""NOCA task trace import: ``traj.jsonl`` + ``summary.json`` -> Savvy records.

A NOCA run records one JSON event per line in ``traj.jsonl`` and a
``summary.json`` beside it. This module imports both clean-room (the interface
is Apache-2.0 NOCA, no code copied):

* every recorded field is preserved -- the import is lossless for anything
  that is not a secret;
* tokens, passwords, API keys, authorization/cookie headers and explicit
  secret values are replaced with ``[REDACTED]`` before anything is written;
* each event becomes a Savvy observation record and one hash-chained receipt
  carrying only hashes and fixed metadata (never a body, image or secret);
* a screenshot field is decoded to its PNG bytes and content-addressed when
  an :class:`~savvy.noca_controllers.ArtifactStore` is injected.

The receipt chain is the audit trail: :meth:`TraceImport.verify` re-walks it,
and any tampering with a stored receipt fails the hash check.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .noca_controllers import Artifact, ArtifactStore, decode_image_payload
from .receipts import ReceiptLog, verify

REDACTED = "[REDACTED]"
MAX_EVENT_BYTES = 16 * 1024 * 1024

#: Keys whose value is a secret regardless of content.
_SECRET_KEY = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|authorization|cookie"
    r"|credential|private[_-]?key|session[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)
#: ``Bearer <credential>`` inside any string value.
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
#: Minimum length for an explicitly supplied secret to be scrubbed textually.
_MIN_SECRET_LEN = 4


class TraceFormatError(ValueError):
    """A trace file is not the recorded JSONL/JSON shape."""

    def __init__(self, message: str, *, line: int | None = None) -> None:
        self.line = line
        super().__init__(f"line {line}: {message}" if line is not None else message)


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scrub_text(text: str, secrets: tuple[str, ...]) -> str:
    text = _BEARER.sub(lambda match: f"{match.group(1)} {REDACTED}", text)
    for secret in secrets:
        if secret and len(secret) >= _MIN_SECRET_LEN and secret in text:
            text = text.replace(secret, REDACTED)
    return text


def redact_value(value: Any, *, secrets: Iterable[str] = (),
                 _path: str = "") -> tuple[Any, list[str]]:
    """Deep-copy ``value`` with secrets redacted; return (copy, redacted paths).

    Key-based redaction replaces a whole secret-bearing value; string values
    are also scrubbed of ``Bearer`` credentials and explicit secret values.
    Everything else is preserved exactly (order, numbers, booleans, nulls).
    """
    secret_values = tuple(str(secret) for secret in secrets if secret)
    redacted: list[str] = []

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for key, item in node.items():
                name = str(key)
                child = f"{path}.{name}" if path else name
                if _SECRET_KEY.search(name):
                    out[key] = REDACTED
                    redacted.append(child)
                else:
                    out[key] = walk(item, child)
            return out
        if isinstance(node, list):
            return [walk(item, f"{path}[{index}]") for index, item in enumerate(node)]
        if isinstance(node, str):
            cleaned = _scrub_text(node, secret_values)
            if cleaned != node:
                redacted.append(path)
            return cleaned
        return node

    return walk(value, _path), redacted


def _event_kind(event: Mapping[str, Any]) -> str:
    for key in ("kind", "type", "event"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "event"


def _status_code(event: Mapping[str, Any]) -> int | None:
    value = event.get("status_code")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _screen_bytes(fields: Mapping[str, Any]) -> bytes | None:
    """Decode the first PNG image field, if the event recorded one.

    A malformed image field is kept verbatim in the imported fields and
    simply yields no artifact: losslessness wins over evidence extraction.
    """
    candidates: list[Mapping[str, Any]] = [fields]
    nested = fields.get("body")
    if isinstance(nested, Mapping):
        candidates.append(nested)
    for candidate in candidates:
        for key in ("screenshot", "image", "png"):
            try:
                image = decode_image_payload(candidate.get(key))
            except Exception:  # not a decodable image: no artifact, fields kept
                image = None
            if image is not None:
                return image
    return None


@dataclass
class ImportedEvent:
    """One redacted trace event: complete fields, evidence hashes, receipt."""

    index: int
    kind: str
    fields: dict[str, Any]
    redacted: list[str] = field(default_factory=list)
    artifact: Artifact | None = None
    screen_sha256: str = ""
    receipt_hash: str = ""

    def observation(self) -> dict[str, Any]:
        """Savvy observation record for this event (redacted fields only)."""
        return {
            "source": "noca",
            "seq": self.index,
            "kind": self.kind,
            "service": self.fields.get("service"),
            "route": self.fields.get("route") or self.fields.get("tool"),
            "mutating": bool(self.fields.get("mutating", False)),
            "status_code": _status_code(self.fields),
            "artifact_sha256": self.artifact.digest if self.artifact else "",
            "screen_sha256": self.screen_sha256,
            "fields": self.fields,
        }


@dataclass
class TraceImport:
    """Result of importing one recorded NOCA run."""

    summary: dict[str, Any]
    events: list[ImportedEvent]
    receipts_path: str
    redacted_summary: list[str] = field(default_factory=list)

    def observations(self) -> list[dict[str, Any]]:
        return [event.observation() for event in self.events]

    def verify(self) -> tuple[bool, str]:
        """Re-walk the receipt chain: True only when every hash links."""
        return verify(self.receipts_path)


def _load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    text = Path(path).read_text(encoding="utf-8")
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        if len(line.encode("utf-8")) > MAX_EVENT_BYTES:
            raise TraceFormatError("event exceeds the size limit", line=number)
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise TraceFormatError(f"invalid JSON: {exc}", line=number) from exc
        if not isinstance(event, dict):
            raise TraceFormatError("event must be a JSON object", line=number)
        events.append(event)
    return events


def _load_summary(path: str | Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        summary = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise TraceFormatError(f"summary is not JSON: {exc}") from exc
    if not isinstance(summary, dict):
        raise TraceFormatError("summary must be a JSON object")
    return summary


def import_trace(traj_path: str | Path,
                 summary_path: str | Path | None = None,
                 receipts_path: str | Path | None = None, *,
                 receipts: ReceiptLog | None = None,
                 artifacts: ArtifactStore | None = None,
                 secrets: Iterable[str] = ()) -> TraceImport:
    """Import a recorded NOCA run, writing redacted hash-chained receipts.

    ``secrets`` are extra secret values to scrub from every string (for
    example the service token of the run). Pass ``receipts`` to append to an
    existing log, or ``receipts_path`` to open a new one; one of them is
    required so an import is never silently un-audited.
    """
    if receipts is None:
        if receipts_path is None:
            raise ValueError("receipts_path or receipts is required")
        receipts = ReceiptLog(receipts_path)
    raw_events = _load_jsonl(traj_path)
    raw_summary = _load_summary(summary_path)
    secrets = tuple(secrets)

    summary, summary_paths = redact_value(raw_summary, secrets=secrets)
    receipts.append("noca.trace.summary", {
        "source": "noca-trace",
        "summary_sha256": _sha256(_canonical(summary)),
        "event_count": len(raw_events),
        "redacted_count": len(summary_paths),
    })

    imported: list[ImportedEvent] = []
    for index, raw in enumerate(raw_events):
        fields, redacted_paths = redact_value(raw, secrets=secrets)
        screen = _screen_bytes(fields)
        artifact = None
        if screen is not None and artifacts is not None:
            artifact = artifacts.put(screen, "image/png")
        event = ImportedEvent(
            index=index,
            kind=_event_kind(fields),
            fields=fields,
            redacted=redacted_paths,
            artifact=artifact,
            screen_sha256=_sha256(screen) if screen is not None else "",
        )
        record = receipts.append("noca.trace.event", {
            "source": "noca-trace",
            "event_index": index,
            "event_kind": event.kind[:80],
            "service": str(fields.get("service", ""))[:40],
            "route": str(fields.get("route") or fields.get("tool") or "")[:120],
            "method": str(fields.get("method", "")).upper()[:10],
            "mutating": bool(fields.get("mutating", False)),
            "status_code": _status_code(fields),
            "event_sha256": _sha256(_canonical(fields)),
            "screen_sha256": event.screen_sha256,
            "artifact_sha256": artifact.digest if artifact else "",
            "redacted_count": len(redacted_paths),
        })
        event.receipt_hash = record["hash"]
        imported.append(event)

    return TraceImport(summary=summary, events=imported,
                       receipts_path=str(Path(receipts.path)),
                       redacted_summary=summary_paths)


def compile_replay_plan(imported: TraceImport) -> dict[str, Any]:
    """Deterministic action list + screenshot refs from an imported trace.

    Session replay is zero-model by construction: every recorded tool call
    becomes one step in recorded order (service, method, path, route, args
    body -- already redacted at import), and every screenshot-bearing event
    becomes an evidence reference by content hash. Events with no routeable
    call are counted, not guessed.
    """
    if not isinstance(imported, TraceImport):
        raise TypeError("imported must be a TraceImport")
    steps: list[dict[str, Any]] = []
    screenshots: list[dict[str, Any]] = []
    skipped = 0
    response_kinds = ("tool.response", "action.result")
    for event in imported.events:
        fields = event.fields
        service = fields.get("service")
        method = fields.get("method")
        path = fields.get("path")
        route = fields.get("route") or fields.get("tool")
        is_response = event.kind in response_kinds or event.kind.endswith(".response")
        if (not is_response and isinstance(service, str) and isinstance(method, str)
                and isinstance(path, str) and isinstance(route, str)
                and service and method and path and route):
            steps.append({
                "index": len(steps),
                "event_index": event.index,
                "service": service,
                "method": method.upper(),
                "path": path,
                "route": route,
                "mutating": bool(fields.get("mutating", False)),
                "args": fields.get("body") if isinstance(fields.get("body"), dict) else None,
                "status_code": _status_code(fields),
            })
        else:
            skipped += 1
        if event.screen_sha256 or event.artifact is not None:
            screenshots.append({
                "event_index": event.index,
                "sha256": event.screen_sha256,
                "artifact_sha256": event.artifact.digest if event.artifact else "",
                "artifact_path": event.artifact.path if event.artifact else "",
            })
    return {
        "version": 1,
        "source": "noca-trace",
        "steps": steps,
        "screenshots": screenshots,
        "skipped_events": skipped,
        "model_calls": 0,
    }
