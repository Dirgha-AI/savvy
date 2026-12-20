"""Reconciliation write-ahead journal: record before dispatch, reconcile on resume.

Every action is journaled as ``in_flight`` *before* dispatch, then marked
``verified`` or ``failed`` once observed. A crash leaves ``in_flight``
entries whose outcome is uncertain. On resume, :meth:`ActionJournal.reconcile`
asks an injected probe what actually happened and never replays blindly:

* probe says ``applied`` -> entry becomes ``verified`` (with evidence code);
* probe says ``not_applied`` -> entry becomes ``not_applied`` and is the only
  kind of entry :meth:`plan_resume` lists as safe to run again;
* probe says ``unknown`` (or raises) -> entry stays ``uncertain`` and is
  listed as needing a human.

The journal is append-only JSONL; action payloads are redacted and truncated
before they are written. A repeated ``begin`` for an ``in_flight`` or
``verified`` idempotency key is refused as a duplicate submission.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .noca_tasks import sanitize_event_data

STATES = ("in_flight", "verified", "failed", "uncertain", "not_applied")
PROBE_OUTCOMES = ("applied", "not_applied", "unknown")
DUPLICATE_BLOCKING = ("in_flight", "verified", "uncertain")


class JournalError(RuntimeError):
    """Base for journal refusals; ``code`` is the stable typed name."""

    code = "journal_error"


class DuplicateAction(JournalError):
    """An idempotency key is already in flight or verified."""

    code = "duplicate_action"


class InvalidJournalState(JournalError):
    code = "invalid_journal_state"


@dataclass(frozen=True)
class JournalEntry:
    """Latest journaled state of one action key."""

    idempotency_key: str
    step_id: str
    action: dict[str, Any]
    state: str
    seq: int
    evidence: str = ""
    ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "step_id": self.step_id,
            "action": self.action,
            "state": self.state,
            "seq": self.seq,
            "evidence": self.evidence,
            "ts": self.ts,
        }


@dataclass
class ResumePlan:
    """What a resumed run may do: replay only confirmed not-applied steps."""

    replay: list[JournalEntry] = field(default_factory=list)
    uncertain: list[JournalEntry] = field(default_factory=list)
    verified: list[JournalEntry] = field(default_factory=list)
    failed: list[JournalEntry] = field(default_factory=list)


class ActionJournal:
    """Append-only write-ahead action journal with reconciliation."""

    def __init__(self, path: str | Path,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._seq = 0
        self._order: list[str] = []
        self._entries: dict[str, JournalEntry] = {}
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
                raise JournalError(f"line {number}: corrupt journal JSON") from exc
            if not isinstance(record, dict) or "idempotency_key" not in record:
                raise JournalError(f"line {number}: malformed journal record")
            key = str(record["idempotency_key"])
            state = str(record.get("state", ""))
            if state not in STATES:
                raise JournalError(f"line {number}: unknown state {state!r}")
            self._seq = max(self._seq, int(record.get("seq", 0)))
            entry = JournalEntry(
                idempotency_key=key,
                step_id=str(record.get("step_id", "")),
                action=dict(record.get("action") or {}),
                state=state,
                seq=int(record.get("seq", 0)),
                evidence=str(record.get("evidence", "")),
                ts=float(record.get("ts", 0.0)),
            )
            self._entries[key] = entry
            if key not in self._order:
                self._order.append(key)

    def _append(self, key: str, step_id: str, action: Mapping[str, Any],
                state: str, evidence: str) -> JournalEntry:
        self._seq += 1
        entry = JournalEntry(
            idempotency_key=key, step_id=step_id,
            action=dict(action), state=state, seq=self._seq,
            evidence=evidence, ts=round(float(self._clock()), 3))
        record = {
            "seq": entry.seq,
            "idempotency_key": key,
            "step_id": step_id,
            "action": sanitize_event_data(action),
            "state": state,
            "evidence": evidence,
            "ts": entry.ts,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        self._entries[key] = entry
        if key not in self._order:
            self._order.append(key)
        return entry

    # -- write-ahead operations -------------------------------------------
    def begin(self, idempotency_key: str, action: Mapping[str, Any], *,
              step_id: str = "") -> JournalEntry:
        """Journal an action as in_flight BEFORE dispatch (duplicate-safe)."""
        key = self._key(idempotency_key)
        if not isinstance(action, Mapping):
            raise TypeError("action must be a mapping")
        existing = self._entries.get(key)
        if existing is not None and existing.state in DUPLICATE_BLOCKING:
            raise DuplicateAction(
                f"action {key!r} is already {existing.state}; duplicate submit refused")
        return self._append(key, step_id, action, "in_flight", "")

    def complete(self, idempotency_key: str, *, state: str = "verified",
                 evidence: str = "") -> JournalEntry:
        if state not in ("verified", "failed"):
            raise ValueError("complete state must be 'verified' or 'failed'")
        entry = self._current(idempotency_key)
        if entry.state not in ("in_flight", "uncertain"):
            raise InvalidJournalState(
                f"action {entry.idempotency_key!r} is {entry.state}; cannot complete")
        return self._append(entry.idempotency_key, entry.step_id, entry.action,
                            state, str(evidence or ""))

    def mark_uncertain(self, idempotency_key: str,
                       reason_code: str = "interrupted") -> JournalEntry:
        entry = self._current(idempotency_key)
        if entry.state != "in_flight":
            raise InvalidJournalState(
                f"action {entry.idempotency_key!r} is {entry.state}; not in_flight")
        return self._append(entry.idempotency_key, entry.step_id, entry.action,
                            "uncertain", str(reason_code or "uncertain"))

    # -- reconciliation ----------------------------------------------------
    def reconcile(self, probe: Callable[[JournalEntry], str]) -> dict[str, Any]:
        """Resolve in_flight/uncertain entries from observed state (never replay)."""
        if not callable(probe):
            raise TypeError("probe must be callable")
        applied: list[str] = []
        replayable: list[str] = []
        uncertain: list[str] = []
        for key in self._order:
            entry = self._entries[key]
            if entry.state not in ("in_flight", "uncertain"):
                continue
            try:
                outcome = probe(entry)
            except Exception:  # an unreadable world is uncertain, never "not applied"
                outcome = "unknown"
            if outcome == "applied":
                self._append(key, entry.step_id, entry.action, "verified",
                             "reconciled_applied")
                applied.append(key)
            elif outcome == "not_applied":
                self._append(key, entry.step_id, entry.action, "not_applied",
                             "reconciled_not_applied")
                replayable.append(key)
            else:
                self._append(key, entry.step_id, entry.action, "uncertain",
                             "needs_human")
                uncertain.append(key)
        return {"applied": applied, "replayable": replayable,
                "uncertain": uncertain}

    def plan_resume(self) -> ResumePlan:
        plan = ResumePlan()
        for key in self._order:
            entry = self._entries[key]
            if entry.state == "not_applied":
                plan.replay.append(entry)
            elif entry.state == "uncertain":
                plan.uncertain.append(entry)
            elif entry.state == "verified":
                plan.verified.append(entry)
            elif entry.state == "failed":
                plan.failed.append(entry)
        return plan

    def entries(self) -> list[JournalEntry]:
        return [self._entries[key] for key in self._order]

    def status(self, idempotency_key: str) -> str:
        return self._current(idempotency_key).state

    # -- internals ---------------------------------------------------------
    def _key(self, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        return value.strip()

    def _current(self, idempotency_key: str) -> JournalEntry:
        key = self._key(idempotency_key)
        try:
            return self._entries[key]
        except KeyError:
            raise JournalError(f"no journal entry for {key!r}") from None
