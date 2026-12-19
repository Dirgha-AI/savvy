"""Adapter references for the grounder eval receipt.

A LoRA run leaves a PEFT adapter on the ``savvy-models`` volume
(``/models/grounder-v0``), usually with ``checkpoint-<step>`` directories
beside the final adapter files.  The eval must always say *what* it
evaluated, so an adapter reference is parsed into one ``(base, adapter)``
pair and printed before the run:

- ``base=Qwen/Qwen3-VL-4B-Instruct,adapter=/models/grounder-v0/checkpoint-2000``
- ``/models/grounder-v0`` (bare path: the base defaults to :data:`DEFAULT_BASE`)

Everything here is pure and stdlib-only (no ``modal`` or ``peft`` import) so
it is testable on a plain host.
"""
from __future__ import annotations

import re

DEFAULT_BASE = "Qwen/Qwen3-VL-4B-Instruct"

# Non-checkpoint directory entries sort after every checkpoint.
_NOT_A_CHECKPOINT = 1 << 62

_CHECKPOINT_RE = re.compile(r"^checkpoint-(\d+)$")


def _looks_absolute(path: str) -> bool:
    """Volume paths are POSIX; a drive-letter path is also absolute on Windows."""
    return path.startswith("/") or (
        len(path) >= 3 and path[1] == ":" and path[2] in "/\\"
    )


def parse_adapter_ref(text: str) -> tuple[str, str]:
    """Parse ``base=<id>,adapter=<path>`` or a bare adapter path.

    Returns ``(base, adapter)``.  A bare path takes :data:`DEFAULT_BASE`.
    Raises ValueError for an empty reference, a missing/empty adapter, an
    empty base, an unknown or duplicate key, or a path that is not absolute.
    """
    if not isinstance(text, str):
        raise ValueError(f"adapter reference must be a string, got {type(text).__name__}")
    text = text.strip()
    if not text:
        raise ValueError("adapter reference is empty")
    if "=" not in text:
        if not _looks_absolute(text):
            raise ValueError(
                f"adapter path {text!r} is not absolute (expected '/models/...')"
            )
        return DEFAULT_BASE, text

    fields: dict[str, str] = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        if not sep:
            raise ValueError(
                f"malformed adapter reference field {part.strip()!r} (expected key=value)"
            )
        key = key.strip()
        if key not in ("base", "adapter"):
            raise ValueError(
                f"unknown adapter reference key {key!r} (expected 'base' or 'adapter')"
            )
        if key in fields:
            raise ValueError(f"duplicate adapter reference key {key!r}")
        fields[key] = value.strip()

    base = fields.get("base", DEFAULT_BASE)
    if not base:
        raise ValueError("base model is empty (omit 'base=' to use the default)")
    adapter = fields.get("adapter", "")
    if not adapter:
        raise ValueError("adapter path is missing (pass 'adapter=/models/...')")
    if not _looks_absolute(adapter):
        raise ValueError(
            f"adapter path {adapter!r} is not absolute (expected '/models/...')"
        )
    return base, adapter


def checkpoint_sort_key(name: str) -> tuple[int, str]:
    """Sort key ordering ``checkpoint-1000`` before ``checkpoint-2000``.

    Non-checkpoint names get a sentinel step so they sort last, ordered by
    name, which keeps the result deterministic.
    """
    match = _CHECKPOINT_RE.match(name)
    if match:
        return int(match.group(1)), name
    return _NOT_A_CHECKPOINT, name


def pick_latest_checkpoint(names: list[str]) -> str | None:
    """The newest ``checkpoint-<step>`` in ``names``, or None when there is none."""
    checkpoints = [name for name in names if _CHECKPOINT_RE.match(name)]
    if not checkpoints:
        return None
    return max(checkpoints, key=checkpoint_sort_key)


def describe(ref: tuple[str, str]) -> str:
    """One human line naming the base and the adapter, for the eval log/receipt."""
    base, adapter = ref
    return f"adapter eval: base={base} adapter={adapter}"
