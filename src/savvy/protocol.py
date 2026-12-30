"""Versioned perception and action wire schema, bound to the policy gate.

Two JSON documents cross the model boundary:

* ``savvy.perception.v1`` — one observation: frame metadata (dimensions, hash,
  changed-block count), optional accessibility element table with integer refs,
  the channels that contributed, and judge flags. Raw frame bytes and secret
  values never enter the payload.
* ``savvy.action.v1`` — one proposed action: canonical kind, target either an
  element ref from a specific observation or a normalized point in ``[0, 1]``,
  and the per-kind parameters (text, keys, direction, amount). Every action
  names the ``observation_id`` it was grounded against so a stale plan is
  refused instead of executed against a changed screen.

:func:`bind_action` validates an action payload, maps it to a
:class:`~savvy.gate.Action`, and runs the existing gate classifier plus the
actuation-mode allowlist. Unknown kinds, malformed targets, missing or stale
observation ids and invalid parameters fail closed to ``BLOCK``. Nothing in
this module executes or dispatches anything.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .gate import Action, ActuationMode, DomainGuard, GateDecision, Risk, classify, mode_allows
from .privacy import known_secret_values, redact_payload

PERCEPTION_SCHEMA = "savvy.perception.v1"
ACTION_SCHEMA = "savvy.action.v1"
MAX_BATCH = 16

_GATE_KINDS = {
    "click": "click", "double_click": "double", "right_click": "right_click",
    "drag": "drag", "scroll": "scroll", "type": "type", "key": "key",
    "hotkey": "press", "hold": "hold", "release": "release", "move": "move",
    "wait": "wait", "done": "done", "call_user": "call_user",
}
_GROUNDED_KINDS = frozenset({"click", "double_click", "right_click", "move"})
_OPTIONAL_TARGET_KINDS = frozenset({"scroll", "drag"})
_TEXT_KINDS = frozenset({"type"})
_KEY_KINDS = frozenset({"key", "hotkey", "hold", "release"})
_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_ALLOWED_FIELDS = frozenset({
    "schema_version", "action_id", "observation_id", "kind", "target", "to",
    "text", "keys", "direction", "amount",
})
MAX_TEXT = 10_000
MAX_AMOUNT = 50


class ActionError(ValueError):
    """One rejected action payload, with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ParsedAction:
    """A validated action payload and the observation it was grounded on."""

    kind: str
    observation_id: str = ""
    action_id: str = ""
    target: Mapping[str, Any] | None = None
    to: Mapping[str, Any] | None = None
    text: str = ""
    keys: tuple[str, ...] = ()
    direction: str = ""
    amount: int = 0
    element: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class BoundAction:
    """One action after schema validation, gate classification and mode checks."""

    parsed: ParsedAction | None
    action: Action | None
    risk: Risk
    decision: GateDecision
    reason: str
    mode_allowed: bool
    mode: ActuationMode = ActuationMode.DRY_RUN

    @property
    def allowed(self) -> bool:
        return self.decision is GateDecision.ALLOW and self.mode_allowed


def _observation_id(width: int, height: int, frame_sha256: str, seq: int) -> str:
    raw = f"{PERCEPTION_SCHEMA}|{seq}|{width}|{height}|{frame_sha256}".encode()
    return "obs_" + hashlib.sha256(raw).hexdigest()[:16]


def _element_rows(observation: object) -> list[Mapping[str, Any]]:
    """Element rows from a perception payload dict or an Observation object."""
    if isinstance(observation, Mapping):
        rows = observation.get("elements") or []
        return [row for row in rows if isinstance(row, Mapping)]
    rows = []
    for element in getattr(observation, "elements", None) or ():
        bounds = getattr(element, "bounds", None)
        enabled = bool(getattr(element, "enabled", True))
        rows.append({
            "ref": getattr(element, "ref", None), "role": getattr(element, "role", ""),
            "name": getattr(element, "name", ""), "source": getattr(element, "source", ""),
            "bounds": list(bounds) if bounds is not None else None,
            "enabled": enabled, "interactable": enabled and bounds is not None,
        })
    return rows


def _dims(observation: object | None) -> tuple[int, int]:
    """Frame dimensions from a perception payload dict or an Observation."""
    if isinstance(observation, Mapping):
        frame = observation.get("frame")
        frame = frame if isinstance(frame, Mapping) else {}
        width, height = frame.get("width", 0), frame.get("height", 0)
    else:
        width = getattr(observation, "width", 0)
        height = getattr(observation, "height", 0)
    try:
        return max(0, int(width or 0)), max(0, int(height or 0))
    except (TypeError, ValueError):
        return 0, 0


def _payload_observation_id(observation: object) -> str:
    if isinstance(observation, Mapping):
        value = observation.get("observation_id", "")
        return value if isinstance(value, str) else ""
    width, height = _dims(observation)
    frame = getattr(observation, "frame", None)
    frame_sha = hashlib.sha256(frame).hexdigest() if frame else ""
    seq = int(getattr(observation, "seq", 0) or 0)
    return _observation_id(width, height, frame_sha, seq)


def perception_payload(observation: object, *, max_elements: int = 200,
                       secrets: object | None = None) -> dict:
    """Build one ``savvy.perception.v1`` document from an Observation.

    The frame is represented by metadata only (dimensions, SHA-256, changed
    block count), never raw pixels. Element names and other strings are
    scrubbed with ``secrets`` before the payload is returned.
    """
    width = int(getattr(observation, "width", 0) or 0)
    height = int(getattr(observation, "height", 0) or 0)
    frame = getattr(observation, "frame", None)
    frame_sha = hashlib.sha256(frame).hexdigest() if frame else ""
    seq = int(getattr(observation, "seq", 0) or 0)
    changed = getattr(observation, "changed", None) or []
    judge = getattr(observation, "judge", None) or {}
    rows = _element_rows(observation)[: max(0, int(max_elements))]
    channels = sorted({str(row.get("source", "")) for row in rows if row.get("source")})
    if frame:
        channels.insert(0, "screenshot")
    payload = {
        "schema_version": PERCEPTION_SCHEMA,
        "observation_id": _observation_id(width, height, frame_sha, seq),
        "seq": seq,
        "frame": {"width": width, "height": height, "sha256": frame_sha,
                  "changed_count": len(changed), "channels": channels},
        "elements": [
            {
                "ref": row.get("ref"), "role": str(row.get("role", "")),
                "name": str(row.get("name", "")), "source": str(row.get("source", "")),
                "bounds": list(row["bounds"]) if row.get("bounds") is not None else None,
                "enabled": bool(row.get("enabled", True)),
                "interactable": bool(row.get("interactable",
                                             row.get("enabled", True)
                                             and row.get("bounds") is not None)),
            }
            for row in rows
        ],
        "flags": {
            "prompt_injection": bool(judge.get("prompt_injection_detected")),
            "bot_block": bool(judge.get("bot_block_or_captcha_detected")),
            "flagged": bool(getattr(observation, "flagged", False)),
        },
        "error": str(getattr(observation, "error", "") or ""),
    }
    return redact_payload(payload, secrets=known_secret_values(secrets))  # type: ignore[return-value]


def perception_text(payload: Mapping[str, Any], *, max_elements: int = 200) -> str:
    """Compact model-facing text view of a perception payload (a11y first)."""
    frame = payload.get("frame") or {}
    header = (
        f"{frame.get('width', 0)}x{frame.get('height', 0)}"
        f" | observation {payload.get('observation_id', '')}"
        f" | {frame.get('changed_count', 0)} changed"
        f" | {len(payload.get('elements') or [])} elements"
    )
    flags = payload.get("flags") or {}
    if flags.get("flagged"):
        header += " | flagged"
    lines = [header]
    for row in (payload.get("elements") or [])[: max(0, int(max_elements))]:
        if not isinstance(row, Mapping):
            continue
        bounds = row.get("bounds")
        where = (f" at ({bounds[0]},{bounds[1]}) {bounds[2]}x{bounds[3]}"
                 if isinstance(bounds, list) and len(bounds) == 4 else " no bounds")
        mark = "" if row.get("interactable", True) else " (not interactable)"
        lines.append(
            f"#{row.get('ref')} {row.get('role', '')} {row.get('name', '')}"
            f" [{row.get('source', '')}]{where}{mark}"
        )
    if payload.get("error"):
        lines.append("error: " + str(payload["error"]))
    return "\n".join(lines)


def _point(raw: object, field: str) -> tuple[float, float]:
    if not isinstance(raw, Mapping):
        raise ActionError("bad_target", f"{field} must be an object with x and y")
    x = raw.get("x")
    y = raw.get("y")
    for name, value in (("x", x), ("y", y)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ActionError("bad_target", f"{field}.{name} must be a number")
        if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
            raise ActionError(
                "bad_target", f"{field}.{name} must be normalized in [0, 1], got {value!r}")
    return float(x), float(y)


def _element(observation: object | None, raw: object) -> Mapping[str, Any]:
    if observation is None:
        raise ActionError("missing_observation", "an element target needs its observation")
    if not isinstance(raw, Mapping):
        raise ActionError("bad_target", "element target must be an object with ref")
    ref = raw.get("ref")
    if isinstance(ref, bool) or not isinstance(ref, int):
        raise ActionError("bad_target", "element ref must be an integer")
    for row in _element_rows(observation):
        if row.get("ref") == ref:
            if not row.get("enabled", True):
                raise ActionError("disabled_target", f"element #{ref} is disabled")
            bounds = row.get("bounds")
            if not isinstance(bounds, Sequence) or isinstance(bounds, (str, bytes)) or len(bounds) != 4:
                raise ActionError("no_bounds", f"element #{ref} has no bounds")
            if any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(float(v)) for v in bounds):
                raise ActionError("bad_bounds", f"element #{ref} has invalid bounds")
            return row
    raise ActionError("unknown_ref", f"element #{ref} is not in the observation")


def parse_action(payload: object, observation: object | None = None) -> ParsedAction:
    """Validate one ``savvy.action.v1`` payload against its observation."""
    if not isinstance(payload, Mapping):
        raise ActionError("not_an_object", "action payload must be a JSON object")
    extra = set(payload) - _ALLOWED_FIELDS
    if extra:
        raise ActionError("unknown_field", f"unknown action fields: {sorted(extra)}")
    if payload.get("schema_version") != ACTION_SCHEMA:
        raise ActionError("bad_schema", f"schema_version must be {ACTION_SCHEMA!r}")
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in _GATE_KINDS:
        raise ActionError("unknown_kind", f"unsupported action kind {kind!r}")
    action_id = payload.get("action_id", "")
    if not isinstance(action_id, str):
        raise ActionError("bad_action_id", "action_id must be a string")

    target = payload.get("target")
    to = payload.get("to")
    if target is not None and kind not in _GROUNDED_KINDS and kind not in _OPTIONAL_TARGET_KINDS:
        raise ActionError("unexpected_target", f"kind {kind!r} accepts no target")
    element: Mapping[str, Any] | None = None
    observed_id = ""
    if target is not None:
        if not isinstance(target, Mapping):
            raise ActionError("bad_target", "target must be an object")
        ttype = target.get("type")
        if ttype == "element":
            element = _element(observation, target)
        elif ttype == "point":
            _point(target, "target")
        else:
            raise ActionError("bad_target", f"unknown target type {ttype!r}")
        observed_id = payload.get("observation_id", "")
        if not isinstance(observed_id, str) or not observed_id:
            raise ActionError("missing_observation_id", "grounded actions must name observation_id")
        if observation is not None and observed_id != _payload_observation_id(observation):
            raise ActionError("stale_observation", "observation_id does not match the current observation")
    elif kind in _GROUNDED_KINDS:
        raise ActionError("missing_target", f"{kind} needs a target")

    if kind == "drag":
        if target is None or not isinstance(target, Mapping) or target.get("type") != "point":
            raise ActionError("bad_target", "drag target must be a start point")
        if to is None:
            raise ActionError("missing_target", "drag needs a destination point 'to'")
        _point(to, "to")
    elif to is not None:
        raise ActionError("unexpected_field", "to is only valid on drag")

    text = payload.get("text", "")
    if not isinstance(text, str):
        raise ActionError("bad_text", "text must be a string")
    if len(text) > MAX_TEXT:
        raise ActionError("text_too_long", f"text exceeds {MAX_TEXT} characters")
    if kind in _TEXT_KINDS and not text.strip():
        raise ActionError("empty_text", "type needs non-empty text")
    if kind not in _TEXT_KINDS and text:
        raise ActionError("unexpected_text", f"kind {kind!r} accepts no text")

    keys_raw = payload.get("keys", [])
    if not isinstance(keys_raw, (list, tuple)) or any(
            not isinstance(k, str) or not k.strip() for k in keys_raw):
        raise ActionError("bad_keys", "keys must be a list of non-empty strings")
    keys = tuple(k.strip() for k in keys_raw)
    if kind in _KEY_KINDS:
        if not keys:
            raise ActionError("missing_keys", f"{kind} needs a non-empty keys list")
        if kind in ("key", "hold", "release") and len(keys) != 1:
            raise ActionError("bad_keys", f"{kind} takes exactly one key")
    elif keys:
        raise ActionError("unexpected_keys", f"kind {kind!r} accepts no keys")

    direction = payload.get("direction", "")
    amount_raw = payload.get("amount", 0)
    if kind == "scroll":
        if direction not in _DIRECTIONS:
            raise ActionError("bad_direction", f"scroll direction must be one of {sorted(_DIRECTIONS)}")
        if isinstance(amount_raw, bool) or not isinstance(amount_raw, int):
            raise ActionError("bad_amount", "scroll amount must be an integer")
        if not 1 <= amount_raw <= MAX_AMOUNT:
            raise ActionError("bad_amount", f"scroll amount must be in 1..{MAX_AMOUNT}")
        amount = amount_raw
    else:
        if direction:
            raise ActionError("unexpected_field", "direction is only valid on scroll")
        if amount_raw not in (0, None):
            raise ActionError("unexpected_field", "amount is only valid on scroll")
        amount = 0

    return ParsedAction(kind=kind, observation_id=str(payload.get("observation_id", "") or ""),
                        action_id=action_id, target=target, to=to, text=text, keys=keys,
                        direction=direction, amount=amount, element=element)


def _pixel(point: tuple[float, float], width: int, height: int) -> str:
    x = min(round(point[0] * width), width - 1)
    y = min(round(point[1] * height), height - 1)
    return f"{max(x, 0)},{max(y, 0)}"


def to_gate_action(parsed: ParsedAction, width: int, height: int,
                   observation: object | None = None) -> Action:
    """Map a validated action to the gate's Action (pixel targets when known)."""
    kind = _GATE_KINDS[parsed.kind]
    target = ""
    label = ""
    if parsed.element is not None:
        bounds = parsed.element.get("bounds")
        if isinstance(bounds, Sequence) and len(bounds) == 4:
            x, y, w, h = (int(v) for v in bounds)
            label = f"{parsed.element.get('role', '')} {parsed.element.get('name', '')}".strip()
            cx = min(max(x + w // 2, 0), max(width - 1, 0))
            cy = min(max(y + h // 2, 0), max(height - 1, 0))
            target = f"{cx},{cy}"
    elif isinstance(parsed.target, Mapping) and parsed.target.get("type") == "point":
        x, y = float(parsed.target["x"]), float(parsed.target["y"])
        if width > 0 and height > 0:
            target = _pixel((x, y), width, height)
        else:
            target = f"{x:.4f},{y:.4f}"
    if parsed.kind == "drag" and isinstance(parsed.to, Mapping):
        end = f"{float(parsed.to['x']):.4f},{float(parsed.to['y']):.4f}"
        if width > 0 and height > 0:
            end = _pixel((float(parsed.to["x"]), float(parsed.to["y"])), width, height)
        target = f"{target},{end}"

    if parsed.kind == "type":
        text = parsed.text
    elif parsed.keys:
        text = " ".join(parsed.keys)
    else:
        text = label
    return Action(kind=kind, text=text, target=target)


def _blocked(reason: str, mode: ActuationMode, parsed: ParsedAction | None = None) -> BoundAction:
    return BoundAction(parsed=parsed, action=None, risk=Risk.DESTRUCTIVE,
                       decision=GateDecision.BLOCK, reason=reason,
                       mode_allowed=False, mode=mode)


def bind_action(payload: object, observation: object | None = None, *,
                mode: ActuationMode = ActuationMode.DRY_RUN,
                guard: DomainGuard | None = None) -> BoundAction:
    """Validate, classify and mode-check one action; fail closed on any error."""
    try:
        parsed = parse_action(payload, observation)
    except ActionError as exc:
        return _blocked(f"fail-closed: {exc.code}: {exc}", mode)
    width, height = _dims(observation)
    gate_action = to_gate_action(parsed, width, height, observation)
    risk, decision, reason = classify(gate_action, guard=guard)
    allowed_mode = decision is GateDecision.BLOCK or mode_allows(mode, gate_action)
    if (not allowed_mode and mode is ActuationMode.BACKGROUND
            and parsed.element is not None):
        allowed_mode = True  # element-targeted actions never move the pointer
    if decision is not GateDecision.BLOCK and not allowed_mode:
        reason = f"mode {mode.value} refuses action kind {gate_action.kind!r}"
        return BoundAction(parsed=parsed, action=gate_action, risk=risk,
                           decision=GateDecision.BLOCK, reason=reason,
                           mode_allowed=False, mode=mode)
    return BoundAction(parsed=parsed, action=gate_action, risk=risk,
                       decision=decision, reason=reason,
                       mode_allowed=allowed_mode and decision is not GateDecision.BLOCK,
                       mode=mode)


def bind_batch(payloads: Sequence[object], observation: object | None = None, *,
               mode: ActuationMode = ActuationMode.DRY_RUN,
               guard: DomainGuard | None = None) -> list[BoundAction]:
    """Validate a whole batch before any step runs; one bad step blocks all."""
    if not isinstance(payloads, (list, tuple)):
        return [_blocked("fail-closed: batch must be a list", mode)]
    if len(payloads) > MAX_BATCH:
        return [_blocked(f"fail-closed: batch exceeds {MAX_BATCH} steps", mode)]
    parsed: list[ParsedAction] = []
    for index, payload in enumerate(payloads):
        try:
            parsed.append(parse_action(payload, observation))
        except ActionError as exc:
            reason = f"fail-closed: batch rejected at step {index}: {exc.code}: {exc}"
            return [_blocked(reason, mode, None) for _ in payloads]
    return [bind_action(payload, observation, mode=mode, guard=guard) for payload in payloads]
