"""Persistent user memory: append-only, hash-chained, tombstoned.

Notes survive across sessions in a ``0600`` JSONL file. Every line is a record
(``note``, ``update`` or ``tombstone``) carrying ``prev`` (the previous line's
hash) and its own ``hash``, so the file is a hash chain. Forgetting never
deletes a note: it appends a tombstone that keeps the note id, reason, time
and the SHA-256 of the text, while the text itself is dropped from the active
set.

Fail closed: text that :func:`savvy.privacy.contains_sensitive` would redact is
refused outright; a store that does not verify (broken chain, mismatched hash,
forged text digest, tombstone for an unknown note) raises
:class:`MemoryIntegrityError` on load and makes ``verify()`` return ``False``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .memory import MAX_TEXT, Note, _ID, _clean_tags, _tokens
from .privacy import contains_sensitive

STORE_VERSION = "savvy-persistent-memory-v1"
GENESIS = "0" * 64
KINDS = ("note", "update", "tombstone")


class MemoryIntegrityError(RuntimeError):
    """The store failed verification; entries cannot be trusted."""


class MemoryStoreError(RuntimeError):
    """A memory operation was refused (unknown note, already forgotten)."""


def _canonical(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_hash(record: dict) -> str:
    """SHA-256 over the record's canonical JSON without its ``hash`` field."""
    body = {key: value for key, value in record.items() if key != "hash"}
    return hashlib.sha256(_canonical(body)).hexdigest()


@contextlib.contextmanager
def _lock(path: Path):
    """Advisory exclusive lock so concurrent writers chain onto the real tail."""
    with open(path.with_name(path.name + ".lock"), "a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@dataclass(frozen=True)
class MemoryEntry:
    """One parsed record line."""

    kind: str
    note_id: str
    text: str
    tags: tuple[str, ...]
    at: float
    prev: str
    hash: str
    reason: str = ""
    text_sha256: str = ""

    def to_dict(self) -> dict:
        return {"kind": self.kind, "note_id": self.note_id, "text": self.text,
                "tags": list(self.tags), "at": self.at, "prev": self.prev,
                "hash": self.hash, "reason": self.reason,
                "text_sha256": self.text_sha256}


def _entry(record: dict, line_number: int) -> MemoryEntry:
    if not isinstance(record, dict):
        raise MemoryIntegrityError(f"line {line_number}: record is not an object")
    kind = record.get("kind")
    if kind not in KINDS:
        raise MemoryIntegrityError(f"line {line_number}: unknown kind {kind!r}")
    note_id = record.get("note_id")
    if not isinstance(note_id, str) or not note_id:
        raise MemoryIntegrityError(f"line {line_number}: missing note_id")
    text = record.get("text", "")
    if not isinstance(text, str):
        raise MemoryIntegrityError(f"line {line_number}: text is not a string")
    tags = record.get("tags", [])
    try:
        clean_tags = _clean_tags(tags)
    except ValueError as exc:
        raise MemoryIntegrityError(f"line {line_number}: {exc}") from exc
    try:
        at = float(record.get("at", 0.0))
    except (TypeError, ValueError) as exc:
        raise MemoryIntegrityError(f"line {line_number}: bad timestamp") from exc
    return MemoryEntry(kind=kind, note_id=note_id, text=text, tags=clean_tags,
                       at=at, prev=str(record.get("prev", "")),
                       hash=str(record.get("hash", "")),
                       reason=str(record.get("reason", "")),
                       text_sha256=str(record.get("text_sha256", "")))


def _check_record(entry: MemoryEntry, raw: dict, prev_hash: str,
                  line_number: int) -> str:
    if entry.prev != prev_hash:
        raise MemoryIntegrityError(
            f"line {line_number}: chain broken (prev {entry.prev[:12]} != {prev_hash[:12]})")
    if record_hash(raw) != entry.hash:
        raise MemoryIntegrityError(f"line {line_number}: hash mismatch")
    if entry.kind == "tombstone":
        if entry.text:
            raise MemoryIntegrityError(f"line {line_number}: tombstone carries text")
    elif _digest(entry.text) != entry.text_sha256:
        raise MemoryIntegrityError(f"line {line_number}: text digest mismatch")
    return entry.hash


def verify_store(path: str | os.PathLike) -> tuple[bool, str]:
    """Verify the whole chain offline; never raises."""
    file_path = Path(path)
    if not file_path.exists():
        return True, "empty store"
    try:
        lines = file_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return False, f"unreadable store: {exc}"
    prev = GENESIS
    seen: set[str] = set()
    forgotten: set[str] = set()
    count = 0
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as exc:
            return False, f"line {number}: not JSON ({exc})"
        try:
            entry = _entry(raw, number)
            prev = _check_record(entry, raw, prev, number)
        except MemoryIntegrityError as exc:
            return False, str(exc)
        if entry.kind == "note":
            if entry.note_id in seen:
                return False, f"line {number}: duplicate note id {entry.note_id}"
            seen.add(entry.note_id)
        elif entry.kind == "update":
            if entry.note_id not in seen or entry.note_id in forgotten:
                return False, f"line {number}: update for unknown note {entry.note_id}"
        elif entry.kind == "tombstone":
            if entry.note_id not in seen or entry.note_id in forgotten:
                return False, f"line {number}: tombstone for unknown note {entry.note_id}"
            forgotten.add(entry.note_id)
        count += 1
    return True, f"chain ok ({count} records)"


class PersistentMemory:
    """File-backed user memory with hash-chained records and tombstones."""

    def __init__(self, path: str | os.PathLike,
                 clock: Callable[[], float] = time.time,
                 max_notes: int = 500) -> None:
        self.path = Path(path)
        self._clock = clock
        self.max_notes = int(max_notes)
        self._entries: list[MemoryEntry] = []
        self._notes: dict[str, Note] = {}
        self._tombstones: dict[str, MemoryEntry] = {}
        self._next_id = 1
        self._disk_size = 0
        self._load()

    # -- loading ------------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise MemoryIntegrityError(f"unreadable store: {exc}") from exc
        prev = GENESIS
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except ValueError as exc:
                raise MemoryIntegrityError(f"line {number}: not JSON ({exc})") from exc
            entry = _entry(raw, number)
            prev = _check_record(entry, raw, prev, number)
            self._entries.append(entry)
        self._rebuild()

    def _rebuild(self) -> None:
        self._notes.clear()
        self._tombstones.clear()
        for entry in self._entries:
            if entry.kind == "note":
                self._notes[entry.note_id] = Note(
                    id=entry.note_id, text=entry.text, tags=entry.tags,
                    task_id="user", created_at=entry.at)
                match = _ID.fullmatch(entry.note_id)
                if match:
                    self._next_id = max(self._next_id, int(match.group(1)) + 1)
            elif entry.kind == "update":
                current = self._notes.get(entry.note_id)
                if current is not None:
                    self._notes[entry.note_id] = Note(
                        id=current.id, text=entry.text, tags=entry.tags,
                        task_id=current.task_id, created_at=current.created_at)
            elif entry.kind == "tombstone":
                self._notes.pop(entry.note_id, None)
                self._tombstones[entry.note_id] = entry

    # -- writing ------------------------------------------------------------
    def _append(self, kind: str, note_id: str, text: str,
                tags: tuple[str, ...] = (), reason: str = "") -> MemoryEntry:
        at = float(self._clock())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock(self.path):
            if self.path.exists() and self.path.stat().st_size != self._disk_size:
                self._entries.clear()
                self._next_id = 1
                self._load()
            prev = self._entries[-1].hash if self._entries else GENESIS
            record = {"v": STORE_VERSION, "kind": kind, "note_id": note_id,
                      "text": text if kind != "tombstone" else "",
                      "tags": list(tags), "at": at, "reason": reason,
                      "text_sha256": _digest(text), "prev": prev}
            record["hash"] = record_hash(record)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._disk_size = self.path.stat().st_size
        entry = _entry(record, len(self._entries) + 1)
        self._entries.append(entry)
        return entry

    def _clean_text(self, text: object) -> str:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("empty text")
        if contains_sensitive(cleaned):
            raise ValueError("sensitive text")
        return cleaned[:MAX_TEXT]

    def remember(self, text: str, tags: tuple[str, ...] = (),
                 note_id: str | None = None) -> Note:
        """Store a note durably; sensitive or empty text is refused."""
        cleaned = self._clean_text(text)
        clean_tags = _clean_tags(tags)
        if note_id is None:
            note_id = f"n{self._next_id:04d}"
            while note_id in self._notes or note_id in self._tombstones:
                self._next_id += 1
                note_id = f"n{self._next_id:04d}"
            self._next_id += 1
        else:
            if not isinstance(note_id, str) or not note_id.strip():
                raise ValueError("note_id must be a non-empty string")
            note_id = note_id.strip()
            if note_id in self._notes or note_id in self._tombstones:
                raise MemoryStoreError(f"note id {note_id} already exists")
        entry = self._append("note", note_id, cleaned, clean_tags)
        note = Note(id=note_id, text=cleaned, tags=clean_tags, task_id="user",
                    created_at=entry.at)
        self._notes[note_id] = note
        if self.max_notes > 0:
            self.prune(self.max_notes)
        return note

    def update(self, note_id: str, text: str | None = None,
               tags: tuple[str, ...] | None = None) -> Note:
        """Supersede a live note's text and/or tags with a new chained record."""
        current = self._notes.get(note_id)
        if current is None:
            raise MemoryStoreError(f"unknown note {note_id}")
        new_text = current.text if text is None else self._clean_text(text)
        new_tags = current.tags if tags is None else _clean_tags(tags)
        entry = self._append("update", note_id, new_text, new_tags)
        note = Note(id=note_id, text=new_text, tags=new_tags, task_id="user",
                    created_at=current.created_at)
        self._notes[note_id] = note
        return note

    def forget(self, note_id: str, reason: str = "user_request") -> dict:
        """Tombstone a note: its text leaves the active set, the record stays."""
        current = self._notes.get(note_id)
        if current is None:
            raise MemoryStoreError(f"unknown or already forgotten note {note_id}")
        entry = self._append("tombstone", note_id, current.text,
                             reason=str(reason or "user_request"))
        self._notes.pop(note_id, None)
        self._tombstones[note_id] = entry
        return {"note_id": note_id, "reason": entry.reason, "at": entry.at,
                "text_sha256": entry.text_sha256}

    def prune(self, max_notes: int) -> int:
        """Tombstone the oldest live notes beyond ``max_notes``; return the count."""
        if max_notes < 0:
            raise ValueError("max_notes must be non-negative")
        excess = len(self._notes) - max_notes
        if excess <= 0:
            return 0
        oldest = sorted(self._notes.values(), key=lambda n: (n.created_at, n.id))[:excess]
        for note in oldest:
            self.forget(note.id, reason="capacity")
        return excess

    # -- reading ------------------------------------------------------------
    def notes(self, *, tag: str | None = None, limit: int | None = 50) -> list[Note]:
        """Live notes newest first, optionally filtered by tag."""
        selected = [note for note in self._notes.values()
                    if tag is None or tag in note.tags]
        selected.sort(key=lambda n: (n.created_at, n.id), reverse=True)
        return selected if limit is None else selected[:limit]

    def get(self, note_id: str) -> Note | None:
        """A live note by id, or ``None`` when unknown or forgotten."""
        return self._notes.get(note_id)

    def recall(self, query: str | None = None, *, tag: str | None = None,
               limit: int = 10) -> list[Note]:
        """Keyword recall over live notes (newest first without a query)."""
        if limit <= 0:
            return []
        candidates = self.notes(tag=tag, limit=None)
        if not query or not query.strip():
            return candidates[:limit]
        terms = set(_tokens(query))
        if not terms:
            return []
        scored: list[tuple[float, Note]] = []
        for note in candidates:
            words = _tokens(note.text)
            if not words:
                continue
            score = sum(words.count(term) / (1 + len(words)) for term in terms)
            if score > 0:
                scored.append((score, note))
        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        return [note for _, note in scored[:limit]]

    def tombstones(self) -> list[dict]:
        """Forgotten notes: id, reason, time and text digest (never the text)."""
        return [{"note_id": entry.note_id, "reason": entry.reason,
                 "at": entry.at, "text_sha256": entry.text_sha256}
                for entry in self._tombstones.values()]

    def verify(self) -> tuple[bool, str]:
        """Re-verify the on-disk chain and the in-memory view."""
        ok, message = verify_store(self.path)
        if not ok:
            return False, message
        for note in self._notes.values():
            if note.id in self._tombstones:
                return False, f"note {note.id} is both live and tombstoned"
        return True, message

    def summary(self) -> dict:
        return {"live": len(self._notes), "tombstones": len(self._tombstones),
                "records": len(self._entries), "path": str(self.path)}
