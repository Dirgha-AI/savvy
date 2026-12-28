from __future__ import annotations

import json
import math
import re

ANSWER_FORMAT = """Reply with JSON only, no prose and no code fences.
{"answer": <answer>}
For yes/no questions the answer is "yes" or "no".
For counting questions the answer is an integer.
For label questions the answer is the exact text, copied from the screen."""


def build_prompt(task: dict) -> str:
    return (
        f"{task['instruction']}\n\n"
        f"You are looking at a screenshot of a web application "
        f"({task['image_size'][0]}x{task['image_size'][1]}).\n"
        f"Focus on: {task['ask']}\n\n"
        f"{ANSWER_FORMAT}"
    )


_JSON = re.compile(r"\{.*?\}", re.S)


_EXACT_INT = re.compile(r"[+-]?\d+")


def _exact_int(text: str) -> str | None:
    """Exact integer form only: ``7``/``+7``/``007`` and integral floats such as
    ``7.0`` (as produced by ``str(7.0)`` for a JSON number) normalise to ``7``.
    Non-integral floats (``7.9``), words, ``inf``/``nan`` (including overflow such
    as ``1e400``) and underscore digit separators are rejected, never truncated.
    """
    t = str(text).strip()
    if not t or "_" in t:
        return None
    if _EXACT_INT.fullmatch(t):
        try:
            return str(int(t))
        except ValueError:      # absurdly long digit strings hit int()'s limit
            return None
    try:
        value = float(t)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or not value.is_integer():
        return None
    return str(int(value))


def _count_answer(text: str, answer_type: str | None) -> str:
    """Validate a parsed answer for a count question when the type is known."""
    if answer_type != "count":
        return text
    exact = _exact_int(text)
    return exact if exact is not None else "unparseable"


def parse_answer(raw: str, answer_type: str | None = None) -> str:
    """Unparseable output is a first-class failure category, not a wrong answer.

    ``answer_type`` (``binary``/``count``/``label``) makes the prose fallback
    type-aware: short prose is only salvaged as a label answer for label
    questions, and count answers must parse as exact integers. Callers that omit
    it keep the legacy yes/no and exact-integer extraction, but no longer get
    short prose treated as a label (the strict default). Answer-type-aware
    callers should pass the task's type explicitly.
    """
    if not raw or not raw.strip():
        return "unparseable"
    text = raw.strip().strip("`")
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[-1] if "\n" in text else text
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON.search(text)
        if not m:
            return _shallow(text, answer_type)
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return _shallow(text, answer_type)
    if isinstance(obj, dict) and "answer" in obj:
        return _count_answer(str(obj["answer"]).strip(), answer_type)
    if isinstance(obj, dict):
        return "unparseable"
    return _count_answer(str(obj).strip(), answer_type)


_LABEL_OK = set("abcdefghijklmnopqrstuvwxyz0123456789 &.,'-/()$%:+")
_JUNK = set("<>{}=|\\[]`*#~^@")


def _shallow(text: str, answer_type: str | None = None) -> str:
    stripped = text.strip()
    if not stripped:
        return "unparseable"
    t = stripped.splitlines()[0].strip().strip('."').lower()
    if not t:
        return "unparseable"
    last = t.rstrip(".!").split()[-1] if t.split() else ""

    if answer_type == "count":
        # Only an exact integer (whole reply or final token, e.g. "the count
        # is 7") counts. "7.9" must never truncate to 7, and prose such as
        # "seven items" is unparseable rather than a salvaged label.
        return _exact_int(t) or _exact_int(last) or "unparseable"

    if t in {"yes", "no"}:
        return t
    if answer_type != "label" and last in {"yes", "no"}:
        # Prose ending in a bare yes/no ("The answer is yes.") stays a binary
        # extraction for binary/legacy callers; it is not a label salvage.
        return last

    if answer_type == "binary":
        return "unparseable"

    if answer_type == "label":
        if last in {"yes", "no"}:
            return last
        # Labels are exact screen text: keep digit tokens verbatim here.
        if _EXACT_INT.fullmatch(t):
            return t
        if _EXACT_INT.fullmatch(last):
            return last
        # A short reply is only a label if it looks like one. Markup, code and
        # prose fragments must not be scored as correct label answers by
        # accident -- and this salvage is reserved for label questions. For
        # binary/count/unknown types the same short prose is unparseable,
        # not a guessed label.
        if len(t) <= 40 and not (set(t) & _JUNK) and set(t) <= _LABEL_OK:
            return t
        return "unparseable"

    # Unknown/legacy type (answer_type omitted): keep the exact yes/no and
    # exact-integer extractions above/below, but do not treat short prose as
    # a label answer without knowing the question asked for a label. Exact
    # integer parsing only -- floats are never truncated into counts.
    exact = _exact_int(t) or _exact_int(last)
    return exact if exact is not None else "unparseable"
