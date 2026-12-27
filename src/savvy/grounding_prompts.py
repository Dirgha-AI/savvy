"""Grounding prompt builders and response parsers for native VLM action formats.

Pure stdlib (no torch/transformers/modal) so the eval harness can mount the
package into a Modal image and unit tests never touch Modal.

Verified native formats (Dec 2026):

Qwen3-VL (e.g. Qwen/Qwen3-VL-4B-Instruct)
  * Coordinates are relative on a 0-1000 scale (not pixels): Qwen3-VL technical
    report arXiv:2511.21631 section 3.2.4; cookbook
    https://github.com/QwenLM/Qwen3-VL/blob/main/cookbooks/2d_grounding.ipynb
  * Documented point-grounding reply is JSON with a ``point_2d`` pair:
    {"point_2d": [x, y], "label": "..."} (cookbook prompt: "Locate ... with
    points, report their point coordinates ... in JSON format like this:
    {\"point_2d\": [x, y], \"label\": \"person\"}").
  * Qwen3-VL computer/mobile-use cookbooks also emit tool calls with
    ``"coordinate": [x, y]`` on the same 0-1000 relative scale
    (cookbooks/computer_use.ipynb, cookbooks/mobile_agent.ipynb).

UI-TARS-1.5-7B
  * Prompt template and action grammar from
    https://github.com/bytedance/UI-TARS/blob/main/README_v1.md and the
    inference script in https://huggingface.co/ByteDance-Seed/UI-TARS-1.5-7B/discussions/6
    ("click(start_box='<|box_start|>(x1,y1)<|box_end|>')").
  * Coordinates are relative 0-1000: x_abs = round(width * x / 1000),
    y_abs = round(height * y / 1000) (README_v1.md "Explanation of Inference Results").
  * action_parser also accepts ``click(point=' x1 y1 ')`` / ``<point>x y</point>``.

Fara1.5-9B (microsoft/Fara1.5-9B, https://github.com/microsoft/fara)
  * Emits ``<tool_call>{"name": "computer_use", "arguments": {"action":
    "left_click", "coordinate": [x, y]}}</tool_call>``.  The official harness
    fixes the model display space to FARA_DISPLAY_SIZE = 1000 (0-1000, not the
    1440x900 viewport; the system prompt tells the model "The screen's
    resolution is 1000x1000" and ``_proc`` scales display coords to the
    viewport): src/fara/agents/coord_spaces.py, src/fara/agents/fara/_prompts.py,
    src/fara/agents/fara/fara15_agent.py, tests/test_fara15.py.
  * The HF model card's illustrative snippet shows ``{"action": "left_click",
    "x": 342, "y": 187}`` (x/y keys).  Both key shapes are accepted, both are
    interpreted on the repo's 0-1000 display scale.  Uncertainty: the card
    calls them "pixel coordinates" at 1440x900, which conflicts with the repo's
    fixed 1000 display space; we follow the shipped harness code.

Scale rule for 0-1000 models (Qwen3-VL, UI-TARS, Fara): values must lie within
[0, 1000] and are divided by 1000.  As a documented leniency, if BOTH values
are in [0, 1], they are treated as already normalized (0-1) and returned
unchanged; values outside the range (e.g. > 1000 or negative) are rejected
(``None``).  For a 4-number box (x1, y1, x2, y2) the centre is used.

Qwen2.5-VL (e.g. Qwen/Qwen2.5-VL-7B-Instruct) is DIFFERENT: it emits ABSOLUTE
PIXEL coordinates in the model's (smart_resize'd) input image frame, not
0-1000.  Verified from the Qwen2.5-VL technical report / blog
(https://qwenlm.github.io/blog/qwen2.5-vl/ "Precise Object Grounding": JSON
{"point_2d": [x, y], "label": ...} with actual image-scale coordinates) and
the Qwen2.5-VL cookbook at commit 284163291a (before the Sep-2025 overwrite):
cookbooks/spatial_understanding.ipynb takes input_height/input_width from
inputs["image_grid_thw"] * patch_size (14) and rescales model coordinates by
original_width / input_width; it also documents the JSON point format
{"point_2d": [x, y], "label": "object name/description"} and XML
<points ...>point</points> form.  Normalization therefore divides by the
input-frame width/height passed as image_width/image_height; without those
dimensions an absolute-pixel point cannot be normalized and returns None.
"""
from __future__ import annotations

import ast
import json
import math
import re

PROMPT_MODES = ("generic", "native")

_GENERIC_TEMPLATE = (
    "Click on the {instruction}. Reply with ONLY a JSON object "
    '{{"x": <0-1>, "y": <0-1>}} giving the click point in normalized '
    "coordinates."
)

# UI-TARS-1.5 COMPUTER_USE template (README_v1.md / HF discussion #6).
_UI_TARS_COMPUTER_USE = """You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task.

## Output Format
```
Thought: ...
Action: ...
```

## Action Space

click(start_box='<|box_start|>(x1,y1)<|box_end|>')
left_double(start_box='<|box_start|>(x1,y1)<|box_end|>')
right_single(start_box='<|box_start|>(x1,y1)<|box_end|>')
drag(start_box='<|box_start|>(x1,y1)<|box_end|>', end_box='<|box_start|>(x3,y3)<|box_end|>')
hotkey(key='')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='<|box_start|>(x1,y1)<|box_end|>', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished()
call_user() # Submit the task and call the user when the task is unsolvable, or when you need the user's help.

## Note
- Use English in `Thought` part.
- Write a small plan and finally summarize your next action (with its target element) in one sentence in `Thought` part.

## User Instruction
{instruction}
"""

# UI-TARS-1.5 MOBILE_USE template (same action grammar, mobile actions).
_UI_TARS_MOBILE_USE = """You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task.

## Output Format
```
Thought: ...
Action: ...
```

## Action Space

click(point='<point>x1 y1</point>')
long_press(point='<point>x1 y1</point>')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(point='<point>x1 y1</point>', direction='down or up or right or left')
open_app(app_name='')
drag(start_point='<point>x1 y1</point>', end_point='<point>x2 y2</point>')
press_home()
press_back()
finished(content='xxx')
call_user() # Submit the task and call the user when the task is unsolvable, or when you need the user's help.

## Note
- Use English in `Thought` part.
- Write a small plan and finally summarize your next action (with its target element) in one sentence in `Thought` part.

## User Instruction
{instruction}
"""

_ACTION_TEMPLATES = {
    "computer_use": _UI_TARS_COMPUTER_USE,
    "mobile_use": _UI_TARS_MOBILE_USE,
}

_HYBRID_ACTIONS = """
## Additional actions (hybrid SDK)

run(command='...') # run a shell command in the task sandbox
tool(name='...', arguments='{"key": "value"}') # call an MCP tool by name
"""


def build_action_prompt(model_id: str, instruction: str,
                        template: str = "computer_use",
                        allow_tools: bool = False) -> str:
    """Return the native multi-step action prompt for a model family.

    ``template`` is ``computer_use`` (desktop) or ``mobile_use``; the
    instruction is embedded in the template. ``allow_tools`` appends the
    hybrid SDK action lines (``run`` / ``tool``) so one trajectory can mix
    GUI and tool actions under the same gate and receipts.
    """
    if template not in _ACTION_TEMPLATES:
        raise ValueError(f"template must be one of {sorted(_ACTION_TEMPLATES)}, got {template!r}")
    prompt = _ACTION_TEMPLATES[template].format(instruction=instruction)
    if allow_tools:
        prompt = prompt.rstrip() + "\n" + _HYBRID_ACTIONS
    return prompt


def model_family(model_id: str) -> str:
    """Map a model id to its native prompt/parse family.

    Returns "qwen3-vl", "qwen2.5-vl", "fara", or "ui-tars".  Unknown models
    fall back to "qwen3-vl" (a 0-1000 ``point_2d`` JSON request/parser).
    """
    m = (model_id or "").lower()
    if "fara" in m:
        return "fara"
    if "ui-tars" in m or "ui_tars" in m or "uitars" in m:
        return "ui-tars"
    if "qwen2.5-vl" in m or "qwen2_5-vl" in m or "qwen2.5_vl" in m:
        return "qwen2.5-vl"
    return "qwen3-vl"  # includes "qwen3-vl"; safe 0-1000 fallback for others


def build_prompt(model_id: str, instruction: str, mode: str) -> str:
    """Return the text part of the grounding prompt (the eval adds the image).

    mode "generic" returns the historical JSON prompt byte-for-byte;
    mode "native" returns the model family's native action/point request.
    """
    if mode not in PROMPT_MODES:
        raise ValueError(f"prompt_mode must be one of {PROMPT_MODES}, got {mode!r}")
    if mode == "generic":
        return _GENERIC_TEMPLATE.format(instruction=instruction)
    family = model_family(model_id)
    if family == "fara":
        # Fara1.5 tool-call grounding request in its fixed 0-1000 display space.
        return (
            f"Task: {instruction}\n"
            "Click on the element that completes this task. "
            "The screen's resolution is 1000x1000. "
            "Respond with a single computer_use tool call in the format "
            '<tool_call>{"name": "computer_use", "arguments": '
            '{"action": "left_click", "coordinate": [x, y]}}</tool_call> '
            "where x and y are coordinates in the 0-1000 display coordinate space."
        )
    if family == "ui-tars":
        return _UI_TARS_COMPUTER_USE.format(instruction=instruction)
    if family == "qwen2.5-vl":
        # Qwen2.5-VL native point JSON shape (absolute pixels, NOT 0-1000).
        return (
            f"Locate the {instruction}, output the point coordinates in JSON "
            'format like this: {"point_2d": [x, y], "label": "target"}. '
            "Output absolute pixel coordinates in the input image."
        )
    # Qwen3-VL native point-grounding shape (documented point_2d JSON, 0-1000).
    return (
        f"Locate the {instruction} with a point, report its point coordinates "
        'in JSON format like this: {"point_2d": [x, y], "label": "target"}. '
        "Coordinates use the 0-1000 normalized coordinate system."
    )


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

_NUM_RE = re.compile(r"-?(?:\d+\.\d+|\d+|\.\d+)")
_POINT2D_RE = re.compile(
    r"""["']?point_2d["']?\s*[:=]\s*[\[(]\s*([^\]\)]+?)\s*[\])]""", re.S
)
_COORDINATE_RE = re.compile(
    r"""(?<![A-Za-z0-9_])["']?coordinate["']?\s*[:=]\s*[\[(]\s*([^\]\)]+?)\s*[\])]""",
    re.S,
)


def _nums(value) -> list[float]:
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    if isinstance(value, (list, tuple)):
        out: list[float] = []
        for v in value:
            out.extend(_nums(v))
        return out
    return [float(n) for n in _NUM_RE.findall(str(value))]


def _norm_pair(x: float, y: float, scale: float = 1000.0) -> tuple[float, float] | None:
    """Normalize a 0-1000 pair to 0-1; both-in-[0,1] values are kept as 0-1."""
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if x < 0 or y < 0:
        return None
    if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
        return (float(x), float(y))
    if x <= scale and y <= scale:
        return (x / scale, y / scale)
    return None


def _point_or_box(vals: list[float], scale: float = 1000.0) -> tuple[float, float] | None:
    """2 numbers = point; 4 numbers = (x1, y1, x2, y2) whose centre is the point."""
    if len(vals) == 2:
        return _norm_pair(vals[0], vals[1], scale)
    if len(vals) == 4:
        if all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in vals):
            return ((vals[0] + vals[2]) / 2.0, (vals[1] + vals[3]) / 2.0)
        if all(math.isfinite(v) and 0.0 <= v <= scale for v in vals):
            return (
                ((vals[0] + vals[2]) / 2.0) / scale,
                ((vals[1] + vals[3]) / 2.0) / scale,
            )
        return None
    return None


def _balanced_json_objects(text: str) -> list[dict]:
    """Decode every top-level JSON object embedded in arbitrary prose."""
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


def _parse_qwen(raw: str) -> tuple[float, float] | None:
    """Qwen3-VL: point_2d JSON, tool-call coordinate, or {"x", "y"} (0-1000)."""
    for pattern in (_POINT2D_RE, _COORDINATE_RE):
        matches = list(pattern.finditer(raw))
        if matches:
            for m in matches:
                vals = _nums(m.group(1))
                if len(vals) >= 2:
                    pt = _norm_pair(vals[0], vals[1])
                    if pt is not None:
                        return pt
            return None  # documented field present but out of range / nonsense
    found_xy = False
    for obj in _balanced_json_objects(raw):
        if "x" in obj and "y" in obj:
            found_xy = True
            xs, ys = _nums(obj.get("x")), _nums(obj.get("y"))
            if xs and ys:
                pt = _norm_pair(xs[0], ys[0])
                if pt is not None:
                    return pt
    if found_xy:
        return None
    return None


_FARA_POINTER_ACTIONS = {
    "left_click",
    "double_click",
    "right_click",
    "triple_click",
    "mouse_move",
    "left_click_drag",
}
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)
_FARA_COORD_RE = re.compile(
    r"""(?<![A-Za-z0-9_])["']?coordinate["']?\s*[:=]\s*[\[(]\s*([-0-9.,\s]+)""", re.S
)
_FARA_XY_RE = re.compile(
    r"""["']?x["']?\s*[:=]\s*["']?(-?\d+(?:\.\d+)?)["']?[\s,}]*"""
    r"""["']?y["']?\s*[:=]\s*["']?(-?\d+(?:\.\d+)?)""",
    re.S,
)


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[A-Za-z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _fara_args(args: dict) -> tuple[bool, tuple[float, float] | None]:
    """Return (handled, point) for one Fara arguments/object dict."""
    action = args.get("action")
    if action is not None and action not in _FARA_POINTER_ACTIONS:
        return False, None  # e.g. terminate / wait: not a click
    if "coordinate" in args:
        vals = _nums(args["coordinate"])
        if len(vals) >= 2:
            return True, _norm_pair(vals[0], vals[1])
        return True, None
    if "x" in args and "y" in args:
        xs, ys = _nums(args["x"]), _nums(args["y"])
        if xs and ys:
            return True, _norm_pair(xs[0], ys[0])
        return True, None
    return False, None


def _fara_walk(obj) -> tuple[bool, tuple[float, float] | None]:
    if isinstance(obj, dict):
        args = obj.get("arguments")
        if isinstance(args, dict):
            handled, pt = _fara_args(args)
            if handled:
                return True, pt
        handled, pt = _fara_args(obj)
        if handled:
            return True, pt
        for v in obj.values():
            handled, pt = _fara_walk(v)
            if handled:
                return True, pt
    elif isinstance(obj, list):
        for v in obj:
            handled, pt = _fara_walk(v)
            if handled:
                return True, pt
    return False, None


def _parse_fara(raw: str) -> tuple[float, float] | None:
    """Fara1.5: <tool_call> computer_use JSON in 0-1000 display space."""
    blocks = _TOOL_CALL_RE.findall(raw)
    parsed_any = False
    for block in blocks:
        body = _strip_fences(block)
        obj = None
        for loader in (json.loads, ast.literal_eval):
            try:
                obj = loader(body)
                break
            except Exception:
                obj = None
        if isinstance(obj, dict):
            parsed_any = True
            handled, pt = _fara_walk(obj)
            if handled:
                return pt
    if not blocks:
        for obj in _balanced_json_objects(raw):
            parsed_any = True
            handled, pt = _fara_walk(obj)
            if handled:
                return pt
    if parsed_any and blocks:
        return None  # valid JSON tool call but no pointer coordinate
    # Fallback for truncated / slightly malformed tool calls: salvage the
    # coordinate fields textually, still under the strict range rules.
    m = _FARA_COORD_RE.search(raw)
    if m:
        vals = _nums(m.group(1))
        if len(vals) >= 2:
            return _norm_pair(vals[0], vals[1])
        return None
    m = _FARA_XY_RE.search(raw)
    if m:
        return _norm_pair(float(m.group(1)), float(m.group(2)))
    return None


_UITARS_BOX_TOKEN_RE = re.compile(
    r"<\|box_start\|>\s*[\(\[]?\s*([-0-9.,\s]+?)\s*[\)\]]?\s*<\|box_end\|>"
)
_UITARS_START_QUOTED_RE = re.compile(r"""start_box\s*=\s*(['"])(.*?)\1""", re.S)
_UITARS_START_BARE_RE = re.compile(
    r"""start_box\s*=\s*([\(\[]?\s*[-0-9.,\s]+\s*[\)\]]?)"""
)
_UITARS_POINT_TAG_RE = re.compile(r"<point>\s*([^<]+?)\s*</point>")
_UITARS_CLICK_POINT_RE = re.compile(r"""click\s*\(\s*point\s*=\s*(['"])(.*?)\1""", re.S)
_UITARS_CLICK_XY_RE = re.compile(
    r"click\s*\(\s*x\s*=\s*(-?\d+(?:\.\d+)?)\s*,\s*y\s*=\s*(-?\d+(?:\.\d+)?)"
)
_UITARS_CLICK_BARE_RE = re.compile(
    r"click\s*\(\s*[\(\[]?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*[\)\]]?\s*\)"
)


def _parse_ui_tars(raw: str) -> tuple[float, float] | None:
    """UI-TARS: click(start_box='<|box_start|>(x,y)<|box_end|>') on 0-1000."""
    for regex, group in (
        (_UITARS_BOX_TOKEN_RE, 1),
        (_UITARS_START_QUOTED_RE, 2),
        (_UITARS_START_BARE_RE, 1),
        (_UITARS_POINT_TAG_RE, 1),
        (_UITARS_CLICK_POINT_RE, 2),
    ):
        m = regex.search(raw)
        if m:
            vals = _nums(m.group(group))
            return _point_or_box(vals)
    m = _UITARS_CLICK_XY_RE.search(raw)
    if m:
        return _norm_pair(float(m.group(1)), float(m.group(2)))
    m = _UITARS_CLICK_BARE_RE.search(raw)
    if m:
        return _norm_pair(float(m.group(1)), float(m.group(2)))
    return None


_QWEN25_XML_POINTS_RE = re.compile(r"<points\s+([^>]+)>", re.S | re.I)
_ATTR_RE = {
    k: re.compile(rf"""\b{k}\s*=\s*["']?(-?\d+(?:\.\d+)?)""", re.I)
    for k in ("x1", "y1")
}


def _abs_point(vals: list[float], width: float | None,
               height: float | None) -> tuple[float, float] | None:
    """Validate absolute-pixel (x, y) against the model input frame and normalize."""
    if width is None or height is None:
        return None
    try:
        w, h = float(width), float(height)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0):
        return None
    if len(vals) != 2:
        return None
    x, y = vals
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if x < 0 or y < 0 or x > w or y > h:
        return None
    return (x / w, y / h)


def _parse_qwen25(raw: str, image_width: float | None,
                  image_height: float | None) -> tuple[float, float] | None:
    """Qwen2.5-VL: point_2d JSON (or XML <points x1= y1=>) in ABSOLUTE pixels."""
    matches = list(_POINT2D_RE.finditer(raw))
    if matches:
        for m in matches:
            vals = _nums(m.group(1))
            pt = _abs_point(vals, image_width, image_height)
            if pt is not None:
                return pt
        return None  # documented field present but out of frame / malformed
    # Alternate documented XML point form from the Qwen2.5-VL cookbook:
    # <points x1="706" y1="238" alt="...">label</points>
    for m in _QWEN25_XML_POINTS_RE.finditer(raw):
        attrs = m.group(1)
        xm, ym = _ATTR_RE["x1"].search(attrs), _ATTR_RE["y1"].search(attrs)
        if xm and ym:
            pt = _abs_point([float(xm.group(1)), float(ym.group(1))],
                            image_width, image_height)
            if pt is not None:
                return pt
            return None
    return None


def parse_native_point(model_id: str, raw: str,
                       image_width: float | None = None,
                       image_height: float | None = None) -> tuple[float, float] | None:
    """Parse a native model reply into NORMALIZED (x, y) in [0, 1], or None.

    Dispatches on ``model_family(model_id)``; unknown models use the Qwen3-VL
    0-1000 JSON parser as the safe fallback.  Whitespace, quotes, markdown
    fences and surrounding thought text are tolerated; out-of-range numbers,
    wrong arity, and non-pointer actions (e.g. Fara ``terminate``) return None.

    ``image_width``/``image_height`` are REQUIRED for Qwen2.5-VL, whose native
    coordinates are absolute pixels in the model's input image frame (pass the
    resized processor input dimensions: image_grid_thw * patch_size).  Other
    families ignore these arguments.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    family = model_family(model_id)
    if family == "fara":
        return _parse_fara(raw)
    if family == "ui-tars":
        return _parse_ui_tars(raw)
    if family == "qwen2.5-vl":
        return _parse_qwen25(raw, image_width, image_height)
    return _parse_qwen(raw)
