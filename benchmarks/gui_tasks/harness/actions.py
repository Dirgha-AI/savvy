"""Lenient action parser shared by every model in the GUI task benchmark.

The prompt asks for one JSON object per turn:

    {"action": "click", "x": 0.42, "y": 0.35}   normalized 0-1 coordinates
    {"action": "type", "text": "..."}
    {"action": "key", "key": "enter"}
    {"action": "done"}

The parser is identical for both models and accepts the common variants a
Qwen3-VL family model emits: a bare ``{"x": .., "y": ..}`` point (the Savvy
grounding prompt format), ``{"point_2d": [x, y]}`` on the 0-1000 scale, and
``click(x, y)`` / ``type "..."`` / ``key enter`` / ``done`` text forms.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

VIEWPORT = (1280, 800)
MAX_TEXT = 200
ALLOWED_KEYS = ("enter", "tab", "escape", "backspace", "ctrl+a")

_KEY_ALIASES = {
    "enter": "enter", "return": "enter", "ret": "enter",
    "tab": "tab",
    "esc": "escape", "escape": "escape",
    "backspace": "backspace", "back_space": "backspace", "back": "backspace",
    "ctrl+a": "ctrl+a", "ctrl-a": "ctrl+a", "ctrl_a": "ctrl+a", "selectall": "ctrl+a", "select_all": "ctrl+a",
}


@dataclass
class ParsedAction:
    action: str = "invalid"          # click | type | key | done | invalid
    x: float | None = None           # pixel coordinates (viewport frame)
    y: float | None = None
    text: str | None = None
    key: str | None = None
    in_bounds: bool = True
    scale: str = ""                  # normalized | 0-1000 | pixels | ""
    raw: str = ""
    error: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "action": self.action, "x": self.x, "y": self.y, "text": self.text,
            "key": self.key, "in_bounds": self.in_bounds, "scale": self.scale,
            "error": self.error,
        }


def _json_objects(raw: str) -> list[dict]:
    """Extract every JSON object embedded in ``raw`` (balanced braces, strings aware)."""
    found: list[dict] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = raw[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            break
        chunk = raw[i:j + 1]
        try:
            obj = json.loads(chunk)
            if isinstance(obj, dict):
                found.append(obj)
        except Exception:  # noqa: BLE001 - try the next object
            pass
        i = j + 1
    return found


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            return float(match.group(0))
    return None


def _pair(obj: dict) -> tuple[float, float] | None:
    for key in ("point_2d", "point", "coordinate", "coordinates", "position", "xy"):
        if key in obj:
            val = obj[key]
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                nums = [_num(v) for v in val[:4]]
                nums = [v for v in nums if v is not None]
                if len(nums) >= 4:
                    return (nums[0] + nums[2]) / 2.0, (nums[1] + nums[3]) / 2.0
                if len(nums) >= 2:
                    return nums[0], nums[1]
    if "x" in obj and "y" in obj:
        x, y = _num(obj.get("x")), _num(obj.get("y"))
        if x is not None and y is not None:
            return x, y
    return None


def _to_pixels(x: float, y: float, viewport: tuple[int, int],
               prefer_pixels: bool = False) -> tuple[float, float, bool, str]:
    w, h = viewport
    if prefer_pixels and (x > 1.0 or y > 1.0) and 0.0 <= x <= w and 0.0 <= y <= h:
        return x, y, True, "pixels"
    if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
        return x * w, y * h, True, "normalized"
    if 0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0:
        return x / 1000.0 * w, y / 1000.0 * h, True, "0-1000"
    if 0.0 <= x <= w and 0.0 <= y <= h:
        return x, y, True, "pixels"
    return x, y, False, "pixels"


def _clean_text(value) -> str:
    text = str(value)
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    return text


def _normalize_key(value) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().lower().replace(" ", "")
    return _KEY_ALIASES.get(key)


def parse_action(raw: str, viewport: tuple[int, int] = VIEWPORT) -> ParsedAction:
    """Parse one model reply into a single action (never raises)."""
    raw = raw or ""
    text = raw.strip()
    if not text:
        return ParsedAction(raw=raw, error="empty reply")

    for obj in _json_objects(text):
        action = str(obj.get("action") or obj.get("type") or obj.get("name") or "").strip().lower()
        pair = _pair(obj)
        if action in ("click", "left_click", "tap", "point", "move") or (not action and pair is not None):
            if pair is None:
                return ParsedAction(raw=raw, error="click without coordinates")
            px, py, in_bounds, scale = _to_pixels(pair[0], pair[1], viewport)
            return ParsedAction(action="click", x=round(px, 2), y=round(py, 2),
                                in_bounds=in_bounds, scale=scale, raw=raw)
        if action in ("type", "write", "input", "text"):
            value = obj.get("text", obj.get("content", obj.get("value")))
            if value is None:
                return ParsedAction(raw=raw, error="type without text")
            return ParsedAction(action="type", text=_clean_text(value), raw=raw)
        if action in ("key", "press", "hotkey", "keypress"):
            key = _normalize_key(obj.get("key", obj.get("keys", obj.get("text"))))
            if key is None:
                return ParsedAction(raw=raw, error="unknown key")
            return ParsedAction(action="key", key=key, raw=raw)
        if action in ("done", "finish", "finished", "complete", "stop"):
            return ParsedAction(action="done", raw=raw)
        if action:
            return ParsedAction(raw=raw, error=f"unknown action: {action}")
        if "text" in obj:
            return ParsedAction(action="type", text=_clean_text(obj["text"]), raw=raw)
        if "key" in obj:
            key = _normalize_key(obj.get("key"))
            if key is None:
                return ParsedAction(raw=raw, error="unknown key")
            return ParsedAction(action="key", key=key, raw=raw)

    match = re.search(r"click\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)", text, re.IGNORECASE)
    if not match:
        match = re.search(r"click\s+(-?\d+(?:\.\d+)?)[,\s]+(-?\d+(?:\.\d+)?)", text, re.IGNORECASE)
    if match:
        px, py, in_bounds, scale = _to_pixels(float(match.group(1)), float(match.group(2)), viewport,
                                              prefer_pixels=True)
        return ParsedAction(action="click", x=round(px, 2), y=round(py, 2),
                            in_bounds=in_bounds, scale=scale, raw=raw)

    match = re.search(r"type\s*\(?\s*[\"'](.+?)[\"']\s*\)?", text, re.IGNORECASE | re.DOTALL)
    if match:
        return ParsedAction(action="type", text=_clean_text(match.group(1)), raw=raw)

    match = re.search(r"\bkey\s*\(?\s*[\"']?([A-Za-z+_]+)[\"']?\s*\)?", text, re.IGNORECASE)
    if match:
        key = _normalize_key(match.group(1))
        if key:
            return ParsedAction(action="key", key=key, raw=raw)

    if re.search(r"\b(done|finished|complete)\b", text, re.IGNORECASE):
        return ParsedAction(action="done", raw=raw)

    return ParsedAction(raw=raw, error="no parseable action")
