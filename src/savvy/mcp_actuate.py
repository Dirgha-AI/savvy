"""Gated live OS actuation for the Python stdio MCP server (``SAVVY_MODE=live``).

Kinds follow the gate's canonical write spellings: ``click``/``tap``,
``double`` (aliases ``double_click``), ``right_click``, ``type``, ``key``/
``press`` (alias ``hotkey``), ``scroll``. Bare ``move`` is gate-classified READ
and ``double_click``/``hotkey`` fail closed at the gate, so MCP callers reach
live actuation only through ``click``, ``tap``, ``double``, ``right_click``,
``type``, ``key``/``press`` and ``scroll``.

Reached only after ``classify(action)`` allowed the action and a single-use
approval ticket bound to the canonical action hash was consumed. Fail-closed:
an unusable backend, an unresolvable target or an unsupported kind returns an
MCP tool error (``isError=True``) and appends an Ed25519-signed
``mcp.act_failed`` receipt. A successful actuation appends ``mcp.act``; raw
typed text never enters a receipt (only ``text_len`` and ``text_sha256``).
"""
from __future__ import annotations

import hashlib
import math
import os
from typing import Any, Mapping

from . import os_input
from .a11y_live import LiveA11y, platform_name
from .gate import Action
from .mcp_live import (
    MODE_ENV, LiveCaptureError, LiveToolReply, _append_signed_receipt, _compact,
    capture_live_png_bytes, default_state_dir, resolve_mcp_mode,
)

POINTER_KINDS = ("click", "tap", "double", "double_click", "right_click", "move")
KEY_KINDS = ("key", "press", "hotkey")
SUPPORTED_KINDS = POINTER_KINDS + ("type",) + KEY_KINDS + ("scroll",)
A11Y_TIMEOUT_S = 5.0
POST_CAPTURE_TIMEOUT_S = 5.0
_BUTTONS = ("left", "middle", "right")


class _ActuationError(RuntimeError):
    """Typed fail-closed refusal raised before any input is injected."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _number(value: object) -> float | None:
    """Finite float from a tool argument (int/float or raw JSON number token)."""
    if isinstance(value, bool):
        return None
    raw = getattr(value, "raw", value)
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(raw, str):
        try:
            number = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _coord_pair(text: str) -> tuple[float, float] | None:
    """Parse ``"x,y"`` / ``"(x, y)"`` into one finite point."""
    body = text.strip()
    if body.startswith("(") and body.endswith(")"):
        body = body[1:-1]
    parts = [part.strip() for part in body.split(",")]
    if len(parts) != 2:
        return None
    try:
        x, y = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    return (x, y) if math.isfinite(x) and math.isfinite(y) else None


def _a11y_point(name: str, env: Mapping[str, str] | None) -> tuple[float, float] | None:
    """Center of the first live a11y element matching ``name`` (exact, then substring)."""
    wanted = name.strip().casefold()
    if not wanted:
        return None
    try:
        elements = LiveA11y(require_live=False, timeout=A11Y_TIMEOUT_S, env=env).elements()
    except Exception:
        return None
    for exact in (True, False):
        for element in elements:
            label = (element.name or "").strip().casefold()
            bounds = element.bounds
            if not label or not bounds or len(bounds) != 4:
                continue
            if (label == wanted) if exact else (wanted in label):
                bx, by, bw, bh = bounds
                if bw > 0 and bh > 0:
                    return bx + bw / 2.0, by + bh / 2.0
    return None


def resolve_point(action: Action, args: Mapping[str, Any],
                  env: Mapping[str, str] | None = None) -> tuple[float, float, str]:
    """Resolve a pointer target from explicit coordinates or the live a11y tree."""
    target = action.target.strip() if isinstance(action.target, str) else ""
    x, y = _number(args.get("x")), _number(args.get("y"))
    if x is not None and y is not None:
        return x, y, "args"
    pair = _coord_pair(target) if target else None
    if pair is not None:
        return pair[0], pair[1], "target_coords"
    if target:
        point = _a11y_point(target, env)
        if point is not None:
            return point[0], point[1], "a11y"
    raise _ActuationError(
        f"target {target!r} did not resolve to coordinates or a live a11y element",
        code="target_not_found")


def _fail(root, *, label: str, approval_id: str, action_hash: str, action_kind: str,
          code: str, error: str, extra: Mapping[str, Any] | None = None) -> LiveToolReply:
    """Fail closed: signed ``mcp.act_failed`` receipt + MCP ``isError`` reply."""
    tool_name = f"savvy_{label}"
    info: dict[str, Any] = {}
    try:
        info = _append_signed_receipt(root, "mcp.act_failed", {
            "tool_name": tool_name, "mode": "live", "status": "failed",
            "approval_id": approval_id, "action_hash": action_hash,
            "action_kind": action_kind, "code": code, "reason": error[:500]})
    except LiveCaptureError:
        info = {}
    body: dict[str, Any] = {
        "code": code, "error": error, "mode": "live", "status": "failed",
        "tool_name": tool_name, "approval_id": approval_id,
        "action_hash": action_hash, "action_kind": action_kind}
    if extra:
        body.update(extra)
    body.update(info)
    return LiveToolReply(content=[{"type": "text", "text": _compact(body)}], is_error=True)


def executor_refused(label: str, action: Action, approval_id: str, action_hash: str,
                     state_dir, reason: str) -> LiveToolReply:
    """Refuse an approved action when the server is not in live mode."""
    return _fail(default_state_dir(state_dir), label=label, approval_id=approval_id,
                 action_hash=action_hash, action_kind=action.kind,
                 code="executor_unavailable", error=reason)


def approved_action_reply(label: str, action: Action, args: Mapping[str, Any], *,
                          session, approval_id: str, action_hash: str,
                          dry_run_msg: str) -> str | LiveToolReply:
    """Reply for one freshly consumed approval: dry-run text or live actuation."""
    try:
        mode = resolve_mcp_mode(session.mode)
    except LiveCaptureError as exc:
        return executor_refused(label, action, approval_id, action_hash,
                                session.state_dir, str(exc))
    if mode == "dry-run":
        return dry_run_msg + (
            f"; approval accepted: id={approval_id} action_hash={action_hash} "
            "(dry-run executed once; no live actuation in this core)")
    if mode != "live":
        return executor_refused(label, action, approval_id, action_hash,
                                session.state_dir, f"{MODE_ENV}={mode} refuses live actuation")
    return execute_live_action(label, action, args, approval_id, action_hash,
                               state_dir=session.state_dir)


def execute_live_action(label: str, action: Action, args: Mapping[str, Any],
                        approval_id: str, action_hash: str, *,
                        state_dir=None,
                        env: Mapping[str, str] | None = None) -> LiveToolReply:
    """Drive a real OS input adapter for one gate-approved, ticket-bound action."""
    root = default_state_dir(state_dir, env=env)
    kind = action.kind

    def fail(code: str, error: str, extra: Mapping[str, Any] | None = None) -> LiveToolReply:
        return _fail(root, label=label, approval_id=approval_id,
                     action_hash=action_hash, action_kind=kind,
                     code=code, error=error, extra=extra)

    if kind not in SUPPORTED_KINDS:
        return fail("action_unsupported", f"live actuation does not support kind {kind!r}")
    platform = platform_name()
    environ = dict(os.environ) if env is None else dict(env)
    try:
        adapter = os_input.create_os_adapter(platform, env=environ)
    except os_input.OsInputError as exc:
        return fail("executor_unavailable", str(exc))
    except Exception as exc:  # a probe crash is never silent success
        return fail("executor_unavailable", f"{type(exc).__name__}: {exc}")
    backend = adapter.capability.backend
    resolved_via: str | None = None
    point: tuple[float, float] | None = None
    try:
        if kind in POINTER_KINDS or (kind == "type" and action.target.strip()):
            px, py, resolved_via = resolve_point(action, args, env)
            point = (px, py)
        if kind == "move":
            adapter.move(point[0], point[1])
        elif kind in POINTER_KINDS:
            if kind in ("double", "double_click"):
                adapter.click(point[0], point[1], button="left")
                adapter.click(point[0], point[1], button="left")
            else:
                button = args.get("button") if kind in ("click", "tap") else None
                if kind == "right_click":
                    button = "right"
                elif button not in _BUTTONS:
                    button = "left"
                adapter.click(point[0], point[1], button=button)
        elif kind == "type":
            if point is not None:
                adapter.click(point[0], point[1], button="left")
            adapter.type_text(action.text)
        elif kind in KEY_KINDS:
            adapter.key(action.text or action.target)
        elif kind == "scroll":
            adapter.scroll(int(_number(args.get("dx")) or 0),
                           int(_number(args.get("dy")) or 0))
    except _ActuationError as exc:
        return fail(exc.code, str(exc))
    except os_input.OsInputError as exc:
        return fail("actuation_failed", str(exc),
                    {"backend": backend, "resolved_via": resolved_via})
    except Exception as exc:
        return fail("actuation_failed", f"{type(exc).__name__}: {exc}",
                    {"backend": backend, "resolved_via": resolved_via})
    payload: dict[str, Any] = {
        "tool_name": f"savvy_{label}", "mode": "live", "status": "executed",
        "approval_id": approval_id, "action_hash": action_hash,
        "action_kind": kind, "platform": platform, "backend": backend,
        "resolved_via": resolved_via}
    if point is not None:
        payload["point"] = [int(round(point[0])), int(round(point[1]))]
    if kind == "type":
        payload["text_len"] = len(action.text)
        payload["text_sha256"] = hashlib.sha256(action.text.encode("utf-8")).hexdigest()
    try:
        _, meta = capture_live_png_bytes(timeout=POST_CAPTURE_TIMEOUT_S)
        payload["post_capture_sha256"] = meta["artifact_sha256"]
    except Exception:
        pass
    try:
        info = _append_signed_receipt(root, "mcp.act", payload)
    except LiveCaptureError as exc:
        return fail("receipt_unavailable", str(exc))
    return LiveToolReply(
        content=[{"type": "text", "text": _compact({**payload, **info})}], is_error=False)
