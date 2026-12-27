"""On-screen target overlay HUD for write/spend/destructive steps.

Before a write, spend or destructive action executes, the loop asks the live
page to draw an amber target overlay: a circle around the planned click
target (or the field about to be typed into) plus a crisp amber
``CONFIRM / STOP (Esc×2)`` banner. The overlay is drawn by ``apps/probe.js``
from the spec posted to ``POST /api/<app>/overlay``; the runner holds it for
``dwell_s`` (capturing one screenshot as evidence), polls the stop flag (two
Escape presses in the page or ``POST /api/<app>/overlay/stop``) and hides it
before the action executes. No streaming infrastructure: one loopback JSON
spec per gated step.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path

DESTRUCTIVE_WORDS = (
    "delete", "remove", "archive", "reset", "discard", "send", "save", "move",
    "rename", "share", "unshare", "create", "submit", "confirm", "apply",
    "clear", "sign out", "log out", "pay", "buy", "purchase", "order",
    "transfer", "publish", "deploy",
)
_DESTRUCTIVE_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in DESTRUCTIVE_WORDS) + r")\b")


def classify_action_risk(parsed, hit: dict | None = None) -> str:
    """Return ``read``, ``write`` or ``destructive`` for one parsed action.

    ``type`` and ``key`` are writes. A click is destructive when it lands on a
    button whose label names a destructive verb (whole word), a write when it
    lands on any other button, and a read when it lands on a row, nav item,
    text field or empty space (selection / navigation / focus).
    """
    action = getattr(parsed, "action", "")
    if action in ("type", "key"):
        return "write"
    if action == "click":
        if hit and hit.get("kind") == "button":
            label = str(hit.get("text") or "").lower()
            if _DESTRUCTIVE_RE.search(label):
                return "destructive"
            return "write"
        return "read"
    return "read"


def action_label(parsed, hit: dict | None = None) -> str:
    action = getattr(parsed, "action", "")
    if action == "click":
        if hit and hit.get("text"):
            return f'click "{str(hit["text"])[:40]}"'
        return f"click ({int(round(parsed.x or 0))}, {int(round(parsed.y or 0))})"
    if action == "type":
        return f'type "{str(parsed.text or "")[:40]}"'
    if action == "key":
        return f"key {parsed.key}"
    return action or "action"


@dataclass
class HudResult:
    shown: bool = False
    confirmed: bool = False
    stopped: bool = False
    dwell_ms: float = 0.0
    screenshot_sha256: str = ""
    spec: dict | None = None


class OverlayHud:
    """Show -> dwell -> (stop check) -> hide around one gated action."""

    def __init__(self, server_url: str, http_json, dwell_s: float = 0.4,
                 screenshot_fn=None, enabled: bool = True):
        self.server_url = server_url.rstrip("/")
        self.http_json = http_json
        self.dwell_s = float(dwell_s)
        self.screenshot_fn = screenshot_fn
        self.enabled = bool(enabled)

    def target_point(self, parsed, hit=None, target_rect=None) -> tuple[float, float] | None:
        action = getattr(parsed, "action", "")
        if action == "click" and parsed.x is not None and parsed.y is not None:
            return float(parsed.x), float(parsed.y)
        if action == "key":
            return None
        rect = target_rect or (hit.get("rect") if hit else None)
        if rect and len(rect) == 4:
            return round(float(rect[0]) + float(rect[2]) / 2.0, 2), round(float(rect[1]) + float(rect[3]) / 2.0, 2)
        return None

    def build_spec(self, parsed, hit, risk: str, step: int, task_id: str,
                   target_rect=None) -> dict:
        point = self.target_point(parsed, hit, target_rect)
        return {
            "visible": True,
            "x": point[0] if point else None,
            "y": point[1] if point else None,
            "risk": risk,
            "label": action_label(parsed, hit),
            "step": step,
            "task": task_id,
            "title": "CONFIRM / STOP (Esc×2)",
        }

    def confirm(self, app: str, parsed, hit, risk: str, step: int, task_id: str,
                target_rect=None, save_path: Path | None = None) -> HudResult:
        if not self.enabled or risk not in ("write", "destructive"):
            return HudResult(shown=False, confirmed=True)
        spec = self.build_spec(parsed, hit, risk, step, task_id, target_rect)
        self.http_json(f"{self.server_url}/api/{app}/overlay", spec)
        t0 = time.time()
        shot_sha = ""
        stopped = False
        shot_taken = False

        def poll_stop() -> bool:
            try:
                status = self.http_json(f"{self.server_url}/api/{app}/overlay")
                return bool(isinstance(status, dict) and status.get("stopped"))
            except Exception:  # noqa: BLE001
                return False

        shot_at = min(0.15, self.dwell_s * 0.4) if self.dwell_s >= 0.15 else self.dwell_s
        if poll_stop():
            stopped = True
        while not stopped:
            elapsed = time.time() - t0
            if (save_path is not None and not shot_taken and self.screenshot_fn is not None
                    and elapsed >= shot_at):
                try:
                    shot = self.screenshot_fn()
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    save_path.write_bytes(shot)
                    shot_sha = hashlib.sha256(shot).hexdigest()
                except Exception:  # noqa: BLE001 - evidence capture must not abort the step
                    pass
                shot_taken = True
            if elapsed >= self.dwell_s:
                break
            if poll_stop():
                stopped = True
                break
            time.sleep(min(0.05, max(0.0, self.dwell_s - elapsed)))
        self.http_json(f"{self.server_url}/api/{app}/overlay", {"visible": False})
        time.sleep(0.08)
        if not stopped and poll_stop():
            stopped = True
        return HudResult(shown=True, confirmed=not stopped, stopped=stopped,
                         dwell_ms=round((time.time() - t0) * 1000, 1),
                         screenshot_sha256=shot_sha, spec=spec)
