"""Resume helpers for the long prepare stream.

The prepare job streams HF sources into one JSONL and can be killed by its
wall-clock timeout at any point, so a rerun must reason about what is already
on disk instead of starting from zero.  Everything here is pure and
stdlib-only (no ``modal`` import) so it is testable on a plain host:

- :func:`count_rows_by_source` - what a (possibly torn) JSONL already holds
- :func:`plan_resume` - how many rows each source still needs under its cap
- :func:`should_stop` - whether a wall-clock budget is (nearly) spent
- :func:`append_mode` - ``"a"`` for a file with rows, ``"w"`` otherwise
- :func:`trim_torn_tail` - drop a half-written last line before appending
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# Seconds kept back from a budget deadline for the final commit and manifest.
GRACE_S = 30.0


def count_rows_by_source(path: str | Path, key: str = "images") -> dict[str, int]:
    """Count JSONL rows per source directory, trusting only complete lines.

    The source is the second-to-last component of ``row[key][0]``
    (``.../images/<source>/<index>.jpg`` -> ``<source>``).  A missing file is
    empty.  Reading stops at the first bad line - normally the last line torn
    by a killed writer - and reports it on stderr: rows after it are never
    trusted.
    """
    counts: dict[str, int] = {}
    path = Path(path)
    if not path.is_file():
        return counts
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = None
            if not isinstance(row, dict):
                print(
                    f"{path}:{number}: bad line, stopping count ({line.strip()[:80]!r})",
                    file=sys.stderr,
                )
                break
            parts: tuple[str, ...] = ()
            value = row.get(key)
            if isinstance(value, list) and value and isinstance(value[0], str):
                parts = Path(value[0]).parts
            if len(parts) >= 2:  # otherwise there is no source directory to count
                counts[parts[-2]] = counts.get(parts[-2], 0) + 1
    return counts


def plan_resume(existing: dict[str, int], sources: list[str], cap: int) -> dict[str, int]:
    """Rows each source still needs: ``min(cap, max(0, cap - existing))``.

    A non-positive cap means nothing more is wanted, so every source plans 0;
    a source already at (or over) its cap plans 0 and never a negative count.
    """
    if cap <= 0:
        return {source: 0 for source in sources}
    return {
        source: min(cap, max(0, cap - int(existing.get(source, 0))))
        for source in sources
    }


def should_stop(started_s: float, now_s: float, budget_s: float) -> bool:
    """True when the wall-clock budget is nearly spent.

    ``budget_s <= 0`` means no budget (the function timeout governs): the
    grace margin is 0 and this never stops.  With a budget, :data:`GRACE_S`
    seconds are kept back so the caller can commit and print before the
    deadline.
    """
    if budget_s <= 0:
        return False
    return (now_s - started_s) >= max(0.0, budget_s - GRACE_S)


def append_mode(path: str | Path) -> str:
    """``"a"`` when the file has rows, ``"w"`` otherwise.

    A partial file - a run killed by its timeout - is appended to, never
    truncated: the rows already on disk stay.  Call :func:`trim_torn_tail`
    first so a torn last line cannot swallow the next appended row.
    """
    path = Path(path)
    if path.is_file():
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    return "a"
    return "w"


def trim_torn_tail(path: str | Path, chunk: int = 1 << 20) -> int:
    """Drop an incomplete final line so the next append starts on a fresh line.

    A killed writer leaves the last line without its newline; appending right
    after it would merge the two into one invalid row.  Only that fragment is
    removed - every complete row stays - so "append, never truncate" still
    holds for rows.  Returns the bytes removed (0 for a missing file or a file
    that already ends cleanly).
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return 0
    with path.open("rb+") as handle:
        handle.seek(0, 2)
        end = handle.tell()
        pos, cut = end, -1
        while pos > 0 and cut < 0:
            step = min(chunk, pos)
            pos -= step
            handle.seek(pos)
            index = handle.read(step).rfind(b"\n")
            if index >= 0:
                cut = pos + index + 1
        if cut == end:  # ends with a newline: nothing torn
            return 0
        handle.truncate(max(cut, 0))
        return end - max(cut, 0)
