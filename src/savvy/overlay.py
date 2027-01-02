"""Local loopback overlay/HUD: session status, step, highlight, approval prompt.

Stdlib-only. The HUD is a small HTML/canvas page served on loopback only
(``127.0.0.1`` / ``::1`` / ``localhost``); non-loopback bind hosts are
rejected before a socket is opened. It shows the session status, the current
step, an action-highlight rectangle for the target bounds, and an approval
prompt with Approve/Deny buttons, ARIA roles/labels, keyboard shortcuts,
focus handling and reduced-motion support.

Approval state lives in a small pluggable store (:class:`ApprovalStore`,
in-memory default). Every approve/deny decision is recorded in the hash-chained
receipt log with a timestamp, step and decision when a :class:`ReceiptLog` is
supplied.

Screenshot exclusion: an :class:`OverlayWindow` marks the overlay bounds as
excluded from capture. Pass ``hud.excluded_windows()`` to
``Observer(exclude_windows=...)`` and the observation layer masks those pixels,
skips their diff blocks, drops elements inside them and records the excluded
window ids/regions in the observation metadata.
"""
from __future__ import annotations

import html
import ipaddress
import json
import secrets
import threading
import time
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Protocol
from urllib.parse import urlsplit

from .approval import APPROVAL_SOURCES
from .perception import Rect
from .receipts import ReceiptLog

LOOPBACK_HOST = "127.0.0.1"
MAX_REQUEST_BYTES = 64 * 1024
APPROVAL_CHOICES = ("approve", "deny")
OVERLAY_RECEIPT_KIND = "overlay.approval"
VERDICTS = ("ALLOW", "REQUIRE_APPROVAL", "DENY")
MAX_APPROVAL_TIMEOUT_S = 600.0


def as_rect(value) -> Rect:
    """Normalize a Rect, (x, y, w, h) sequence or dict into a Rect."""
    if isinstance(value, Rect):
        return value
    if isinstance(value, dict):
        try:
            value = (value["x"], value["y"], value["w"], value["h"])
        except KeyError as exc:
            raise TypeError(f"rectangle dict missing {exc.args[0]!r}") from exc
    if isinstance(value, (list, tuple)) and len(value) == 4:
        return Rect(*(int(v) for v in value))
    raise TypeError(f"rectangle must be Rect or (x, y, w, h), got {value!r}")


def _rect_dict(rect: Rect | None) -> dict | None:
    if rect is None:
        return None
    return {"x": rect.x, "y": rect.y, "w": rect.w, "h": rect.h}


@dataclass(frozen=True)
class OverlayWindow:
    """The overlay surface, marked as excluded from agent capture by default."""

    window_id: str = "savvy-overlay"
    bounds: Rect = Rect(0, 0, 360, 120)
    screen: int = 1
    visible: bool = True
    excluded_from_capture: bool = True

    def __post_init__(self) -> None:
        if not self.window_id:
            raise ValueError("window_id must be non-empty")
        if not isinstance(self.bounds, Rect):
            object.__setattr__(self, "bounds", as_rect(self.bounds))

    def exclusion_rects(self) -> tuple[Rect, ...]:
        if not (self.visible and self.excluded_from_capture):
            return ()
        return (self.bounds,)

    def to_dict(self) -> dict:
        return {
            "window_id": self.window_id,
            "bounds": _rect_dict(self.bounds),
            "screen": self.screen,
            "visible": self.visible,
            "excluded_from_capture": self.excluded_from_capture,
        }


@dataclass(frozen=True)
class PendingApproval:
    """One action waiting for a human approve/deny answer."""

    approval_id: str
    step: int | str
    label: str = ""
    action_hash: str = ""
    risk: str = ""
    created_at: float = 0.0
    verdict: str = ""
    expires_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "approval_id": self.approval_id,
            "step": self.step,
            "label": self.label,
            "action_hash": self.action_hash,
            "risk": self.risk,
            "created_at": self.created_at,
            "verdict": self.verdict,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class ApprovalDecision:
    """Resolved approval outcome: timestamped and audit-ready."""

    approval_id: str
    step: int | str
    decision: str  # "approve" | "deny" (effective decision)
    granted: bool
    source: str
    timestamp: float
    reason: str = ""
    label: str = ""
    action_hash: str = ""
    receipt_hash: str = ""

    def to_dict(self) -> dict:
        return {
            "approval_id": self.approval_id,
            "step": self.step,
            "decision": self.decision,
            "granted": self.granted,
            "source": self.source,
            "timestamp": self.timestamp,
            "reason": self.reason,
            "label": self.label,
            "action_hash": self.action_hash,
            "receipt_hash": self.receipt_hash,
        }


class ApprovalStore(Protocol):
    """Pluggable pending-approval state store."""

    def put(self, pending: PendingApproval) -> None: ...

    def get(self, approval_id: str) -> PendingApproval | None: ...

    def pending(self) -> tuple[PendingApproval, ...]: ...

    def resolve(
        self,
        approval_id: str,
        decision: str,
        *,
        source: str = "human",
        timestamp: float | None = None,
    ) -> ApprovalDecision | None: ...

    def decisions(self) -> tuple[ApprovalDecision, ...]: ...


class InMemoryApprovalStore:
    """Small thread-safe in-memory store for pending approvals and decisions.

    Only a ``human`` source can grant; injected/default/timeout input resolves
    to a deny and is still recorded so the audit trail shows the attempt.
    """

    def __init__(self, now: Callable[[], float] | None = None) -> None:
        self._now = now or time.time
        self._lock = threading.Lock()
        self._pending: dict[str, PendingApproval] = {}
        self._decisions: list[ApprovalDecision] = []

    def put(self, pending: PendingApproval) -> None:
        if not isinstance(pending, PendingApproval):
            raise TypeError("pending must be a PendingApproval")
        with self._lock:
            if pending.approval_id in self._pending or any(
                item.approval_id == pending.approval_id for item in self._decisions
            ):
                raise ValueError(f"approval id already used: {pending.approval_id!r}")
            self._pending[pending.approval_id] = pending

    def get(self, approval_id: str) -> PendingApproval | None:
        with self._lock:
            return self._pending.get(approval_id)

    def pending(self) -> tuple[PendingApproval, ...]:
        with self._lock:
            return tuple(self._pending.values())

    def decisions(self) -> tuple[ApprovalDecision, ...]:
        with self._lock:
            return tuple(self._decisions)

    def resolve(
        self,
        approval_id: str,
        decision: str,
        *,
        source: str = "human",
        timestamp: float | None = None,
    ) -> ApprovalDecision | None:
        if decision not in APPROVAL_CHOICES:
            raise ValueError(f"unknown approval decision {decision!r}")
        if source not in APPROVAL_SOURCES:
            raise ValueError(f"unknown approval source {source!r}")
        with self._lock:
            pending = self._pending.pop(approval_id, None)
            if pending is None:
                return None
            ts = self._now() if timestamp is None else float(timestamp)
            if pending.expires_at > 0 and ts >= pending.expires_at:
                effective, granted, source = "deny", False, "timeout"
                reason = "approval window expired"
            elif source == "injected":
                effective, granted = "deny", False
                reason = "injected input cannot approve"
            elif source != "human":
                effective, granted = "deny", False
                reason = f"{source} input cannot approve"
            elif decision == "approve":
                effective, granted = "approve", True
                reason = "approved"
            else:
                effective, granted = "deny", False
                reason = "denied"
            result = ApprovalDecision(
                approval_id=pending.approval_id,
                step=pending.step,
                decision=effective,
                granted=granted,
                source=source,
                timestamp=ts,
                reason=reason,
                label=pending.label,
                action_hash=pending.action_hash,
            )
            self._decisions.append(result)
            return result


class OverlayHud:
    """HUD state plus loopback HTML server and receipt-backed approval flow."""

    def __init__(
        self,
        *,
        receipts: ReceiptLog | None = None,
        store: ApprovalStore | None = None,
        now: Callable[[], float] | None = None,
        window: OverlayWindow | None = None,
        window_id: str = "savvy-overlay",
        window_bounds: Rect | tuple[int, int, int, int] = (0, 0, 360, 120),
        reduced_motion: bool = False,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.receipts = receipts
        self._now = now or time.time
        self._sleep = sleep or time.sleep
        self.store: ApprovalStore = store if store is not None else InMemoryApprovalStore(now=self._now)
        self.window = window if window is not None else OverlayWindow(
            window_id=window_id, bounds=as_rect(window_bounds)
        )
        if not isinstance(self.window, OverlayWindow):
            raise TypeError("window must be an OverlayWindow")
        self._lock = threading.Lock()
        self._session_status = "idle"
        self._step: int | str = 0
        self._step_label = ""
        self._highlight: Rect | None = None
        self._highlight_label = ""
        self._last_decision: ApprovalDecision | None = None
        self._decisions: dict[str, ApprovalDecision] = {}
        self._verdict: dict | None = None
        self._reduced_motion = bool(reduced_motion)

    # -- capture exclusion --------------------------------------------------

    def exclusion_rects(self) -> tuple[Rect, ...]:
        """Bounds to exclude from agent screenshots/observation."""
        return self.window.exclusion_rects()

    def excluded_windows(self) -> tuple[OverlayWindow, ...]:
        """Window objects to pass to ``Observer(exclude_windows=...)``."""
        return (self.window,) if self.window.exclusion_rects() else ()

    # -- state updates ------------------------------------------------------

    def set_status(self, status: str) -> None:
        if not isinstance(status, str) or not status.strip():
            raise ValueError("status must be a non-empty string")
        with self._lock:
            self._session_status = status.strip()

    def set_step(self, step: int | str, label: str = "") -> None:
        with self._lock:
            self._step = step
            self._step_label = str(label or "")
            self._highlight = None
            self._highlight_label = ""

    def set_highlight(
        self, bounds: Rect | tuple[int, int, int, int] | dict | None, label: str = ""
    ) -> None:
        with self._lock:
            self._highlight = None if bounds is None else as_rect(bounds)
            self._highlight_label = str(label or "")

    def set_reduced_motion(self, enabled: bool) -> None:
        with self._lock:
            self._reduced_motion = bool(enabled)

    def set_verdict(self, verdict: str, action: str = "") -> None:
        """Render a policy verdict (ALLOW / REQUIRE_APPROVAL / DENY) on the HUD."""
        name = str(verdict or "").strip().upper()
        if name not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
        with self._lock:
            self._verdict = {
                "verdict": name,
                "action": str(action or ""),
                "set_at": float(self._now()),
            }

    # -- approvals ----------------------------------------------------------

    def request_approval(
        self,
        step: int | str,
        label: str = "",
        *,
        approval_id: str | None = None,
        action_hash: str = "",
        risk: str = "",
        verdict: str = "REQUIRE_APPROVAL",
        timeout_s: float | None = None,
        now: float | None = None,
    ) -> PendingApproval:
        name = str(verdict or "").strip().upper()
        if name not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
        ts = float(self._now()) if now is None else float(now)
        expires_at = 0.0
        if timeout_s is not None:
            if not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= MAX_APPROVAL_TIMEOUT_S:
                raise ValueError(
                    f"approval timeout must be in (0, {int(MAX_APPROVAL_TIMEOUT_S)}] seconds"
                )
            expires_at = ts + float(timeout_s)
        pending = PendingApproval(
            approval_id=approval_id or secrets.token_hex(8),
            step=step,
            label=str(label or ""),
            action_hash=str(action_hash or ""),
            risk=str(risk or ""),
            created_at=ts,
            verdict=name,
            expires_at=expires_at,
        )
        self.store.put(pending)
        with self._lock:
            self._verdict = {"verdict": name, "action": str(label or ""), "set_at": ts}
        return pending

    def expire_pending(self, now: float | None = None) -> tuple[ApprovalDecision, ...]:
        """Resolve every approval whose window has elapsed as a timeout deny."""
        ts = float(self._now()) if now is None else float(now)
        expired = []
        for pending in self.store.pending():
            if pending.expires_at > 0 and ts >= pending.expires_at:
                resolved = self.decide(pending.approval_id, "deny", source="timeout", timestamp=ts)
                if resolved is not None:
                    expired.append(resolved)
        return tuple(expired)

    def pending_approvals(self) -> tuple[PendingApproval, ...]:
        return self.store.pending()

    def current_approval(self) -> PendingApproval | None:
        pending = self.store.pending()
        return pending[-1] if pending else None

    def decide(
        self,
        approval_id: str,
        decision: str,
        source: str = "human",
        timestamp: float | None = None,
    ) -> ApprovalDecision | None:
        """Resolve a pending approval and append an ``overlay.approval`` receipt."""
        ts = float(self._now()) if timestamp is None else float(timestamp)
        pending = self.store.get(approval_id)
        if pending is not None and pending.expires_at > 0 and ts >= pending.expires_at:
            decision, source = "deny", "timeout"
        resolved = self.store.resolve(
            approval_id, decision, source=source, timestamp=ts
        )
        if resolved is not None and pending is not None and pending.expires_at > 0 \
                and ts >= pending.expires_at and resolved.reason != "approval window expired":
            resolved = ApprovalDecision(
                approval_id=resolved.approval_id, step=resolved.step,
                decision="deny", granted=False, source="timeout",
                timestamp=resolved.timestamp, reason="approval window expired",
                label=resolved.label, action_hash=resolved.action_hash,
            )
        if resolved is None:
            return None
        with self._lock:
            if self.receipts is not None:
                payload = {
                    "approval_id": resolved.approval_id,
                    "step": resolved.step,
                    "decision": resolved.decision,
                    "granted": resolved.granted,
                    "source": resolved.source,
                    "timestamp": resolved.timestamp,
                    "reason": resolved.reason,
                }
                if resolved.action_hash:
                    payload["action_hash"] = resolved.action_hash
                record = self.receipts.append(OVERLAY_RECEIPT_KIND, payload)
                if isinstance(record, dict) and record.get("hash"):
                    resolved = replace(resolved, receipt_hash=str(record["hash"]))
            self._last_decision = resolved
            self._decisions[resolved.approval_id] = resolved
            remaining = self.store.pending()
            if remaining:
                current = remaining[-1]
                self._verdict = {
                    "verdict": "REQUIRE_APPROVAL",
                    "action": current.label,
                    "set_at": ts,
                }
            else:
                action = (pending.label if pending is not None else "") or resolved.label
                self._verdict = {
                    "verdict": "ALLOW" if resolved.granted else "DENY",
                    "action": action,
                    "set_at": ts,
                }
        return resolved

    def _decision_for(
        self, approval_id: str, exclude: frozenset[int] = frozenset()
    ) -> ApprovalDecision | None:
        with self._lock:
            recorded = self._decisions.get(approval_id)
        if recorded is not None and id(recorded) not in exclude:
            return recorded
        for decision in reversed(self.store.decisions()):
            if decision.approval_id == approval_id and id(decision) not in exclude:
                return decision
        return None

    def wait_for_decision(
        self,
        approval_id: str,
        *,
        timeout_s: float | None = None,
        poll_s: float = 0.02,
        interrupt: threading.Event | None = None,
    ) -> ApprovalDecision | None:
        """Block until an approval is answered or its window elapses.

        A window that runs out resolves as a fail-closed timeout deny (never a
        grant) and appends the same ``overlay.approval`` receipt a human answer
        would. Decisions already recorded before the wait are ignored, so a
        reused approval id cannot return an earlier grant. Returns ``None``
        for an unknown approval id, and for an interrupt (``interrupt`` set
        while waiting): an interrupt exits the wait without consuming the
        pending approval and without granting it.
        """
        pending = self.store.get(approval_id)
        if pending is None:
            return self._decision_for(approval_id)
        prior = {id(d) for d in self.store.decisions() if d.approval_id == approval_id}
        with self._lock:
            recorded = self._decisions.get(approval_id)
        if recorded is not None:
            prior.add(id(recorded))
        prior_ids = frozenset(prior)
        start = float(self._now())
        limit = None if timeout_s is None else float(timeout_s)
        while True:
            decision = self._decision_for(approval_id, prior_ids)
            if decision is not None:
                return decision
            if interrupt is not None and interrupt.is_set():
                return None
            now = float(self._now())
            wait_left = None
            if limit is not None:
                wait_left = limit - (now - start)
            if pending.expires_at > 0:
                window_left = pending.expires_at - now
                wait_left = window_left if wait_left is None else min(wait_left, window_left)
            if wait_left is not None and wait_left <= 0:
                resolved = self.decide(approval_id, "deny", source="timeout", timestamp=now)
                if resolved is not None:
                    return resolved
                return self._decision_for(approval_id, prior_ids)
            self._sleep(poll_s if wait_left is None else min(poll_s, wait_left))

    def approve(self, approval_id: str, source: str = "human",
                timestamp: float | None = None) -> ApprovalDecision | None:
        return self.decide(approval_id, "approve", source=source, timestamp=timestamp)

    def deny(self, approval_id: str, source: str = "human",
             timestamp: float | None = None) -> ApprovalDecision | None:
        return self.decide(approval_id, "deny", source=source, timestamp=timestamp)

    # -- rendering ----------------------------------------------------------

    def state_dict(self) -> dict:
        with self._lock:
            pending = self.current_approval()
            return {
                "session_status": self._session_status,
                "step": self._step,
                "step_label": self._step_label,
                "highlight": (
                    {**_rect_dict(self._highlight), "label": self._highlight_label}
                    if self._highlight is not None else None
                ),
                "approval": pending.to_dict() if pending is not None else None,
                "verdict": self._verdict,
                "pending_count": len(self.pending_approvals()),
                "last_decision": (
                    self._last_decision.to_dict()
                    if self._last_decision is not None else None
                ),
                "reduced_motion": self._reduced_motion,
                "overlay_window": self.window.to_dict(),
            }

    def render_html(self) -> str:
        return render_overlay_html(self.state_dict())

    def serve(self, host: str = LOOPBACK_HOST, port: int = 0) -> "OverlayServer":
        return OverlayServer(self, host=host, port=port).start()


def _step_text(state: dict) -> str:
    step = state.get("step", 0)
    label = str(state.get("step_label") or "").strip()
    return f"Step {step}: {label}" if label else f"Step {step}"


def _highlight_text(state: dict) -> str:
    highlight = state.get("highlight")
    if not isinstance(highlight, dict):
        return "No action highlight"
    text = (
        f"Target bounds {highlight.get('x', 0)},{highlight.get('y', 0)} "
        f"{highlight.get('w', 0)}x{highlight.get('h', 0)}"
    )
    label = str(highlight.get("label") or "").strip()
    return f"{text}: {label}" if label else text


def _verdict_text(state: dict) -> str:
    verdict = state.get("verdict")
    if not isinstance(verdict, dict) or not verdict.get("verdict"):
        return "No verdict"
    action = str(verdict.get("action") or "").strip()
    name = str(verdict.get("verdict"))
    return f"{name}: {action}" if action else name


def _approval_detail(state: dict) -> str:
    approval = state.get("approval")
    if not isinstance(approval, dict):
        return "No pending approval"
    label = str(approval.get("label") or "").strip()
    text = label or f"Step {approval.get('step', '')} requires approval"
    expires_at = approval.get("expires_at")
    if isinstance(expires_at, (int, float)) and expires_at > 0:
        text = f"{text} (expires at {float(expires_at):.0f})"
    return text


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Savvy HUD</title>
<style>
  :root {
    color-scheme: dark;
    --bg: rgba(15, 23, 42, 0.92);
    --fg: #f8fafc;
    --muted: #cbd5e1;
    --accent: #5b8cff;
    --warn: #ff9f1c;
    --deny: #ef4444;
    --approve: #22c55e;
  }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: transparent;
    color: var(--fg);
    font: 14px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  #highlight-canvas {
    position: fixed;
    inset: 0;
    width: 100vw;
    height: 100vh;
    pointer-events: none;
    z-index: 1;
  }
  #hud {
    position: fixed;
    top: 16px;
    left: 16px;
    z-index: 2;
    max-width: min(420px, calc(100vw - 32px));
    padding: 14px 16px;
    border: 1px solid rgba(248, 250, 252, 0.18);
    border-radius: 12px;
    background: var(--bg);
    box-shadow: 0 12px 32px rgba(2, 6, 23, 0.35);
  }
  #hud h1 {
    margin: 0 0 6px;
    font-size: 13px;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--muted);
  }
  #status p { margin: 2px 0; }
  #session-status { font-weight: 600; }
  #current-step { color: var(--muted); }
  #approval-prompt {
    margin-top: 12px;
    padding-top: 12px;
    border-top: 1px solid rgba(248, 250, 252, 0.16);
  }
  #approval-prompt[hidden] { display: none; }
  #approval-prompt h2 {
    margin: 0 0 4px;
    font-size: 15px;
    color: var(--warn);
  }
  #approval-detail { margin: 0 0 10px; color: var(--fg); }
  .actions { display: flex; gap: 8px; }
  button {
    font: inherit;
    font-weight: 600;
    color: var(--fg);
    border-radius: 8px;
    padding: 8px 12px;
    cursor: pointer;
    border: 1px solid rgba(248, 250, 252, 0.24);
    background: rgba(248, 250, 252, 0.08);
  }
  #approve-btn { border-color: var(--approve); }
  #deny-btn { border-color: var(--deny); }
  button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  kbd {
    font: 11px ui-monospace, SFMono-Regular, Menlo, monospace;
    padding: 1px 4px;
    border-radius: 4px;
    border: 1px solid rgba(248, 250, 252, 0.3);
  }
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation: none !important;
      transition: none !important;
      scroll-behavior: auto !important;
    }
  }
  .reduced-motion *, .reduced-motion *::before, .reduced-motion *::after {
    animation: none !important;
    transition: none !important;
  }
</style>
</head>
<body>
<canvas id="highlight-canvas" aria-hidden="true"></canvas>
<main id="hud" role="region" aria-label="Savvy HUD" data-reduced-motion="__REDUCED_ATTR__">
  <h1>Savvy HUD</h1>
  <section id="status" role="status" aria-live="polite" aria-atomic="true">
    <p id="session-status">__SESSION_STATUS__</p>
    <p id="current-step">__STEP_TEXT__</p>
  </section>
  <p id="policy-verdict" role="status">__VERDICT_TEXT__</p>
  <span id="highlight-description" class="sr-only">__HIGHLIGHT_TEXT__</span>
  <div id="approval-prompt" role="dialog" aria-modal="true"
       aria-labelledby="approval-title" aria-describedby="approval-detail"
       tabindex="-1"__APPROVAL_HIDDEN__>
    <h2 id="approval-title">Approval required</h2>
    <p id="approval-detail">__APPROVAL_DETAIL__</p>
    <div class="actions">
      <button type="button" id="approve-btn" tabindex="0" accesskey="a"
              aria-label="Approve action (keyboard shortcut A)"
              aria-keyshortcuts="A" data-decision="approve">Approve <kbd>A</kbd></button>
      <button type="button" id="deny-btn" tabindex="0" accesskey="d"
              aria-label="Deny action (keyboard shortcut D or Escape)"
              aria-keyshortcuts="D Escape" data-decision="deny">Deny <kbd>D</kbd></button>
    </div>
  </div>
</main>
<script type="application/json" id="hud-state">__STATE_JSON__</script>
<script>
(function () {
  'use strict';

  var STATE = JSON.parse(document.getElementById('hud-state').textContent);
  var canvas = document.getElementById('highlight-canvas');
  var ctx = canvas.getContext ? canvas.getContext('2d') : null;
  var sessionStatus = document.getElementById('session-status');
  var stepEl = document.getElementById('current-step');
  var verdictEl = document.getElementById('policy-verdict');
  var highlightDescription = document.getElementById('highlight-description');
  var prompt = document.getElementById('approval-prompt');
  var detail = document.getElementById('approval-detail');
  var approveBtn = document.getElementById('approve-btn');
  var denyBtn = document.getElementById('deny-btn');
  var lastApprovalId = null;
  var rafId = null;

  function mediaReducedMotion() {
    return !!(window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function prefersReducedMotion() {
    return !!(STATE && STATE.reduced_motion) || mediaReducedMotion();
  }

  function stepText(state) {
    var label = String(state.step_label || '').trim();
    var step = state.step === undefined || state.step === null ? 0 : state.step;
    return label ? ('Step ' + step + ': ' + label) : ('Step ' + step);
  }

  function highlightText(state) {
    var h = state.highlight;
    if (!h || typeof h !== 'object') return 'No action highlight';
    var text = 'Target bounds ' + h.x + ',' + h.y + ' ' + h.w + 'x' + h.h;
    return h.label ? (text + ': ' + h.label) : text;
  }

  function verdictText(state) {
    var v = state.verdict;
    if (!v || typeof v !== 'object' || !v.verdict) return 'No verdict';
    var action = String(v.action || '').trim();
    return action ? (String(v.verdict) + ': ' + action) : String(v.verdict);
  }

  function approvalDetail(state) {
    var a = state.approval;
    if (!a || typeof a !== 'object') return 'No pending approval';
    var label = String(a.label || '').trim();
    var text = label || ('Step ' + a.step + ' requires approval');
    var expiresAt = Number(a.expires_at || 0);
    return expiresAt > 0 ? (text + ' (expires at ' + Math.round(expiresAt) + ')') : text;
  }

  function drawHighlight(rect, phase) {
    if (!ctx) return;
    var w = Math.max(1, window.innerWidth || 1);
    var h = Math.max(1, window.innerHeight || 1);
    ctx.clearRect(0, 0, w, h);
    if (!rect) return;
    var pad = 4;
    var x = Number(rect.x) - pad;
    var y = Number(rect.y) - pad;
    var rw = Number(rect.w) + pad * 2;
    var rh = Number(rect.h) + pad * 2;
    var alpha = prefersReducedMotion() ? 1 : (0.65 + 0.35 * Math.sin(phase));
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.fillStyle = 'rgba(255, 213, 74, 0.28)';
    ctx.strokeStyle = '#ff9f1c';
    ctx.lineWidth = 2;
    ctx.fillRect(x, y, rw, rh);
    ctx.strokeRect(x, y, rw, rh);
    ctx.restore();
  }

  function animationFrame(ts) {
    rafId = null;
    if (!STATE.highlight || prefersReducedMotion()) {
      drawHighlight(STATE.highlight, 0);
      return;
    }
    drawHighlight(STATE.highlight, ts / 300);
    rafId = window.requestAnimationFrame(animationFrame);
  }

  function scheduleDraw() {
    if (rafId != null) {
      window.cancelAnimationFrame(rafId);
      rafId = null;
    }
    if (!STATE.highlight || prefersReducedMotion()) {
      drawHighlight(STATE.highlight, 0);
      return;
    }
    rafId = window.requestAnimationFrame(animationFrame);
  }

  function resizeCanvas() {
    var dpr = Math.max(1, window.devicePixelRatio || 1);
    var w = Math.max(1, window.innerWidth || 1);
    var h = Math.max(1, window.innerHeight || 1);
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    if (ctx && ctx.setTransform) ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    scheduleDraw();
  }

  function applyState(next) {
    if (!next || typeof next !== 'object') return;
    STATE = next;
    document.documentElement.classList.toggle(
      'reduced-motion', prefersReducedMotion());
    var root = document.getElementById('hud');
    if (root) root.setAttribute(
      'data-reduced-motion', prefersReducedMotion() ? 'true' : 'false');
    if (sessionStatus) sessionStatus.textContent = String(next.session_status || 'idle');
    if (stepEl) stepEl.textContent = stepText(next);
    if (verdictEl) verdictEl.textContent = verdictText(next);
    if (highlightDescription) highlightDescription.textContent = highlightText(next);

    var pending = !!(next.approval && typeof next.approval === 'object');
    if (prompt) prompt.hidden = !pending;
    if (pending) {
      if (detail) detail.textContent = approvalDetail(next);
      var id = String(next.approval.approval_id || '');
      if (id !== lastApprovalId) {
        lastApprovalId = id;
        // Safe default: focus Deny when a new prompt appears.
        denyBtn.focus();
      }
    } else {
      lastApprovalId = null;
      if (document.activeElement === approveBtn || document.activeElement === denyBtn) {
        if (document.activeElement.blur) document.activeElement.blur();
      }
    }
    scheduleDraw();
  }

  function decide(choice) {
    if (!STATE || !STATE.approval) return;
    var approvalId = String(STATE.approval.approval_id || '');
    if (!approvalId) return;
    fetch('/decision', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        approval_id: approvalId,
        decision: choice,
        source: 'human'
      })
    }).then(function (res) {
      return res.json().then(function (body) {
        return { ok: res.ok, body: body };
      });
    }).then(function (result) {
      if (result.ok && result.body && result.body.state) {
        applyState(result.body.state);
      } else {
        refresh();
      }
    }).catch(function () {});
  }

  function refresh() {
    fetch('/state', { cache: 'no-store' })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (next) { if (next) applyState(next); })
      .catch(function () {});
  }

  function trapFocus(event) {
    var focusables = [approveBtn, denyBtn];
    var index = focusables.indexOf(document.activeElement);
    var next = event.shiftKey
      ? (index <= 0 ? focusables.length - 1 : index - 1)
      : (index === -1 || index === focusables.length - 1 ? 0 : index + 1);
    event.preventDefault();
    focusables[next].focus();
  }

  approveBtn.addEventListener('click', function () { decide('approve'); });
  denyBtn.addEventListener('click', function () { decide('deny'); });

  document.addEventListener('keydown', function (event) {
    if (!STATE || !STATE.approval) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    var key = String(event.key || '').toLowerCase();
    if (key === 'a') {
      event.preventDefault();
      decide('approve');
      return;
    }
    if (key === 'd' || key === 'escape') {
      event.preventDefault();
      decide('deny');
      return;
    }
    if (key === 'tab') trapFocus(event);
  });

  window.addEventListener('resize', resizeCanvas);

  resizeCanvas();
  applyState(STATE);
  window.setInterval(refresh, 750);
})();
</script>
</body>
</html>
"""


def render_overlay_html(state: dict) -> str:
    """Render the self-contained HTML/canvas HUD for one state snapshot.

    Pure and deterministic for tests: no filesystem, network or external
    assets. State is embedded as escaped JSON and mirrored into the initial
    DOM so the page is useful before the first poll.
    """
    if not isinstance(state, dict):
        raise TypeError("state must be a dict")
    state_json = json.dumps(
        state, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).replace("</", "<\\/")
    approval = state.get("approval")
    pending = isinstance(approval, dict)
    reduced = bool(state.get("reduced_motion"))
    return (
        _HTML_TEMPLATE
        .replace("__SESSION_STATUS__", html.escape(str(state.get("session_status", "idle"))))
        .replace("__STEP_TEXT__", html.escape(_step_text(state)))
        .replace("__HIGHLIGHT_TEXT__", html.escape(_highlight_text(state)))
        .replace("__APPROVAL_DETAIL__", html.escape(_approval_detail(state)))
        .replace("__VERDICT_TEXT__", html.escape(_verdict_text(state)))
        .replace("__APPROVAL_HIDDEN__", "" if pending else " hidden")
        .replace("__REDUCED_ATTR__", "true" if reduced else "false")
        .replace("__STATE_JSON__", state_json)
    )


def _validate_loopback(host: str) -> str:
    """Return a loopback bind host or raise; never binds a public interface."""
    if not isinstance(host, str) or not host.strip():
        raise ValueError("overlay host must be a non-empty loopback address")
    host = host.strip()
    if host.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"overlay server binds loopback only, got {host!r}") from exc
    if not address.is_loopback:
        raise ValueError(f"overlay server binds loopback only, got {host!r}")
    return host


class _OverlayHandler(BaseHTTPRequestHandler):
    server_version = "SavvyOverlay/1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: str | bytes, content_type: str) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status: int, obj: dict) -> None:
        self._send(
            status,
            json.dumps(obj, sort_keys=True),
            "application/json; charset=utf-8",
        )

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        hud: OverlayHud = self.server.hud  # type: ignore[attr-defined]
        if path in ("/", "/index.html"):
            self._send(200, hud.render_html(), "text/html; charset=utf-8")
        elif path == "/state":
            self._json(200, hud.state_dict())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path != "/decision":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            length = -1
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._json(400, {"error": "invalid content length"})
            return
        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            approval_id = body.get("approval_id")
            decision = body.get("decision")
            source = body.get("source", "human")
            if not isinstance(approval_id, str) or not approval_id:
                raise ValueError("approval_id is required")
            if not isinstance(decision, str):
                raise ValueError("decision is required")
            if not isinstance(source, str):
                raise ValueError("source must be a string")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
            return
        hud = self.server.hud  # type: ignore[attr-defined]
        try:
            result = hud.decide(approval_id, decision, source=source)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        if result is None:
            self._json(404, {"error": "no pending approval with that id"})
            return
        self._json(200, {
            "ok": True,
            "decision": result.to_dict(),
            "state": hud.state_dict(),
        })


class OverlayHTTPServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server carrying one :class:`OverlayHud`."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], hud: OverlayHud) -> None:
        self.hud = hud
        super().__init__(address, _OverlayHandler)


class OverlayServer:
    """Start/stop the loopback HUD server; rejects non-loopback hosts."""

    def __init__(self, hud: OverlayHud, host: str = LOOPBACK_HOST, port: int = 0) -> None:
        if not isinstance(hud, OverlayHud):
            raise TypeError("hud must be an OverlayHud")
        self.hud = hud
        self.host = _validate_loopback(host)
        self.port = int(port)
        if self.port < 0 or self.port > 65535:
            raise ValueError(f"invalid port {port!r}")
        self._httpd: OverlayHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def address(self) -> tuple[str, int]:
        return self.host, self.port

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/"

    def start(self) -> "OverlayServer":
        if self._httpd is not None:
            return self
        self._httpd = OverlayHTTPServer((self.host, self.port), self.hud)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="savvy-overlay-http",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> "OverlayServer":
        return self.start()

    def __exit__(self, *exc) -> bool:
        self.stop()
        return False
