"""Versioned, atomic, resumable checkpoints for long-running tasks.

A checkpoint is the smallest state a task needs to survive the device: the
round, the session state, the remaining plan, memory-note ids and the receipt
sequence.  Media and secrets are rejected at the boundary (the same
discipline as :mod:`savvy.receipts`), writes are atomic (tmp + rename), and
old rounds are pruned so a long task cannot grow without bound.

The on-disk contract is one JSON object per round at
``root/<task_id>/<round:06d>.json`` with sorted keys, so equal checkpoints
serialise to identical bytes.  :meth:`CheckpointStore.load` fails closed on a
bad version, a negative receipt sequence or a malformed record;
:meth:`CheckpointStore.latest` skips such files with a stderr warning instead
of crashing.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .privacy import contains_sensitive
from .receipts import _contains_forbidden

VERSION = "savvy-checkpoint-v1"

_FIELDS = (
    "version",
    "task_id",
    "round",
    "session_state",
    "plan_remaining",
    "memory_note_ids",
    "receipt_seq",
    "created_at",
    "extra",
)
_BAD_TASK_ID_CHARS = '<>:"/\\|?*'


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _iter_strings(node: object):
    """Yield every string value inside ``node`` (dict values, list items)."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_strings(item)


def _check_extra_keys(node: object, path: str = "") -> None:
    """JSON stability: every dict key must already be a string."""
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                raise ValueError(f"checkpoint extra key {key!r} must be a string")
            _check_extra_keys(value, f"{path}.{key}" if path else key)
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            _check_extra_keys(item, f"{path}[{index}]")


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


@dataclass
class Checkpoint:
    """One resumable round.  Never holds media or secrets, only references."""

    version: str = VERSION
    task_id: str = ""
    round: int = 0
    session_state: str = ""
    plan_remaining: list[str] = field(default_factory=list)
    memory_note_ids: list[str] = field(default_factory=list)
    receipt_seq: int = 0
    created_at: float = 0.0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {name: getattr(self, name) for name in _FIELDS}

    @classmethod
    def from_dict(cls, data: object) -> "Checkpoint":
        """Parse and validate a stored record (fail closed: ValueError)."""
        if not isinstance(data, dict):
            raise ValueError("checkpoint must be a JSON object")
        version = data.get("version")
        if version != VERSION:
            raise ValueError(f"unsupported checkpoint version {version!r} (expected {VERSION!r})")
        unknown = sorted(set(data) - set(_FIELDS))
        if unknown:
            raise ValueError(f"unexpected checkpoint fields: {unknown}")
        missing = [name for name in _FIELDS if name != "extra" and name not in data]
        if missing:
            raise ValueError(f"missing checkpoint fields: {missing}")
        if not _is_int(data["round"]) or data["round"] < 0:
            raise ValueError(f"round must be an integer >= 0, got {data['round']!r}")
        receipt_seq = data["receipt_seq"]
        if not _is_int(receipt_seq) or receipt_seq < 0:
            raise ValueError(f"receipt_seq must be an integer >= 0, got {receipt_seq!r}")
        if not isinstance(data["task_id"], str):
            raise ValueError("task_id must be a string")
        if not isinstance(data["session_state"], str) or not data["session_state"]:
            raise ValueError("session_state must be a non-empty string")
        if not _is_number(data["created_at"]):
            raise ValueError(f"created_at must be a number, got {data['created_at']!r}")
        for name in ("plan_remaining", "memory_note_ids"):
            value = data[name]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a list of strings")
        extra = data.get("extra", {})
        if not isinstance(extra, dict):
            raise ValueError("extra must be an object")
        return cls(
            version=version,
            task_id=data["task_id"],
            round=data["round"],
            session_state=data["session_state"],
            plan_remaining=list(data["plan_remaining"]),
            memory_note_ids=list(data["memory_note_ids"]),
            receipt_seq=receipt_seq,
            created_at=float(data["created_at"]),
            extra=extra,
        )


class CheckpointStore:
    """Round-per-file checkpoint store with atomic writes and pruning."""

    def __init__(self, root: Path, keep: int = 20) -> None:
        if not _is_int(keep) or keep < 1:
            raise ValueError("keep must be an integer >= 1 (the newest is never pruned)")
        self.root = Path(root)
        self.keep = keep

    # --- paths -------------------------------------------------------
    def _check_task_id(self, task_id: object) -> str:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if task_id in (".", "..") or any(ch in task_id for ch in _BAD_TASK_ID_CHARS):
            raise ValueError(f"task_id {task_id!r} is not a safe path segment")
        if any(ord(ch) < 32 for ch in task_id):
            raise ValueError(f"task_id {task_id!r} contains control characters")
        return task_id

    def _path(self, task_id: str, round: int) -> Path:
        return self.root / task_id / f"{round:06d}.json"

    # --- read --------------------------------------------------------
    def list_rounds(self, task_id: str) -> list[int]:
        """Rounds present on disk, ascending; ignores non-checkpoint files."""
        self._check_task_id(task_id)
        directory = self.root / task_id
        if not directory.is_dir():
            return []
        rounds = {
            int(entry.stem)
            for entry in directory.iterdir()
            if entry.is_file() and entry.suffix == ".json" and entry.stem.isdigit()
        }
        return sorted(rounds)

    def load(self, task_id: str, round: int) -> Checkpoint:
        """Load one round; raises ValueError on a bad record (fail closed)."""
        self._check_task_id(task_id)
        if not _is_int(round) or round < 0:
            raise ValueError(f"round must be an integer >= 0, got {round!r}")
        path = self._path(task_id, round)
        if not path.is_file():
            raise FileNotFoundError(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"corrupt checkpoint {path}: {exc}") from exc
        checkpoint = Checkpoint.from_dict(data)
        if checkpoint.task_id != task_id:
            raise ValueError(
                f"checkpoint {path} belongs to {checkpoint.task_id!r}, not {task_id!r}"
            )
        return checkpoint

    def latest(self, task_id: str) -> Checkpoint | None:
        """Newest loadable round, skipping corrupt files with a warning."""
        for round in reversed(self.list_rounds(task_id)):
            try:
                return self.load(task_id, round)
            except (OSError, ValueError) as exc:
                _warn(f"skipping corrupt checkpoint {self._path(task_id, round)}: {exc}")
        return None

    def resume(self, task_id: str) -> dict | None:
        """``{"checkpoint": cp, "next_round": cp.round + 1}`` for the newest."""
        checkpoint = self.latest(task_id)
        if checkpoint is None:
            return None
        return {"checkpoint": checkpoint, "next_round": checkpoint.round + 1}

    # --- write -------------------------------------------------------
    def save(self, checkpoint: Checkpoint) -> Path:
        """Validate, write atomically, then prune.  Returns the round path."""
        if not isinstance(checkpoint, Checkpoint):
            raise TypeError("checkpoint must be a Checkpoint")
        if checkpoint.version != VERSION:
            raise ValueError(
                f"unsupported checkpoint version {checkpoint.version!r} (expected {VERSION!r})"
            )
        task_id = self._check_task_id(checkpoint.task_id)
        if not _is_int(checkpoint.round) or checkpoint.round < 0:
            raise ValueError(f"round must be an integer >= 0, got {checkpoint.round!r}")
        if not _is_int(checkpoint.receipt_seq) or checkpoint.receipt_seq < 0:
            raise ValueError(
                f"receipt_seq must be an integer >= 0, got {checkpoint.receipt_seq!r}"
            )
        if not isinstance(checkpoint.session_state, str) or not checkpoint.session_state:
            raise ValueError("session_state must be a non-empty string")
        if not _is_number(checkpoint.created_at):
            raise ValueError(f"created_at must be a number, got {checkpoint.created_at!r}")
        for name in ("plan_remaining", "memory_note_ids"):
            value = getattr(checkpoint, name)
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a list of strings")
        if not isinstance(checkpoint.extra, dict):
            raise ValueError("extra must be an object")

        # No media/secrets: forbidden keys anywhere, sensitive values anywhere.
        _check_extra_keys(checkpoint.extra)
        hit = _contains_forbidden(checkpoint.extra)
        if hit is not None:
            raise ValueError(
                f"checkpoint extra key {hit!r} forbidden (no media/secrets in checkpoints)"
            )
        joined = "\n".join(
            _iter_strings(
                [checkpoint.task_id, checkpoint.plan_remaining,
                 checkpoint.memory_note_ids, checkpoint.extra]
            )
        )
        if contains_sensitive(joined):
            raise ValueError(
                "checkpoint contains sensitive values (identifiers or secrets); "
                "store note ids or redacted text instead"
            )

        try:
            text = json.dumps(
                checkpoint.to_dict(), sort_keys=True, indent=2, allow_nan=False
            ) + "\n"
        except (TypeError, ValueError) as exc:
            raise ValueError(f"checkpoint is not stably JSON-serializable: {exc}") from exc

        path = self._path(task_id, checkpoint.round)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
            )
            tmp = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None and tmp.exists():
                tmp.unlink()
        self._prune(task_id, checkpoint.round)
        return path

    def _prune(self, task_id: str, written: int) -> None:
        rounds = self.list_rounds(task_id)
        excess = len(rounds) - self.keep
        if excess <= 0:
            return
        protected = {written, rounds[-1]}
        for round in rounds:
            if excess <= 0:
                break
            if round in protected:
                continue
            try:
                self._path(task_id, round).unlink()
            except OSError as exc:
                _warn(f"could not prune checkpoint {self._path(task_id, round)}: {exc}")
                continue
            excess -= 1
