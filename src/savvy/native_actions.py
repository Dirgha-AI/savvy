"""Native VLM action protocol: parse a thought + action reply into Savvy actions.

A native GUI agent model replies with a thought and one action from a unified
action space. This module parses that reply into a :class:`NativeAction` and
maps it to a Savvy :class:`~savvy.gate.Action`; it never executes anything.

Supported reply shapes (all fail closed to ``None`` when malformed):

* ``Thought: ...`` + ``Action: click(start_box='<|box_start|>(x,y)<|box_end|>')``
  (0-1000 relative coordinates; a 4-number box uses its centre);
* ``Action: click(point='<point>x y</point>')``, ``click(x=.., y=..)`` and
  ``click(x, y)``;
* the desktop/mobile action space: ``left_double``, ``right_single``,
  ``left_single``, ``drag``, ``select``, ``scroll``, ``type``, ``hotkey``,
  ``press``, ``keydown``, ``keyup``, ``release``, ``wait``, ``finished``,
  ``call_user``, ``long_press``, ``open_app``, ``press_home``, ``press_back``,
  ``press_enter``, ``hover``;
* hybrid SDK actions: ``run(command='...')`` / ``shell(...)`` -> ``script``
  and ``tool(name='...', arguments='...')`` -> ``api``;
* JSON action objects (``{"action": "click", "x": .., "y": ..}``,
  ``{"point_2d": [x, y]}``) and ``<tool_call>`` blocks with a 0-1000
  ``coordinate`` pair;
* Qwen2.5-VL absolute-pixel coordinates when ``width``/``height`` are given.

Coordinates are normalized to ``[0, 1]``. A point is converted to pixels only
when the observation size is known (``to_action(width, height)``).
"""
from __future__ import annotations

import ast
import json
import math
import re
from dataclasses import dataclass

from .gate import Action
from .grounding_prompts import model_family

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])-?(?:\d+\.\d+|\d+|\.\d+)")
_ACTION_MARKER_RE = re.compile(r"(?is)\bAction\s*:\s*(.*)$")
_THOUGHT_MARKER_RE = re.compile(r"(?is)\bThought\s*:\s*(.*)$")
_CALL_HEAD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_BARE_NAMES = frozenset({
    "finished", "wait", "call_user", "press_home", "press_back", "press_enter",
})
_BOX_TAGS = ("<|box_start|>", "<|box_end|>", "<point>", "</point>", "<|point_start|>", "<|point_end|>")

# Native action name -> canonical Savvy action kind.
_ACTION_NAMES = {
    "click": "click",
    "left_click": "click",
    "left_single": "click",
    "tap": "click",
    "left_double": "double",
    "double_click": "double",
    "double": "double",
    "right_single": "right_click",
    "right_click": "right_click",
    "drag": "drag",
    "left_click_drag": "drag",
    "select": "drag",
    "scroll": "scroll",
    "hscroll": "scroll",
    "type": "type",
    "hotkey": "press",
    "press": "key",
    "key": "key",
    "keydown": "hold",
    "key_down": "hold",
    "hold": "hold",
    "keyup": "release",
    "key_up": "release",
    "release": "release",
    "wait": "wait",
    "finished": "done",
    "finish": "done",
    "done": "done",
    "terminate": "done",
    "call_user": "call_user",
    "ask_user_question": "call_user",
    "long_press": "long_press",
    "open_app": "launch",
    "launch": "launch",
    "press_home": "home",
    "home": "home",
    "press_back": "back",
    "back": "back",
    "history_back": "back",
    "press_enter": "key",
    "move": "move",
    "hover": "move",
    "mouse_move": "move",
    "visit_url": "navigate",
    "run": "script",
    "shell": "script",
    "exec": "script",
    "terminal": "script",
    "tool": "api",
    "mcp": "api",
}

_POINT_ACTIONS = frozenset({"click", "double", "right_click", "long_press", "move"})
_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})


@dataclass(frozen=True)
class NativeAction:
    """One parsed native action: canonical name, normalized points, text, params."""

    name: str
    thought: str = ""
    point: tuple[float, float] | None = None
    end_point: tuple[float, float] | None = None
    text: str = ""
    params: tuple[tuple[str, str], ...] = ()
    raw: str = ""
    element: str = ""
    element_bounds: tuple[int, int, int, int] | None = None

    def param(self, key: str, default: str = "") -> str:
        for k, v in self.params:
            if k == key:
                return v
        return default

    def to_action(self, width: int | None = None, height: int | None = None) -> Action:
        """Map to a Savvy Action; pixel targets only when the frame size is known."""
        kind = self.name
        if kind in _POINT_ACTIONS:
            return Action(kind=kind, text="", target=_point_target(self.point, width, height))
        if kind == "drag":
            start = _point_target(self.point, width, height)
            end = _point_target(self.end_point, width, height)
            return Action(kind="drag", text="", target=f"{start},{end}" if start and end else "")
        if kind == "scroll":
            return Action(kind="scroll", text=self.text, target=_point_target(self.point, width, height))
        if kind in ("type", "press", "key", "hold", "release", "done", "call_user",
                    "launch", "script", "api"):
            return Action(kind=kind, text=self.text, target="")
        return Action(kind=kind, text=self.text, target="")

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "thought": self.thought,
            "point": list(self.point) if self.point is not None else None,
            "end_point": list(self.end_point) if self.end_point is not None else None,
            "text": self.text,
            "params": dict(self.params),
            **({"element": self.element, "bounds": self.element_bounds}
               if self.element else {}),
        }

    def to_pyautogui(self, width: int | None, height: int | None, *,
                     input_swap: bool = False) -> str:
        """Render this action as pyautogui code (see :func:`to_pyautogui`)."""
        return to_pyautogui(self, width, height, input_swap=input_swap)


def _point_target(point: tuple[float, float] | None,
                  width: int | None, height: int | None) -> str:
    if point is None:
        return ""
    x, y = point
    if width and height:
        return f"{round(x * width)},{round(y * height)}"
    return f"{x:.4f},{y:.4f}"


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        body = s[1:-1]
        out: list[str] = []
        i = 0
        while i < len(body):
            ch = body[i]
            if ch == "\\" and i + 1 < len(body):
                nxt = body[i + 1]
                mapping = {"n": "\n", "t": "\t", "r": "\r", "'": "'", '"': '"', "\\": "\\"}
                if nxt in mapping:
                    out.append(mapping[nxt])
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _split_args(s: str) -> list[str]:
    """Split top-level commas, respecting quotes and bracket nesting."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    while i < len(s):
        ch = s[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(s):
                buf.append(s[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kwargs(parts: list[str]) -> tuple[dict[str, str], list[str]]:
    """Split ``key=value`` parts from positional parts (top-level ``=`` only)."""
    kwargs: dict[str, str] = {}
    positional: list[str] = []
    for part in parts:
        quote: str | None = None
        depth = 0
        eq = -1
        for i, ch in enumerate(part):
            if quote is not None:
                if ch == quote and (i == 0 or part[i - 1] != "\\"):
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "=" and depth == 0:
                eq = i
                break
        if eq > 0 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part[:eq].strip()):
            kwargs[part[:eq].strip().lower()] = part[eq + 1:].strip()
        else:
            positional.append(part)
    return kwargs, positional


def _extract_call(text: str) -> tuple[str | None, str | None]:
    """Return (name, args_text) for the first balanced call, or a bare name."""
    s = _strip_fences(text)
    m = _CALL_HEAD_RE.match(s)
    if not m:
        bare = s.strip().lower()
        if bare in _BARE_NAMES:
            return bare, ""
        return None, None
    name = m.group(1)
    start = m.end() - 1
    depth = 0
    quote: str | None = None
    i = start
    while i < len(s):
        ch = s[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return name, s[start + 1:i]
        i += 1
    return None, None


def _extract_thought(text: str) -> str:
    m = _THOUGHT_MARKER_RE.search(text)
    if not m:
        return ""
    body = m.group(1)
    cut = re.search(r"(?is)\n\s*Action\s*:", body)
    if cut:
        body = body[:cut.start()]
    return body.strip()


# ---------------------------------------------------------------------------
# Coordinate parsing
# ---------------------------------------------------------------------------

def _numbers(value: str) -> list[float]:
    return [float(n) for n in _NUM_RE.findall(value)]


def _norm_pair(x: float, y: float, *, family: str,
               width: float | None, height: float | None) -> tuple[float, float] | None:
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if x < 0 or y < 0:
        return None
    if family == "qwen2.5-vl":
        if not width or not height:
            return None
        w, h = float(width), float(height)
        if w <= 0 or h <= 0 or x > w or y > h:
            return None
        return (x / w, y / h)
    if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
        return (float(x), float(y))
    if x <= 1000.0 and y <= 1000.0:
        return (x / 1000.0, y / 1000.0)
    return None


def _point_from_numbers(vals: list[float], *, family: str,
                        width: float | None, height: float | None
                        ) -> tuple[float, float] | None:
    if len(vals) == 2:
        return _norm_pair(vals[0], vals[1], family=family, width=width, height=height)
    if len(vals) == 4:
        if family == "qwen2.5-vl":
            if not width or not height:
                return None
            w, h = float(width), float(height)
            if not all(math.isfinite(v) and 0.0 <= v <= max(w, h) for v in vals):
                return None
            cx, cy = (vals[0] + vals[2]) / 2.0, (vals[1] + vals[3]) / 2.0
            return _norm_pair(cx, cy, family=family, width=width, height=height)
        if all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in vals):
            return ((vals[0] + vals[2]) / 2.0, (vals[1] + vals[3]) / 2.0)
        if all(math.isfinite(v) and 0.0 <= v <= 1000.0 for v in vals):
            return (((vals[0] + vals[2]) / 2.0) / 1000.0,
                    ((vals[1] + vals[3]) / 2.0) / 1000.0)
        return None
    return None


def _point_from_value(value: str, *, family: str,
                      width: float | None, height: float | None
                      ) -> tuple[float, float] | None:
    cleaned = _unquote(value)
    for tag in _BOX_TAGS:
        cleaned = cleaned.replace(tag, " ")
    vals = _numbers(cleaned)
    return _point_from_numbers(vals, family=family, width=width, height=height)


def _point_from_kwargs(kwargs: dict[str, str], positional: list[str], *,
                       family: str, width: float | None, height: float | None,
                       keys: tuple[str, ...] = ("start_box", "point", "start_point", "box", "position")
                       ) -> tuple[float, float] | None:
    for key in keys:
        if key in kwargs:
            return _point_from_value(kwargs[key], family=family, width=width, height=height)
    if "x" in kwargs and "y" in kwargs:
        xs, ys = _numbers(kwargs["x"]), _numbers(kwargs["y"])
        if xs and ys:
            return _norm_pair(xs[0], ys[0], family=family, width=width, height=height)
        return None
    if len(positional) == 1:
        return _point_from_value(positional[0], family=family, width=width, height=height)
    if len(positional) >= 2:
        xs, ys = _numbers(positional[0]), _numbers(positional[1])
        if xs and ys:
            return _norm_pair(xs[0], ys[0], family=family, width=width, height=height)
    return None


# ---------------------------------------------------------------------------
# JSON / tool-call replies
# ---------------------------------------------------------------------------

def _json_objects(text: str) -> list[dict]:
    dec = json.JSONDecoder()
    out: list[dict] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "{":
            try:
                obj, end = dec.raw_decode(text, i)
            except ValueError:
                i += 1
                continue
            if isinstance(obj, dict):
                out.append(obj)
            i = end
        else:
            i += 1
    return out


def _json_point(obj: dict, *, family: str, width: float | None, height: float | None
                ) -> tuple[float, float] | None:
    for key in ("point_2d", "coordinate", "point", "position"):
        if key in obj:
            vals = obj[key]
            if isinstance(vals, (list, tuple)):
                nums = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
                return _point_from_numbers(nums, family=family, width=width, height=height)
            if isinstance(vals, str):
                return _point_from_value(vals, family=family, width=width, height=height)
    if "x" in obj and "y" in obj:
        try:
            return _norm_pair(float(obj["x"]), float(obj["y"]),
                              family=family, width=width, height=height)
        except (TypeError, ValueError):
            return None
    return None


def _json_action(obj: dict, *, family: str, width: float | None, height: float | None,
                 thought: str = "") -> NativeAction | None:
    """Map one JSON action object (plain or Fara computer_use arguments)."""
    args = obj
    if isinstance(obj.get("arguments"), dict) and "action" not in obj:
        args = obj["arguments"]
    raw_action = args.get("action") or args.get("name") or obj.get("action")
    if raw_action is None and ("point_2d" in obj or "coordinate" in obj):
        raw_action = "click"
    if not isinstance(raw_action, str):
        return None
    name = raw_action.strip().lower()
    canonical = _ACTION_NAMES.get(name)
    if canonical is None:
        return None
    if canonical in _POINT_ACTIONS:
        pt = _json_point(args, family=family, width=width, height=height)
        if pt is None:
            return None
        return NativeAction(name=canonical, thought=thought, point=pt, raw=json.dumps(obj))
    if canonical == "drag":
        start = _json_point(args, family=family, width=width, height=height)
        if start is None and "start_coordinate" in args:
            val = args["start_coordinate"]
            if isinstance(val, (list, tuple)):
                nums = [float(v) for v in val if isinstance(v, (int, float)) and not isinstance(v, bool)]
                start = _point_from_numbers(nums, family=family, width=width, height=height)
            elif isinstance(val, str):
                start = _point_from_value(val, family=family, width=width, height=height)
        end = None
        for key in ("end", "end_point", "end_box", "to", "end_coordinate"):
            if key in args:
                val = args[key]
                if isinstance(val, (list, tuple)):
                    nums = [float(v) for v in val if isinstance(v, (int, float)) and not isinstance(v, bool)]
                    end = _point_from_numbers(nums, family=family, width=width, height=height)
                elif isinstance(val, str):
                    end = _point_from_value(val, family=family, width=width, height=height)
                break
        if start is None or end is None:
            return None
        return NativeAction(name="drag", thought=thought, point=start, end_point=end,
                            raw=json.dumps(obj))
    if canonical == "scroll":
        direction = str(args.get("direction") or args.get("dir") or "").strip().lower()
        if direction not in _SCROLL_DIRECTIONS:
            return None
        pt = _json_point(args, family=family, width=width, height=height)
        return NativeAction(name="scroll", thought=thought, point=pt, text=direction,
                            raw=json.dumps(obj))
    if canonical == "type":
        content = args.get("text", args.get("content"))
        if not isinstance(content, str) or not content:
            return None
        return NativeAction(name="type", thought=thought, text=content, raw=json.dumps(obj))
    if canonical == "press":
        key = args.get("key", args.get("keys", args.get("hotkey")))
        if not isinstance(key, str) or not key.strip():
            return None
        return NativeAction(name="press", thought=thought, text=key.strip(), raw=json.dumps(obj))
    if canonical == "key":
        key = args.get("key", args.get("text", args.get("press")))
        if not isinstance(key, str) or not key.strip():
            return None
        return NativeAction(name="key", thought=thought, text=key.strip(), raw=json.dumps(obj))
    if canonical in ("hold", "release"):
        key = args.get("key", args.get("keys", args.get("text", args.get("press"))))
        if not isinstance(key, str) or not key.strip():
            return None
        return NativeAction(name=canonical, thought=thought, text=key.strip(),
                            raw=json.dumps(obj))
    if canonical == "done":
        content = args.get("content", args.get("text", args.get("answer", "")))
        return NativeAction(name="done", thought=thought,
                            text=content if isinstance(content, str) else "", raw=json.dumps(obj))
    if canonical == "call_user":
        content = args.get("content", args.get("reason", args.get("question", args.get("text", ""))))
        return NativeAction(name="call_user", thought=thought,
                            text=content if isinstance(content, str) else "", raw=json.dumps(obj))
    if canonical == "wait":
        return NativeAction(name="wait", thought=thought, raw=json.dumps(obj))
    if canonical == "launch":
        app = args.get("app_name", args.get("name", args.get("text", "")))
        if not isinstance(app, str) or not app.strip():
            return None
        return NativeAction(name="launch", thought=thought, text=app.strip(), raw=json.dumps(obj))
    if canonical in ("home", "back"):
        return NativeAction(name=canonical, thought=thought, raw=json.dumps(obj))
    if canonical == "navigate":
        url = args.get("url", args.get("text", ""))
        if not isinstance(url, str) or not url.strip():
            return None
        return NativeAction(name="navigate", thought=thought, text=url.strip(), raw=json.dumps(obj))
    if canonical == "script":
        cmd = args.get("command", args.get("cmd", args.get("content", args.get("text", ""))))
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        return NativeAction(name="script", thought=thought, text=cmd.strip(), raw=json.dumps(obj))
    if canonical == "api":
        tool_name = args.get("name", args.get("tool", ""))
        if not isinstance(tool_name, str) or not tool_name.strip():
            return None
        arguments = args.get("arguments", args.get("args", args.get("params", {})))
        payload = json.dumps({"name": tool_name.strip(), "arguments": arguments}, sort_keys=True)
        return NativeAction(name="api", thought=thought, text=payload, raw=json.dumps(obj))
    return None


def _parse_json_reply(text: str, *, family: str, width: float | None, height: float | None,
                      thought: str) -> NativeAction | None:
    for obj in _json_objects(text):
        if isinstance(obj.get("arguments"), dict) and isinstance(obj.get("name"), str):
            if obj["name"].lower() in ("computer_use", "computer-use"):
                inner = dict(obj["arguments"])
                action = _json_action(inner, family=family, width=width, height=height,
                                      thought=thought)
            else:
                action = _json_action(
                    {"action": "tool", "name": obj["name"], "arguments": obj["arguments"]},
                    family=family, width=width, height=height, thought=thought)
            if action is not None:
                return action
        action = _json_action(obj, family=family, width=width, height=height, thought=thought)
        if action is not None:
            return action
    return None


# ---------------------------------------------------------------------------
# Public parser
# ---------------------------------------------------------------------------

def _element_reference(kwargs: dict[str, str], positional: list[str], *, marks,
                       family: str, width: float | None, height: float | None):
    """Return a resolved mark or None; False means ordinary point parsing.

    A point accompanying ``element=`` must fall inside the selected inclusive
    rectangle. Invalid marks never degrade into free-coordinate clicks.
    """
    pos_keys = []
    if len(positional) == 1 and "=" in positional[0]:
        pos_kwargs, positional = _split_kwargs([positional[0]])
        pos_keys = [name for name in pos_kwargs if name in kwargs]
    key = next((name for name in ("element", "mark") if name in kwargs), None)
    if key is None and len(positional) == 1:
        if re.fullmatch(r"e[1-9][0-9]{0,2}", _unquote(positional[0]).strip()):
            key = "element"
            kwargs = dict(kwargs, element=positional.pop())
    if positional and len(positional) != 2:
        return False if key is None else None
    if len(positional) == 2:
        if key is None:
            return False
        if set(kwargs) - {key}:
            return None
        kwargs = {**kwargs, "x": positional[0], "y": positional[1]}
    if key is None:
        return False
    if set(kwargs) - {key, "start_box", "point", "start_point", "box", "position", "x", "y"}:
        return None
    if set(kwargs) & set(pos_keys) - {key}:
        return None
    ref = _unquote(kwargs.get(key, "")).strip()
    if not re.fullmatch(r"e[1-9][0-9]{0,2}", ref) or not marks:
        return None
    element = next((item for item in marks if getattr(item, "id", None) == ref), None)
    bounds = getattr(element, "bounds", None) if element is not None else None
    if (not isinstance(bounds, (tuple, list)) or len(bounds) != 4
            or width is None or height is None or width <= 0 or height <= 0):
        return None
    left, top, right, bottom = bounds
    if not (0 <= left < right < width and 0 <= top < bottom < height):
        return None
    point = _point_from_kwargs(kwargs, [], family=family, width=width, height=height)
    if any(name in kwargs for name in ("start_box", "point", "start_point", "box", "position", "x", "y")):
        if point is None:
            return None
        px, py = point[0] * width, point[1] * height
        if not left <= px <= right or not top <= py <= bottom:
            return None
    else:
        point = ((left + right + 1) / (2 * width), (top + bottom + 1) / (2 * height))
    return ref, tuple(bounds), point


def split_thought_action(raw: str) -> tuple[str, str]:
    """Return ``(thought, action_text)`` from one native model reply."""
    if not isinstance(raw, str) or not raw.strip():
        return "", ""
    thought = _extract_thought(raw)
    marker = _ACTION_MARKER_RE.search(raw)
    action_text = marker.group(1).strip() if marker else raw.strip()
    return thought, _strip_fences(action_text)


def parse_native_action(raw: str, model_id: str = "ui-tars-1.5-7b",
                        width: float | None = None,
                        height: float | None = None, *, marks=None) -> NativeAction | None:
    """Parse one native model reply into a :class:`NativeAction`, or ``None``.

    ``model_id`` selects the coordinate convention through
    :func:`savvy.grounding_prompts.model_family`: ``qwen2.5-vl`` uses absolute
    pixels in the model input frame (``width``/``height`` required); every
    other family uses the 0-1000 relative scale (values in ``[0, 1]`` are
    accepted as already normalized). Malformed, unknown or out-of-range
    actions return ``None`` (fail closed).
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    family = model_family(model_id)
    thought, action_text = split_thought_action(raw)
    if not action_text:
        return None

    name, args_text = _extract_call(action_text)
    if name is None:
        return _parse_json_reply(raw, family=family, width=width, height=height, thought=thought)

    canonical = _ACTION_NAMES.get(name.strip().lower())
    if canonical is None:
        return None
    parts = _split_args(args_text or "")
    kwargs, positional = _split_kwargs(parts)

    if canonical in _POINT_ACTIONS:
        if marks is not None and sum(
                re.match(r"^(?:element|mark)\s*=", part.strip(), re.I) is not None
                for part in parts) > 1:
            return None
        referenced = _element_reference(kwargs, positional, marks=marks, family=family,
                                       width=width, height=height)
        if referenced is None:
            return None
        if referenced is not False:
            ref, element_bounds, point = referenced
            return NativeAction(name=canonical, thought=thought, point=point, raw=raw,
                                element=ref, element_bounds=element_bounds)
        pt = _point_from_kwargs(kwargs, positional, family=family, width=width, height=height)
        if pt is None:
            return None
        return NativeAction(name=canonical, thought=thought, point=pt, raw=raw)

    if canonical == "drag":
        start = None
        end = None
        if len(positional) >= 4 and all(_numbers(p) for p in positional[:4]):
            nums = [_numbers(p) for p in positional[:4]]
            start = _point_from_numbers([nums[0][0], nums[1][0]], family=family,
                                        width=width, height=height)
            end = _point_from_numbers([nums[2][0], nums[3][0]], family=family,
                                      width=width, height=height)
        else:
            start = _point_from_kwargs(kwargs, positional, family=family, width=width,
                                       height=height,
                                       keys=("start_box", "start_point", "point", "from"))
            for key in ("end_box", "end_point", "to"):
                if key in kwargs:
                    end = _point_from_value(kwargs[key], family=family, width=width,
                                            height=height)
                    break
        if start is None or end is None:
            return None
        return NativeAction(name="drag", thought=thought, point=start, end_point=end, raw=raw)

    if canonical == "scroll":
        pt = _point_from_kwargs(kwargs, positional, family=family, width=width, height=height)
        direction = _unquote(kwargs.get("direction", kwargs.get("dir", ""))).strip().lower()
        if direction not in _SCROLL_DIRECTIONS:
            return None
        return NativeAction(name="scroll", thought=thought, point=pt, text=direction, raw=raw)

    if canonical == "type":
        content = kwargs.get("content", kwargs.get("text"))
        if content is None and positional:
            content = positional[0]
        if content is None:
            return None
        text = _unquote(content)
        if not text.strip():
            return None
        return NativeAction(name="type", thought=thought, text=text, raw=raw)

    if canonical == "press":
        key = kwargs.get("key", kwargs.get("keys", kwargs.get("hotkey")))
        if key is None and positional:
            key = positional[0]
        if key is None:
            return None
        text = _unquote(key).strip()
        if not text:
            return None
        return NativeAction(name="press", thought=thought, text=text, raw=raw)

    if canonical == "key":
        key = kwargs.get("key", kwargs.get("text", kwargs.get("press")))
        if key is None and positional:
            key = positional[0]
        if key is None and name.strip().lower() == "press_enter":
            key = "enter"
        if key is None:
            return None
        text = _unquote(key).strip()
        if not text:
            return None
        return NativeAction(name="key", thought=thought, text=text, raw=raw)

    if canonical in ("hold", "release"):
        key = kwargs.get("key", kwargs.get("keys", kwargs.get("text", kwargs.get("press"))))
        if key is None and positional:
            key = positional[0]
        if key is None:
            return None
        text = _unquote(key).strip()
        if not text:
            return None
        return NativeAction(name=canonical, thought=thought, text=text, raw=raw)

    if canonical == "done":
        content = kwargs.get("content", kwargs.get("text", ""))
        if not content and positional:
            content = positional[0]
        return NativeAction(name="done", thought=thought, text=_unquote(content) if content else "",
                            raw=raw)

    if canonical == "call_user":
        content = kwargs.get("content", kwargs.get("reason", kwargs.get("text", "")))
        if not content and positional:
            content = positional[0]
        return NativeAction(name="call_user", thought=thought,
                            text=_unquote(content) if content else "", raw=raw)

    if canonical == "wait":
        return NativeAction(name="wait", thought=thought, raw=raw)

    if canonical == "launch":
        app = kwargs.get("app_name", kwargs.get("name", kwargs.get("content")))
        if app is None and positional:
            app = positional[0]
        if app is None:
            return None
        text = _unquote(app).strip()
        if not text:
            return None
        return NativeAction(name="launch", thought=thought, text=text, raw=raw)

    if canonical in ("home", "back"):
        return NativeAction(name=canonical, thought=thought, raw=raw)

    if canonical == "script":
        cmd = kwargs.get("command", kwargs.get("cmd", kwargs.get("content", kwargs.get("text"))))
        if cmd is None and positional:
            cmd = positional[0]
        if cmd is None:
            return None
        text = _unquote(cmd).strip()
        if not text:
            return None
        return NativeAction(name="script", thought=thought, text=text, raw=raw)

    if canonical == "api":
        tool_name = kwargs.get("name", kwargs.get("tool"))
        if tool_name is None and positional:
            tool_name = positional[0]
        if tool_name is None:
            return None
        tool_name = _unquote(tool_name).strip()
        if not tool_name:
            return None
        raw_args = kwargs.get("arguments", kwargs.get("args", kwargs.get("params", "{}")))
        raw_args = _unquote(raw_args).strip() or "{}"
        try:
            parsed_args = json.loads(raw_args)
        except ValueError:
            try:
                parsed_args = ast.literal_eval(raw_args)
            except (ValueError, SyntaxError):
                parsed_args = raw_args
        payload = json.dumps({"name": tool_name, "arguments": parsed_args}, sort_keys=True)
        return NativeAction(name="api", thought=thought, text=payload, raw=raw)

    return None


# ---------------------------------------------------------------------------
# pyautogui interop (code generation only; nothing is executed here)
# ---------------------------------------------------------------------------

_PYAUTOGUI_ARROWS = {
    "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
}


def _pyautogui_key(key: str) -> str:
    k = key.strip().lower()
    if k in _PYAUTOGUI_ARROWS:
        return _PYAUTOGUI_ARROWS[k]
    if k == "space":
        return " "
    return k


def _pyautogui_quote(text: str) -> str:
    body = (text.replace("\\", "\\\\").replace("'", "\\'")
            .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return "'" + body + "'"


def _pyautogui_comment(text: str) -> str:
    return " ".join(str(text).split())


def _pyautogui_point(point: tuple[float, float] | None,
                     width: int | None, height: int | None
                     ) -> tuple[float, float] | None:
    if point is None or not width or not height:
        return None
    return round(point[0] * width, 3), round(point[1] * height, 3)


def to_pyautogui(action: NativeAction, width: int | None, height: int | None, *,
                 input_swap: bool = False) -> str:
    """Render one parsed action as pyautogui code for OSWorld-style runners.

    Mirrors the UI-TARS ``parsing_response_to_pyautogui_code`` conventions:
    pixel coordinates come from the normalized point and the frame size,
    ``hotkey`` splits keys on spaces, ``type`` pastes through the clipboard
    when ``input_swap`` is true and writes otherwise, and a trailing newline
    presses enter. ``finished`` renders as ``DONE``. Actions pyautogui cannot
    express render as a comment line; nothing here is executed by Savvy.
    """
    name = action.name
    if name == "done":
        return "DONE"
    if name == "wait":
        return "time.sleep(5)"
    if name in ("click", "double", "right_click", "move", "long_press"):
        pt = _pyautogui_point(action.point, width, height)
        if pt is None:
            return f"# {name}: no pixel target"
        x, y = pt
        if name == "click":
            return f"pyautogui.click({x}, {y}, button='left')"
        if name == "double":
            return f"pyautogui.doubleClick({x}, {y}, button='left')"
        if name == "right_click":
            return f"pyautogui.click({x}, {y}, button='right')"
        if name == "move":
            return f"pyautogui.moveTo({x}, {y})"
        return f"pyautogui.mouseDown({x}, {y})\ntime.sleep(0.5)\npyautogui.mouseUp({x}, {y})"
    if name == "drag":
        start = _pyautogui_point(action.point, width, height)
        end = _pyautogui_point(action.end_point, width, height)
        if start is None or end is None:
            return "# drag: no pixel target"
        return (f"pyautogui.moveTo({start[0]}, {start[1]})\n"
                f"pyautogui.dragTo({end[0]}, {end[1]}, duration=1.0)")
    if name == "scroll":
        pt = _pyautogui_point(action.point, width, height)
        direction = action.text.lower()
        if direction in ("up", "down"):
            amount = 5 if direction == "up" else -5
            if pt is None:
                return f"pyautogui.scroll({amount})"
            return f"pyautogui.scroll({amount}, x={pt[0]}, y={pt[1]})"
        if direction in ("left", "right"):
            amount = -5 if direction == "left" else 5
            if pt is None:
                return f"pyautogui.hscroll({amount})"
            return f"pyautogui.hscroll({amount}, x={pt[0]}, y={pt[1]})"
        return f"# scroll: unknown direction {_pyautogui_comment(direction)}"
    if name == "type":
        content = action.text
        stripped = content.rstrip("\n")
        lines: list[str] = []
        if input_swap:
            lines.append("import pyperclip")
            lines.append(f"pyperclip.copy({_pyautogui_quote(stripped)})")
            lines.append("pyautogui.hotkey('ctrl', 'v')")
        else:
            lines.append(f"pyautogui.write({_pyautogui_quote(stripped)}, interval=0.1)")
        lines.append("time.sleep(0.5)")
        if content.endswith("\n"):
            lines.append("pyautogui.press('enter')")
        return "\n".join(lines)
    if name == "press":
        keys = [_pyautogui_key(k) for k in action.text.split() if k.strip()]
        if not keys:
            return "# hotkey: no keys"
        return "pyautogui.hotkey(" + ", ".join(repr(k) for k in keys) + ")"
    if name == "key":
        return f"pyautogui.press({_pyautogui_key(action.text)!r})"
    if name == "hold":
        return f"pyautogui.keyDown({_pyautogui_key(action.text)!r})"
    if name == "release":
        return f"pyautogui.keyUp({_pyautogui_key(action.text)!r})"
    if name == "home":
        return "pyautogui.press('home')"
    if name == "back":
        return "pyautogui.hotkey('alt', 'left')"
    if name == "launch":
        return f"# open_app: {_pyautogui_comment(action.text)}"
    if name == "call_user":
        return f"# call_user: {_pyautogui_comment(action.text)}"
    if name in ("script", "api", "navigate"):
        return f"# {name}: {_pyautogui_comment(action.text)}"
    return f"# Unrecognized action type: {name}"
