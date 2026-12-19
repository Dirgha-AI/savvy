"""Pure stdlib helpers for converting grounder SFT rows to the eval prompt.

Phase 0 SFT rows ask ``<image>Click on the {instruction}. Answer with the click
point.`` and answer ``cx,cy``.  The ScreenSpot eval prompt instead asks for a
JSON object (see ``modal/screenspot_eval.py``).  :func:`to_matched_row` rewrites
one prepared row into that exact eval prompt so a fine-tune sees the same
instruction format it will be scored on.

Everything here is pure and stdlib-only (no ``modal`` and no ``PIL`` import), so
it is unit-testable on a plain host and the same code runs inside Modal.
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

# Must stay byte-identical to the eval prompt in modal/screenspot_eval.py.
EVAL_USER_TEMPLATE = (
    "<image>Click on the {instruction}. Reply with ONLY a JSON object "
    '{{"x": <0-1>, "y": <0-1>}} giving the click point in normalized '
    "coordinates."
)
MATCHED_MARKER = "Reply with ONLY a JSON object"

LEGACY_IMAGE_PREFIX = "<image>"
LEGACY_INSTRUCTION_PREFIX = "Click on the "
LEGACY_USER_SUFFIX = " Answer with the click point."

# "+0.123", "1", ".5" - plain decimal numbers only (no exponent / nan / inf).
_LEGACY_POINT_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*$"
)


def format_eval_user(instruction: str) -> str:
    """The exact eval user content (including the ``<image>`` token)."""
    return EVAL_USER_TEMPLATE.format(instruction=instruction)


def extract_instruction(content: str) -> str | None:
    """Recover the original instruction from a legacy prepared user prompt.

    The prepare writer built ``<image>Click on the {instruction}. Answer with
    the click point.``.  Strip exactly one leading ``<image>Click on the ``,
    the trailing `` Answer with the click point.`` and the single ``.`` the
    writer appended, so instructions that already end in a period round-trip
    unchanged.  Returns None if the content is not in that legacy shape.
    """
    if not isinstance(content, str):
        return None
    if not content.startswith(LEGACY_IMAGE_PREFIX):
        return None
    if not content.endswith(LEGACY_USER_SUFFIX):
        return None
    body = content[len(LEGACY_IMAGE_PREFIX):-len(LEGACY_USER_SUFFIX)]
    if not body.startswith(LEGACY_INSTRUCTION_PREFIX):
        return None
    if not body.endswith("."):
        return None
    instruction = body[len(LEGACY_INSTRUCTION_PREFIX):-1]
    if not instruction or not instruction.strip():
        return None
    return instruction


def parse_legacy_point(content: str) -> tuple[float, float] | None:
    """Parse ``"0.123,0.456"`` into (x, y), validating the 0-1 range."""
    if not isinstance(content, str):
        return None
    match = _LEGACY_POINT_RE.match(content)
    if match is None:
        return None
    try:
        x, y = float(match.group(1)), float(match.group(2))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        return None
    return (0.0 if x == 0 else x), (0.0 if y == 0 else y)


def format_matched_point(x: float, y: float) -> str:
    """Exact JSON answer string with 3 decimals, e.g. ``{"x": 0.123, "y": 0.456}``."""
    return f'{{"x": {x:.3f}, "y": {y:.3f}}}'


def to_matched_row(row: dict) -> dict | None:
    """Convert one prepared ms-swift SFT row to the prompt-matched eval format.

    Legacy row user ``<image>Click on the {instruction}. Answer with the click
    point.`` -> eval prompt; assistant ``cx,cy`` -> ``{"x": cx, "y": cy}`` with
    3 decimals; every other key (notably ``images``) is copied unchanged.

    Already-matched rows (user content contains ``Reply with ONLY a JSON
    object``) are returned unchanged, so applying this twice is idempotent.
    Malformed, out-of-range or duplicate-message rows return None.  The input
    row is never mutated.
    """
    if not isinstance(row, dict):
        return None
    messages = row.get("messages")
    if not isinstance(messages, list) or len(messages) != 2:
        return None
    user_msg, assistant_msg = messages
    if not isinstance(user_msg, dict) or not isinstance(assistant_msg, dict):
        return None
    if user_msg.get("role") != "user" or assistant_msg.get("role") != "assistant":
        return None
    user_content = user_msg.get("content")
    assistant_content = assistant_msg.get("content")
    if not isinstance(user_content, str) or not isinstance(assistant_content, str):
        return None
    images = row.get("images")
    if not isinstance(images, list) or not images:
        return None

    # Idempotent: already matched rows pass through unchanged.
    if MATCHED_MARKER in user_content:
        return row

    instruction = extract_instruction(user_content)
    if instruction is None:
        return None
    point = parse_legacy_point(assistant_content)
    if point is None:
        return None
    x, y = point

    new_user = {**user_msg, "content": format_eval_user(instruction)}
    new_assistant = {**assistant_msg, "content": format_matched_point(x, y)}
    new_row = dict(row)
    new_row["messages"] = [new_user, new_assistant]
    return new_row


def write_matched_jsonl(src: str | Path, dst: str | Path) -> dict:
    """Rewrite ``src`` JSONL into the matched-prompt JSONL at ``dst``.

    Reads ``src`` line by line, drops malformed/out-of-range rows and exact
    duplicate converted rows (same canonical JSON), writes to a sibling temp
    file then atomically replaces ``dst``.  Returns counts:
    ``rows`` (non-empty input lines), ``converted`` (legacy rows written),
    ``already_matched`` (matched rows passed through), ``skipped`` (dropped),
    with ``rows == converted + already_matched + skipped``.
    """
    src = Path(src)
    dst = Path(dst)
    if not src.is_file():
        raise FileNotFoundError(f"{src} is missing - run --prepare-only first")
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    rows = converted = already_matched = skipped = 0
    seen: set[str] = set()
    try:
        with src.open("r", encoding="utf-8") as handle, tmp.open("w", encoding="utf-8") as out:
            for line in handle:
                if not line.strip():
                    continue
                rows += 1
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    skipped += 1
                    continue
                already = (
                    isinstance(row, dict)
                    and isinstance(row.get("messages"), list)
                    and len(row["messages"]) == 2
                    and isinstance(row["messages"][0], dict)
                    and isinstance(row["messages"][0].get("content"), str)
                    and MATCHED_MARKER in row["messages"][0]["content"]
                )
                matched = to_matched_row(row)
                if matched is None:
                    skipped += 1
                    continue
                key = json.dumps(matched, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if key in seen:  # exact duplicate row: keep the first only
                    skipped += 1
                    continue
                seen.add(key)
                out.write(json.dumps(matched, ensure_ascii=False) + "\n")
                if already:
                    already_matched += 1
                else:
                    converted += 1
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return {
        "rows": rows,
        "converted": converted,
        "skipped": skipped,
        "already_matched": already_matched,
    }
