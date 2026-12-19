"""Session memory: tenant-scoped notes that outlive the phone and compaction.

PhoneGo carries a workspace of notes across tasks; Hermes keeps curated
memory with FTS5 search.  Savvy's version is deliberately smaller and
stdlib-only: a plain list of notes, scoped by task id so one tenant's notes
never leak into another's, and receipt-safe -- text that
:func:`savvy.privacy.contains_sensitive` would redact is refused outright
rather than stored in redacted form, and exports carry notes only, never
media.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .privacy import contains_sensitive

MEMORY_VERSION = "savvy-memory-v1"
MAX_TEXT = 2000
SUMMARY_NOTES = 10

_WORD = re.compile(r"[a-z0-9]+")
_ID = re.compile(r"n(\d+)")


@dataclass
class Note:
    """One stored note: text plus its tenant, tags and creation time."""

    id: str
    text: str
    tags: tuple[str, ...]
    task_id: str
    created_at: float


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _id_key(note_id: str) -> tuple[int, str]:
    """Numeric-aware id key so ``n10`` sorts after ``n9``, not before."""
    match = _ID.fullmatch(note_id)
    return (int(match.group(1)) if match else -1, note_id)


def _order(note: Note) -> tuple[float, tuple[int, str]]:
    """Chronological order; ids break ties when timestamps collide."""
    return (note.created_at, _id_key(note.id))


def _clean_tags(tags: object) -> tuple[str, ...]:
    if isinstance(tags, str):
        raise ValueError("tags must be a sequence of strings, not a string")
    if not isinstance(tags, (list, tuple)):
        raise ValueError("tags must be a list or tuple of strings")
    cleaned: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            raise ValueError("tags must be strings")
        tag = tag.strip()
        if tag and tag not in cleaned:
            cleaned.append(tag)
    return tuple(cleaned)


def _note_to_dict(note: Note) -> dict:
    """Notes only: the five fields, never media or raw payloads."""
    return {
        "id": note.id,
        "text": note.text,
        "tags": list(note.tags),
        "task_id": note.task_id,
        "created_at": note.created_at,
    }


_NOTE_FIELDS = ("id", "text", "tags", "task_id", "created_at")


def _note_from_dict(entry: object) -> Note:
    if not isinstance(entry, dict):
        raise ValueError("each note must be an object")
    for field in _NOTE_FIELDS:
        if field not in entry:
            raise ValueError(f"note missing field {field!r}")
    note_id = entry["id"]
    text = entry["text"]
    tags = entry["tags"]
    task_id = entry["task_id"]
    created_at = entry["created_at"]
    if not isinstance(note_id, str) or not note_id:
        raise ValueError("note id must be a non-empty string")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("note text must be a non-empty string")
    if not isinstance(tags, (list, tuple)) or not all(
        isinstance(tag, str) for tag in tags
    ):
        raise ValueError("note tags must be a list of strings")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("note task_id must be a non-empty string")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
        raise ValueError("note created_at must be a number")
    if contains_sensitive(text):
        raise ValueError("sensitive text")
    return Note(
        id=note_id,
        text=text.strip()[:MAX_TEXT],
        tags=tuple(tags),
        task_id=task_id,
        created_at=float(created_at),
    )


class SessionMemory:
    """A list of :class:`Note` with tenant scoping, search and JSON persistence."""

    def __init__(self) -> None:
        self._notes: list[Note] = []
        self._next_id = 1

    # -- ids --------------------------------------------------------------
    def _new_id(self) -> str:
        note_id = f"n{self._next_id:04d}"
        self._next_id += 1
        return note_id

    def _bump_next_id(self, note_id: str) -> None:
        match = _ID.fullmatch(note_id)
        if match:
            self._next_id = max(self._next_id, int(match.group(1)) + 1)

    # -- writing ----------------------------------------------------------
    def add(
        self, text: str, tags: tuple[str, ...] = (), task_id: str = "default"
    ) -> Note:
        """Store one note and return it.

        Empty text raises ``ValueError``; text that would be redacted raises
        ``ValueError("sensitive text")``; text is stripped and capped at
        :data:`MAX_TEXT` characters.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("empty text")
        if contains_sensitive(cleaned):
            raise ValueError("sensitive text")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must not be empty")
        note = Note(
            id=self._new_id(),
            text=cleaned[:MAX_TEXT],
            tags=_clean_tags(tags),
            task_id=task_id.strip(),
            created_at=time.time(),
        )
        self._notes.append(note)
        return note

    def compact(self, max_notes: int = 200) -> int:
        """Drop the oldest notes beyond ``max_notes``; return how many went."""
        if max_notes < 0:
            raise ValueError("max_notes must be non-negative")
        excess = len(self._notes) - max_notes
        if excess <= 0:
            return 0
        self._notes = sorted(self._notes, key=_order)[excess:]
        return excess

    # -- reading ----------------------------------------------------------
    def notes(
        self,
        task_id: str | None = None,
        tag: str | None = None,
        limit: int | None = 50,
    ) -> list[Note]:
        """Notes newest first, optionally filtered by tenant and tag."""
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        selected = [
            note
            for note in self._notes
            if (task_id is None or note.task_id == task_id)
            and (tag is None or tag in note.tags)
        ]
        selected.sort(key=_order, reverse=True)
        return selected if limit is None else selected[:limit]

    def search(self, query: str, limit: int = 10) -> list[Note]:
        """BM25-ish keyword search: ``sum(tf / (1 + doc length))``.

        Ties are broken by id so results are deterministic.
        """
        if limit <= 0:
            return []
        terms = set(_tokens(query))
        if not terms:
            return []
        scored: list[tuple[float, Note]] = []
        for note in self._notes:
            words = _tokens(note.text)
            if not words:
                continue
            length = len(words)
            score = sum(words.count(term) / (1 + length) for term in terms)
            if score > 0:
                scored.append((score, note))
        scored.sort(key=lambda pair: (-pair[0], _id_key(pair[1].id)))
        return [note for _, note in scored[:limit]]

    def summarize(self, task_id: str | None = None, max_chars: int = 500) -> str:
        """Bullet list of the most recent notes, truncated to ``max_chars``."""
        if max_chars < 0:
            raise ValueError("max_chars must be non-negative")
        lines = []
        for note in self.notes(task_id=task_id, limit=SUMMARY_NOTES):
            line = f"- {note.text}"
            if note.tags:
                line += f" [{', '.join(note.tags)}]"
            lines.append(line)
        return "\n".join(lines)[:max_chars]

    # -- transfer ---------------------------------------------------------
    def export_task(self, task_id: str) -> dict:
        """Versioned, notes-only export of one tenant's memory."""
        selected = self.notes(task_id=task_id, limit=None)
        return {
            "version": MEMORY_VERSION,
            "task_id": task_id,
            "notes": [_note_to_dict(note) for note in sorted(selected, key=_order)],
        }

    def import_task(self, data: dict) -> int:
        """Load an :meth:`export_task` payload; return the number of notes added."""
        if not isinstance(data, dict):
            raise ValueError("memory export must be an object")
        if data.get("version") != MEMORY_VERSION:
            raise ValueError(f"unsupported memory version {data.get('version')!r}")
        entries = data.get("notes")
        if not isinstance(entries, list):
            raise ValueError("memory export 'notes' must be a list")
        used = {note.id for note in self._notes}
        imported = 0
        for entry in entries:
            note = _note_from_dict(entry)
            if note.id in used:
                note.id = self._new_id()
            else:
                self._bump_next_id(note.id)
            used.add(note.id)
            self._notes.append(note)
            imported += 1
        return imported

    # -- persistence ------------------------------------------------------
    def save(self, path: str | os.PathLike[str]) -> None:
        """Atomically write the memory as JSON (tmp file + rename)."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": MEMORY_VERSION,
            "next_id": self._next_id,
            "notes": [_note_to_dict(note) for note in self._notes],
        }
        data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "SessionMemory":
        """Read a memory written by :meth:`save`."""
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid memory JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("memory file must be a JSON object")
        if payload.get("version") != MEMORY_VERSION:
            raise ValueError(f"unsupported memory version {payload.get('version')!r}")
        entries = payload.get("notes")
        if not isinstance(entries, list):
            raise ValueError("memory file 'notes' must be a list")
        memory = cls()
        for entry in entries:
            note = _note_from_dict(entry)
            memory._notes.append(note)
            memory._bump_next_id(note.id)
        stored_next = payload.get("next_id")
        if (
            isinstance(stored_next, int)
            and not isinstance(stored_next, bool)
            and stored_next > memory._next_id
        ):
            memory._next_id = stored_next
        return memory

    # -- conveniences -----------------------------------------------------
    def __len__(self) -> int:
        return len(self._notes)
