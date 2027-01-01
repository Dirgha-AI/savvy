"""Native VLM agent loop: observe -> prompt -> parse -> gate -> act -> receipt -> history.

One governed multi-step loop for native GUI agent models. The model is an
injected transport (no network in core); the observer and actuator are
injected; every proposed action passes the same gate, pre-verify, mode and
receipt ladder as the rest of Savvy. Dry-run is the default: actions are
parsed, gated and receipted, and nothing is dispatched until a live mode and
an executor are wired.

The loop keeps a bounded history: the last ``max_observations`` frames plus
the thought/action/result text of prior steps (trimmed to
``max_history_chars``). A refused or failed action appends a reflection to
the history and the model gets another attempt, up to ``max_reflections``.
``finished()`` ends the run as ``done``; ``call_user()`` ends it as
``user_input_required`` without dispatching anything.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol

from .actuator import ActuationDenied, Actuator
from .adaptive_zoom import AdaptiveZoomGrounder, ImageOps, ZoomPolicy
from .approval import action_hash
from .click_verify import Verifier
from .gate import Action, ActuationMode, GateDecision, classify, is_credential_text
from .grounding_prompts import build_action_prompt
from .locate import Element
from .model_profiles import DEFAULT_PROFILE_ID, ModelProfile, get_profile
from .native_actions import NativeAction, parse_native_action, split_thought_action
from .observe import Observation
from .preconditions import PreconditionChecker
from .privacy import known_secret_values, redact_for_model
from .receipts import ReceiptLog, verify as verify_receipts

_REFUSED_STATUSES = frozenset({"blocked", "verify_failed", "identity_failed", "readback_failed"})
_ZOOM_POINT_ACTIONS = frozenset({"click", "double", "right_click", "long_press", "move"})
_TOOL_KINDS = frozenset({"script", "api"})
_MAX_CONFIRM_TIMEOUT_S = 600.0


class RunStatus(str, Enum):
    """SDK-style run status flow: INIT -> RUNNING -> END / MAX_LOOP / ..."""

    INIT = "INIT"
    RUNNING = "RUNNING"
    END = "END"
    MAX_LOOP = "MAX_LOOP"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"
    NEEDS_APPROVAL = "NEEDS_APPROVAL"
    USER_INPUT_REQUIRED = "USER_INPUT_REQUIRED"
    BLOCKED = "BLOCKED"


_SDK_STATUS = {
    "done": RunStatus.END,
    "step_budget_exhausted": RunStatus.MAX_LOOP,
    "cancelled": RunStatus.CANCELLED,
    "needs_approval": RunStatus.NEEDS_APPROVAL,
    "user_input_required": RunStatus.USER_INPUT_REQUIRED,
    "blocked": RunStatus.BLOCKED,
    "model_error": RunStatus.ERROR,
    "observe_failed": RunStatus.ERROR,
    "parse_failed": RunStatus.ERROR,
    "precondition_blocked": RunStatus.ERROR,
    "verify_failed": RunStatus.ERROR,
    "identity_failed": RunStatus.ERROR,
    "readback_failed": RunStatus.ERROR,
    "task_unverified": RunStatus.ERROR,
    "stream_stale": RunStatus.BLOCKED,
}


def sdk_status(status: str) -> RunStatus:
    """Map a detailed loop status string to the SDK status enum."""
    return _SDK_STATUS.get(status, RunStatus.ERROR)


class ModelTransportError(RuntimeError):
    """Fail-closed model transport failure."""


class ModelTransport(Protocol):
    """A chat-completions transport: messages in, one reply string out."""

    def complete(self, messages: list[dict]) -> str: ...  # pragma: no cover - protocol


class ScriptedTransport:
    """Deterministic transport for tests and offline dry runs."""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def complete(self, messages: list[dict]) -> str:
        self.calls.append(messages)
        if not self.replies:
            raise ModelTransportError("scripted transport exhausted")
        return self.replies.pop(0)


class OpenAICompatibleTransport:
    """Non-streaming ``/chat/completions`` client over stdlib urllib.

    Constructed explicitly by an embedding or the CLI when a base URL is
    given; core imports never instantiate it. ``base_url`` includes the
    version prefix when the server needs one (``http://127.0.0.1:8000/v1``).
    """

    def __init__(self, base_url: str, model: str, api_key: str = "",
                 timeout: float = 120.0, max_tokens: int | None = None,
                 temperature: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = float(timeout)
        self.max_tokens = max_tokens
        self.temperature = float(temperature)

    def complete(self, messages: list[dict]) -> str:
        import urllib.error
        import urllib.request

        payload: dict = {"model": self.model, "messages": messages,
                         "temperature": self.temperature}
        if self.max_tokens:
            payload["max_tokens"] = int(self.max_tokens)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise ModelTransportError(f"model endpoint HTTP {exc.code}") from exc
        except Exception as exc:
            raise ModelTransportError(f"model endpoint error: {type(exc).__name__}") from exc
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise ModelTransportError("model endpoint returned invalid JSON") from exc
        choices = data.get("choices") or []
        if not choices:
            raise ModelTransportError("model endpoint returned no choices")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict))
        if not isinstance(content, str):
            raise ModelTransportError("model endpoint returned no text content")
        return content


class StaticObserver:
    """Offline observation for dry runs: a blank frame and one screen element.

    Not a live screen capture. The single full-screen element lets a
    coordinate action resolve a target for the geometry verifier in dry-run;
    a live run should inject a real observer (a11y/DOM/pixel fusion).
    """

    def __init__(self, width: int = 1280, height: int = 800,
                 elements: list[Element] | None = None, frame: bytes | None = None):
        self.width = int(width)
        self.height = int(height)
        self.frame = frame
        if elements is None:
            elements = [Element(ref=1, source="pixel", role="screen", name="screen",
                                bounds=(0, 0, self.width, self.height), enabled=True,
                                score=1.0)]
        self.elements = list(elements)

    def observe(self, **kwargs) -> Observation:
        frame = self.frame
        digest = hashlib.sha256(frame).hexdigest() if frame else ""
        return Observation(frame=frame, width=self.width, height=self.height,
                           changed=[], elements=list(self.elements),
                           frame_sha256=digest)


class OperatorAdapter:
    """Adapt a UI-TARS-SDK-style operator (``screenshot()`` / ``execute()``).

    The operator is any object with ``screenshot()`` returning a mapping (or
    object) with ``base64`` and optional ``width``/``height``/``scaleFactor``,
    and ``execute(params)`` receiving the parsed action. The adapter is both an
    observer (``observe()``) and an executor (``__call__(action)``), so it can
    be passed to ``NativeLoop(observer=adapter, executor=adapter, mode="live")``.
    """

    def __init__(self, operator, *, width: int = 1280, height: int = 800):
        self.operator = operator
        self.width = int(width)
        self.height = int(height)

    def observe(self) -> Observation:
        raw = self.operator.screenshot()
        if isinstance(raw, dict):
            data = raw
        else:
            data = {key: getattr(raw, key, None)
                    for key in ("base64", "scaleFactor", "width", "height")}
        b64 = data.get("base64") or ""
        frame = base64.b64decode(b64) if isinstance(b64, str) and b64 else None
        width = int(data.get("width") or self.width)
        height = int(data.get("height") or self.height)
        digest = hashlib.sha256(frame).hexdigest() if frame else ""
        return Observation(frame=frame, width=width, height=height,
                           changed=[], elements=[], frame_sha256=digest)

    def __call__(self, action: Action) -> str:
        params = {
            "action_type": action.kind,
            "action_inputs": {"text": action.text, "target": action.target},
            "action": action,
        }
        return str(self.operator.execute(params))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe(text: object, secrets: tuple[str, ...] = (), limit: int = 2000) -> str:
    if not isinstance(text, str):
        return ""
    if is_credential_text(text):
        return "[redacted credential]"
    out = redact_for_model(text, secrets=secrets)
    return out if len(out) <= limit else out[:limit] + "…"


def _action_text(action: Action) -> str:
    parts = [action.kind]
    if action.target:
        parts.append(f"target={action.target}")
    if action.text:
        parts.append(f"text={action.text}")
    return " ".join(parts)


def _default_frame_encoder(frame: bytes) -> str | None:
    if not frame:
        return None
    if frame[:8] == b"\x89PNG\r\n\x1a\n":
        return "data:image/png;base64," + base64.b64encode(frame).decode("ascii")
    if frame[:2] == b"\xff\xd8":
        return "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii")
    return None


def resolve_element(point: tuple[float, float] | None,
                    elements: list[Element] | None,
                    width: int, height: int) -> Element | None:
    """Smallest enabled element whose bounds contain the normalized point."""
    if point is None or not elements:
        return None
    px, py = point[0] * width, point[1] * height
    best: Element | None = None
    best_area: int | None = None
    for element in elements:
        if not getattr(element, "enabled", True):
            continue
        bounds = getattr(element, "bounds", None)
        if not bounds:
            continue
        x, y, w, h = bounds
        if w <= 0 or h <= 0:
            continue
        if x <= px < x + w and y <= py < y + h:
            area = w * h
            if best is None or best_area is None or area < best_area:
                best, best_area = element, area
    return best


@dataclass
class StepRecord:
    """One loop step: what the model proposed, what happened, why."""

    index: int
    thought: str = ""
    action: NativeAction | None = None
    action_raw: str = ""
    status: str = ""
    reason: str = ""
    receipt_hash: str = ""
    command: str = ""
    observation_sha256: str = ""
    reflection: str = ""
    elapsed_ms: float = 0.0
    samples: int = 1
    chosen: int = 0
    zoom: dict | None = None
    precondition: str = ""
    # Marker metadata is provenance, never an authority to bypass action parsing.
    observation_prompt: str = ""
    vision_sha256: str = ""
    vision: object | None = field(default=None, repr=False)
    frame: bytes | None = field(default=None, repr=False)

    def to_dict(self, secrets: tuple[str, ...] = ()) -> dict:
        action = None
        if self.action is not None:
            action = self.action.to_dict()
            action["thought"] = _safe(action.get("thought", ""), secrets)
            action["text"] = _safe(action.get("text", ""), secrets)
        out = {
            "index": self.index,
            "thought": _safe(self.thought, secrets),
            "action": action,
            "action_raw": _safe(self.action_raw, secrets),
            "status": self.status,
            "reason": _safe(self.reason, secrets),
            "receipt_hash": self.receipt_hash,
            "command": _safe(self.command, secrets),
            "observation_sha256": self.observation_sha256,
            "vision_sha256": self.vision_sha256,
            "reflection": _safe(self.reflection, secrets),
            "elapsed_ms": self.elapsed_ms,
            "samples": self.samples,
            "chosen": self.chosen,
        }
        if self.zoom is not None:
            out["zoom"] = self.zoom
        if self.precondition:
            out["precondition"] = self.precondition
        return out


@dataclass
class RunResult:
    """Outcome of one native loop run."""

    status: str
    instruction: str
    model: str
    steps: list[StepRecord] = field(default_factory=list)
    receipts: int = 0
    reflections: int = 0
    final_text: str = ""
    reason: str = ""
    trace_path: str = ""
    receipts_path: str = ""
    receipts_verified: bool | None = None
    receipts_chain: str = ""
    elapsed_ms: float = 0.0
    task_verified: bool | None = None
    memory_recalled: int = 0
    precondition_blocks: int = 0

    @property
    def sdk_status(self) -> RunStatus:
        """SDK-style status (END, MAX_LOOP, CANCELLED, ERROR, ...)."""
        return sdk_status(self.status)

    def to_dict(self, secrets: tuple[str, ...] = ()) -> dict:
        return {
            "status": self.status,
            "sdk_status": self.sdk_status.value,
            "instruction": _safe(self.instruction, secrets),
            "model": self.model,
            "steps": [step.to_dict(secrets=secrets) for step in self.steps],
            "receipts": self.receipts,
            "receipts_path": self.receipts_path,
            "receipts_verified": self.receipts_verified,
            "receipts_chain": self.receipts_chain,
            "reflections": self.reflections,
            "final_text": _safe(self.final_text, secrets),
            "reason": _safe(self.reason, secrets),
            "trace_path": self.trace_path,
            "elapsed_ms": self.elapsed_ms,
            "task_verified": self.task_verified,
            "memory_recalled": self.memory_recalled,
            "precondition_blocks": self.precondition_blocks,
        }


def build_native_messages(instruction: str, history: list[StepRecord],
                          profile: ModelProfile, *,
                          current_frame: bytes | None = None,
                          current_step: int = 1, max_steps: int = 10,
                          max_observations: int = 5, max_history_chars: int = 12000,
                          allow_tools: bool = True,
                          frame_encoder: Callable[[bytes], str | None] | None = None,
                          current_vision_prompt: str = "") -> list[dict]:
    """Build the chat messages for one native loop step.

    The system prompt is the family's action template with the instruction.
    Each prior step becomes observation (image for the last
    ``max_observations - 1`` steps), assistant thought/action, and a result
    message. Oldest step groups are dropped when the text history exceeds
    ``max_history_chars``; the current observation is always last.
    """
    template = profile.prompt_template if profile.prompt_template in (
        "computer_use", "mobile_use") else "computer_use"
    system = build_action_prompt(profile.id, instruction, template=template,
                                 allow_tools=allow_tools)
    messages: list[dict] = [{"role": "system", "content": system}]
    encoder = frame_encoder or _default_frame_encoder
    max_observations = max(1, int(max_observations))
    image_from = max(0, len(history) - max(0, max_observations - 1))
    groups: list[list[dict]] = []
    for i, step in enumerate(history):
        data_url = None
        if step.frame is not None and i >= image_from:
            data_url = encoder(step.frame)
        observation_text = f"Step {i + 1} observation."
        if data_url and step.observation_prompt:
            observation_text += "\n" + step.observation_prompt
        if data_url:
            observation_msg = {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": observation_text},
            ]}
        else:
            observation_msg = {"role": "user", "content": observation_text}
        assistant_text = f"Thought: {step.thought}\nAction: {step.action_raw}".strip()
        result_text = f"Result: {step.status}"
        if step.reason:
            result_text += f" ({step.reason})"
        if step.reflection:
            result_text += f"\nReflection: {step.reflection}"
        groups.append([
            observation_msg,
            {"role": "assistant", "content": assistant_text},
            {"role": "user", "content": result_text},
        ])

    def _chars(msgs: list[dict]) -> int:
        total = 0
        for msg in msgs:
            content = msg.get("content")
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        total += len(part.get("text", ""))
        return total

    while len(groups) > 1 and _chars([m for g in groups for m in g]) > max_history_chars:
        groups.pop(0)
    for group in groups:
        messages.extend(group)

    current_url = encoder(current_frame) if current_frame is not None else None
    prompt_text = (f"Step {current_step} of {max_steps}. "
                   "Reply with Thought: ... and Action: ...")
    if current_vision_prompt:
        prompt_text += "\n" + current_vision_prompt
    if current_url:
        messages.append({"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": current_url}},
            {"type": "text", "text": prompt_text},
        ]})
    else:
        messages.append({"role": "user", "content": prompt_text})
    # Clear discarded or over-budget image packages together. Provenance
    # hashes stay on StepRecord, but old pixels and mark tables do not linger.
    first_retained = len(history) - len(groups)
    for index, step in enumerate(history):
        if index < first_retained or index < image_from or max_observations <= 0:
            step.frame = None
            step.vision = None
            step.observation_prompt = ""
    return messages


def write_trace(path: str | Path, result: RunResult,
                secrets: tuple[str, ...] = ()) -> str:
    """Write a JSONL trace: one line per step plus a summary line."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for step in result.steps:
        lines.append(json.dumps({"type": "step", **step.to_dict(secrets=secrets)},
                                sort_keys=True))
    summary = result.to_dict(secrets=secrets)
    summary.pop("steps", None)
    summary["type"] = "summary"
    lines.append(json.dumps(summary, sort_keys=True))
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(target)


class NativeLoop:
    """Governed multi-step loop for a native GUI agent model."""

    def __init__(self, *, receipts: ReceiptLog, transport: ModelTransport,
                 model: str = DEFAULT_PROFILE_ID, profile: ModelProfile | None = None,
                 observer=None, actuator: Actuator | None = None,
                 mode: str = "dry-run", executor=None, verifier: Verifier | None = None,
                 tool_executor: Callable[[Action], str] | None = None, vault=None,
                 max_steps: int = 10, max_observations: int = 5,
                 max_history_chars: int = 12000, max_reflections: int = 2,
                 approved: bool = False, allow_tools: bool = True,
                 frame_encoder: Callable[[bytes], str | None] | None = None,
                 zoom: AdaptiveZoomGrounder | None = None,
                 zoom_policy: ZoomPolicy | None = None,
                 image_ops: ImageOps | None = None,
                 clock=None, on_event: Callable[[dict], None] | None = None,
                 on_error: Callable[[dict], None] | None = None,
                 events_path: str | Path | None = None,
                 cancel_event: threading.Event | None = None,
                 best_of_n: int = 1,
                 sample_scorer: Callable[[NativeAction, Observation], float] | None = None,
                 task_verifier=None, memory=None, memory_limit: int = 3,
                 memory_write: bool = False, memory_task_id: str = "native",
                 preconditions: bool = True,
                 precondition_checker: PreconditionChecker | None = None,
                 perception_stream=None, audio_tokens=None,
                 stream_max_wait: float = 1.0,
                 staleness_budget: float = 2.0,
                 overlay=None,
                 confirm_timeout_s: float = 120.0,
                 confirm_poll_s: float = 0.05):
        if mode not in ("dry-run", "live"):
            raise ValueError("mode must be 'dry-run' or 'live'")
        if int(max_steps) < 1:
            raise ValueError("max_steps must be >= 1")
        if int(max_observations) < 1:
            raise ValueError("max_observations must be >= 1")
        if int(max_reflections) < 0:
            raise ValueError("max_reflections must be >= 0")
        if int(best_of_n) < 1:
            raise ValueError("best_of_n must be >= 1")
        if int(memory_limit) < 0:
            raise ValueError("memory_limit must be >= 0")
        if not isinstance(confirm_timeout_s, (int, float)) \
                or not 0 < confirm_timeout_s <= _MAX_CONFIRM_TIMEOUT_S:
            raise ValueError(
                f"confirm_timeout_s must be in (0, {int(_MAX_CONFIRM_TIMEOUT_S)}] seconds")
        self.receipts = receipts
        self.transport = transport
        self.model = model
        self.profile = profile if profile is not None else get_profile(model)
        if zoom is None and zoom_policy is not None and zoom_policy.enabled:
            zoom = AdaptiveZoomGrounder(transport, model_id=model,
                                        policy=zoom_policy, image_ops=image_ops)
        self.zoom = zoom
        self.observer = observer if observer is not None else StaticObserver()
        self.mode = mode
        self.vault = vault
        self.tool_executor = tool_executor
        self.max_steps = int(max_steps)
        self.max_observations = int(max_observations)
        self.max_history_chars = int(max_history_chars)
        self.max_reflections = int(max_reflections)
        self.approved = bool(approved)
        self.allow_tools = bool(allow_tools)
        self.frame_encoder = frame_encoder
        self.actuator = actuator
        self.on_event = on_event
        self.on_error = on_error
        self.events_path = Path(events_path) if events_path is not None else None
        self._abort = cancel_event if cancel_event is not None else threading.Event()
        self.best_of_n = int(best_of_n)
        self.sample_scorer = sample_scorer
        self.task_verifier = task_verifier
        self.memory = memory
        self.memory_limit = int(memory_limit)
        self.memory_write = bool(memory_write)
        self.memory_task_id = memory_task_id
        self.preconditions = bool(preconditions)
        self.precondition_checker = (
            precondition_checker if precondition_checker is not None
            else PreconditionChecker(enabled=self.preconditions))
        self.perception_stream = perception_stream
        self.audio_tokens = audio_tokens
        self.stream_max_wait = max(0.0, float(stream_max_wait))
        self.staleness_budget = max(0.0, float(staleness_budget))
        self.overlay = overlay
        self.confirm_timeout_s = float(confirm_timeout_s)
        self.confirm_poll_s = max(0.001, float(confirm_poll_s))
        self._stream_iter = None
        self._stream_started = False
        self.events: list[dict] = []
        self._has_executor = actuator is not None or executor is not None
        if self.actuator is not None and mode == "dry-run":
            actuator_mode = getattr(self.actuator, "mode", None)
            if actuator_mode in (ActuationMode.BACKGROUND, ActuationMode.DRIVE):
                raise ValueError("dry-run loop cannot use a live actuator")
        if self.actuator is None:
            self.actuator = Actuator(
                receipts,
                mode=ActuationMode.DRY_RUN if mode == "dry-run" else ActuationMode.DRIVE,
                executor=executor, verifier=verifier, vault=vault, clock=clock)

    def abort(self) -> None:
        """Request cancellation; the loop stops before the next step or dispatch."""
        self._abort.set()

    def reset_abort(self) -> None:
        """Clear a previous abort request so the loop can run again."""
        self._abort.clear()

    def _stream_event(self):
        stream = self.perception_stream
        event = None
        if hasattr(stream, "wait_next"):
            event = stream.wait_next(timeout=self.stream_max_wait)
        else:
            if self._stream_iter is None:
                self._stream_iter = iter(stream.events())
            event = next(self._stream_iter, None)
        latest = stream.latest() if hasattr(stream, "latest") else None
        if latest is not None and (event is None or latest.seq >= event.seq):
            return latest
        return event

    def _stream_age(self) -> float | None:
        stream = self.perception_stream
        if stream is None or not hasattr(stream, "latest"):
            return None
        latest = stream.latest()
        if latest is None:
            return None
        return time.monotonic() - float(latest.timestamp)

    def _observation_from_event(self, event) -> Observation:
        width = int(event.width or getattr(self.observer, "width", 0) or 1280)
        height = int(event.height or getattr(self.observer, "height", 0) or 800)
        return Observation(
            frame=event.frame, width=width, height=height,
            changed=list(event.changed_regions),
            elements=list(event.elements or ()), error=event.error,
            seq=event.seq, frame_sha256=event.digest,
            captured_at_ms=int(event.timestamp * 1000))

    def _overlay_verdict(self, verdict: str, action=None) -> None:
        overlay = self.overlay
        if overlay is None:
            return
        set_verdict = getattr(overlay, "set_verdict", None)
        if callable(set_verdict):
            try:
                set_verdict(verdict, action)
                return
            except Exception:
                pass
        set_status = getattr(overlay, "set_status", None)
        if callable(set_status):
            try:
                set_status(verdict)
            except Exception:
                pass

    def _overlay_gate(self, step_index: int, native: NativeAction, action: Action,
                      *, approved: bool, secrets: tuple[str, ...]
                      ) -> tuple[str, str, str]:
        """Render the gate verdict on the HUD and run the timed confirm.

        Returns ``(outcome, reason, receipt_hash)``: ``proceed`` (the gate path
        runs unchanged), ``granted`` (a human approved inside the window; only
        this step may dispatch) or ``deny`` (denied or window expired; stop).
        """
        risk, decision, gate_reason = classify(action)
        label = _safe(_action_text(action), secrets, limit=200)
        if decision is GateDecision.BLOCK:
            self._overlay_verdict("DENY", label)
            return "proceed", "", ""
        if decision is not GateDecision.CONFIRM or approved:
            self._overlay_verdict("ALLOW", label)
            return "proceed", "", ""
        request = getattr(self.overlay, "request_approval", None)
        wait = getattr(self.overlay, "wait_for_decision", None)
        if not callable(request) or not callable(wait):
            self._overlay_verdict("REQUIRE_APPROVAL", label)
            return "proceed", "", ""
        try:
            pending = request(
                step_index, label, action_hash=action_hash(action), risk=risk.value,
                verdict="REQUIRE_APPROVAL", timeout_s=self.confirm_timeout_s)
            resolved = wait(pending.approval_id, timeout_s=self.confirm_timeout_s,
                            poll_s=self.confirm_poll_s, interrupt=self._abort)
        except Exception:
            self._overlay_verdict("REQUIRE_APPROVAL", label)
            return "proceed", "", ""
        if resolved is None and self._abort.is_set():
            self._overlay_verdict("DENY", label)
            return "interrupted", "interrupted during approval wait", ""
        if resolved is not None and resolved.granted:
            self._overlay_verdict("ALLOW", label)
            return "granted", resolved.reason, resolved.receipt_hash
        self._overlay_verdict("DENY", label)
        reason = (resolved.reason if resolved is not None else "") \
            or "approval decision unavailable"
        return "deny", reason, resolved.receipt_hash if resolved is not None else ""

    def _stream_context_text(self) -> str:
        stream = self.perception_stream
        if stream is None or not hasattr(stream, "recent_frames"):
            return ""
        frames = stream.recent_frames(4)
        if len(frames) < 2:
            return ""
        return "\n".join(
            f"- frame {event.seq}: {event.digest[:12]} "
            f"({len(event.changed_regions)} changed blocks)"
            for event in frames)

    def _observe(self) -> Observation:
        observer = self.observer
        if callable(observer) and not hasattr(observer, "observe"):
            obs = observer()
        else:
            obs = observer.observe()
        if not isinstance(obs, Observation):
            raise TypeError("observer must return an Observation")
        return obs

    def run(self, instruction: str, *, max_steps: int | None = None,
            approved: bool | None = None, trace_path: str | Path | None = None) -> RunResult:
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("instruction must be a non-empty string")
        steps_limit = self.max_steps if max_steps is None else int(max_steps)
        if steps_limit < 1:
            raise ValueError("max_steps must be >= 1")
        approved_flag = self.approved if approved is None else bool(approved)
        start_seq = int(getattr(self.receipts, "_seq", 0))
        secrets = known_secret_values(self.vault)
        memory_text = ""
        memory_recalled = 0
        if self.memory is not None and self.memory_limit > 0:
            try:
                notes = self.memory.search(instruction, limit=self.memory_limit)
                lines: list[str] = []
                total = 0
                for note in notes:
                    line = f"- {_safe(getattr(note, 'text', str(note)), secrets, limit=400)}"
                    extra = len(line) + (1 if lines else 0)
                    if total + extra > 2000:
                        break
                    lines.append(line)
                    total += extra
                memory_text = "\n".join(lines)
                memory_recalled = len(lines)
            except Exception:
                memory_text = ""
        history: list[StepRecord] = []
        reflections = 0
        precondition_blocks = 0
        self.precondition_checker.reset()
        status = "step_budget_exhausted"
        reason = ""
        final_text = ""
        task_verified: bool | None = None
        started = time.monotonic()
        chosen_index = 0
        successful_samples = 0
        current_marks = None
        prompt_frame: bytes | None = None
        self.events = []
        events_file = None
        if self.events_path is not None:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            events_file = open(self.events_path, "w", encoding="utf-8")

        def emit(event: dict) -> None:
            self.events.append(event)
            if events_file is not None:
                events_file.write(json.dumps(event, sort_keys=True) + "\n")
                events_file.flush()
            if self.on_event is not None:
                try:
                    self.on_event(event)
                except Exception as exc:
                    self.events.append({"type": "callback_error", "callback": "on_event",
                                        "error": type(exc).__name__})

        def emit_error(step_index: int, kind: str, message: str) -> None:
            event = {"type": "error", "step": step_index, "error": kind,
                     "message": _safe(message, secrets)}
            emit(event)
            if self.on_error is not None:
                try:
                    self.on_error(event)
                except Exception as exc:
                    self.events.append({"type": "callback_error", "callback": "on_error",
                                        "error": type(exc).__name__})

        def emit_action(record: StepRecord) -> None:
            # Preserve each step's annotated image and its own IDs in history.
            # The original screenshot hash stays the observation evidence hash.
            if current_marks is not None and record.observation_sha256 == frame_sha:
                record.frame = prompt_frame
                record.observation_prompt = current_marks.prompt
                record.vision_sha256 = current_marks.image_sha256
                record.vision = current_marks
            record.samples = successful_samples
            record.chosen = chosen_index
            emit({
                "type": "action",
                "step": record.index,
                "name": record.action.name if record.action is not None else "",
                "status": record.status,
                "reason": _safe(record.reason, secrets),
                "receipt_hash": record.receipt_hash,
                "elapsed_ms": record.elapsed_ms,
                "samples": record.samples,
                "chosen": record.chosen,
                "precondition": record.precondition,
            })
            if record.reflection:
                emit({"type": "reflection", "step": record.index,
                      "text": _safe(record.reflection, secrets)})

        def elapsed_since(mark: float) -> float:
            return round((time.monotonic() - mark) * 1000.0, 3)

        try:
            emit({"type": "run_started", "instruction": _safe(instruction, secrets),
                  "model": self.model, "mode": self.mode, "max_steps": steps_limit,
                  "sdk_status": RunStatus.RUNNING.value,
                  "memory_recalled": memory_recalled})
            if self.mode == "live" and not self._has_executor:
                status, reason = "blocked", "live mode requires an executor"
            if self.perception_stream is not None and status == "step_budget_exhausted":
                try:
                    self.perception_stream.start()
                    self._stream_started = True
                except Exception as exc:
                    status = "observe_failed"
                    reason = f"stream start error: {type(exc).__name__}"
                    emit_error(1, "observe_failed", reason)

            for step_index in range(1, steps_limit + 1):
                if status == "blocked" and reason == "live mode requires an executor":
                    break
                if self.perception_stream is not None and not self._stream_started:
                    break
                if self._abort.is_set():
                    status, reason = "cancelled", "aborted"
                    break
                step_started = time.monotonic()
                emit({"type": "step_started", "step": step_index})
                stream_event = None
                if self.perception_stream is not None:
                    stream_event = self._stream_event()
                    if stream_event is None:
                        status, reason = "observe_failed", "no perception frame available"
                        emit_error(step_index, "observe_failed", reason)
                        break
                    age = self._stream_age()
                    if age is not None and age > self.staleness_budget:
                        receipt = self.receipts.append("stream.stale", {
                            "step": step_index,
                            "age_ms": int(max(0.0, age) * 1000),
                            "budget_ms": int(self.staleness_budget * 1000),
                            "latest_seq": int(stream_event.seq),
                        })
                        self._overlay_verdict("STREAM_STALE", stream_event)
                        emit({"type": "stream_stale", "step": step_index,
                              "age_ms": int(max(0.0, age) * 1000),
                              "receipt_hash": receipt["hash"]})
                        reason = (f"perception stream stale "
                                  f"({age:.2f}s > {self.staleness_budget:.2f}s)")
                        emit_error(step_index, "stream_stale", reason)
                        status = "stream_stale"
                        break
                    obs = self._observation_from_event(stream_event)
                    self.receipts.append("stream.event", {
                        "step": step_index, **stream_event.to_receipt_dict()})
                else:
                    try:
                        obs = self._observe()
                    except Exception as exc:
                        status = "observe_failed"
                        reason = f"observer error: {type(exc).__name__}"
                        emit_error(step_index, "observe_failed", reason)
                        break
                frame = obs.frame
                current_marks = None
                prompt_frame = frame
                if obs.vision is not None:
                    from .vision import MarkedFrame
                    if not isinstance(obs.vision, MarkedFrame):
                        status, reason = "observe_failed", "invalid set-of-marks observation"
                        emit_error(step_index, status, reason)
                        break
                    current_marks = obs.vision
                    prompt_frame = current_marks.image_bytes
                    if frame is None or current_marks.source_frame_sha256 != (
                            obs.frame_sha256 or hashlib.sha256(frame).hexdigest()):
                        status, reason = "observe_failed", "set-of-marks source-frame mismatch"
                        emit_error(step_index, status, reason)
                        break
                frame_sha = obs.frame_sha256 or (
                    hashlib.sha256(frame).hexdigest() if frame else "")
                self.precondition_checker.note_observation(frame_sha)
                observation_event = {"type": "observation", "step": step_index,
                                     "width": obs.width, "height": obs.height,
                                     "frame_sha256": frame_sha}
                if current_marks is not None:
                    observation_event.update(vision_sha256=current_marks.image_sha256,
                                             vision_element_count=len(current_marks.elements))
                emit(observation_event)
                messages = build_native_messages(
                    instruction, history, self.profile, current_frame=prompt_frame,
                    current_step=step_index, max_steps=steps_limit,
                    max_observations=self.max_observations,
                    max_history_chars=self.max_history_chars,
                    allow_tools=self.allow_tools, frame_encoder=self.frame_encoder,
                    current_vision_prompt=current_marks.prompt if current_marks else "")
                if memory_text:
                    messages[0]["content"] = (
                        str(messages[0].get("content", "")).rstrip()
                        + "\n\n## Relevant prior experience\n" + memory_text)
                if self.audio_tokens is not None:
                    audio_text = self.audio_tokens.context_text()
                    if audio_text:
                        messages[0]["content"] = (
                            str(messages[0].get("content", "")).rstrip()
                            + "\n\n## Spoken input\n" + audio_text)
                motion_text = self._stream_context_text()
                if motion_text:
                    messages[0]["content"] = (
                        str(messages[0].get("content", "")).rstrip()
                        + "\n\n## Recent perception\n" + motion_text)
                model_started = time.monotonic()
                replies: list[str | None] = []
                last_error = ""
                for _sample in range(self.best_of_n):
                    try:
                        reply = self.transport.complete(messages)
                    except Exception as exc:
                        last_error = type(exc).__name__
                        replies.append(None)
                        continue
                    if not isinstance(reply, str):
                        last_error = "non-string reply"
                        replies.append(None)
                        continue
                    replies.append(reply)
                model_ms = elapsed_since(model_started)
                successful_samples = sum(1 for reply in replies if reply is not None)
                if all(reply is None for reply in replies):
                    status = "model_error"
                    if self.best_of_n == 1:
                        reason = (f"model transport error: {last_error}"
                                  if last_error != "non-string reply"
                                  else "model transport returned a non-string reply")
                    else:
                        reason = (f"model transport error: all {self.best_of_n} "
                                  f"samples failed ({last_error})")
                    emit_error(step_index, "model_error", reason)
                    break
                candidates: list[tuple[int, str, NativeAction | None, tuple]] = []
                for sample_index, reply in enumerate(replies):
                    if reply is None:
                        continue
                    sample_native = parse_native_action(
                        reply, model_id=self.model, width=obs.width, height=obs.height,
                        marks=current_marks.elements if current_marks is not None else None)
                    if sample_native is None:
                        key = (0, 0, 0.0)
                    else:
                        sample_action = sample_native.to_action(obs.width, obs.height)
                        _risk, decision, _reason = classify(sample_action)
                        gate_rank = {GateDecision.ALLOW: 2,
                                     GateDecision.CONFIRM: 1}.get(decision, 0)
                        scorer_value = 0.0
                        if self.sample_scorer is not None:
                            try:
                                scorer_value = float(self.sample_scorer(sample_native, obs))
                            except Exception:
                                scorer_value = 0.0
                        key = (1, gate_rank, scorer_value)
                    candidates.append((sample_index, reply, sample_native, key))
                chosen_index, raw, native, _key = max(
                    candidates, key=lambda item: (item[3], -item[0]))
                for sample_index, reply in enumerate(replies):
                    if reply is None:
                        continue
                    s_thought, s_action_raw = split_thought_action(reply)
                    emit({"type": "model_reply", "step": step_index,
                          "sample": sample_index,
                          "chosen": sample_index == chosen_index,
                          "thought": _safe(s_thought, secrets),
                          "action_raw": _safe(s_action_raw, secrets),
                          "elapsed_ms": model_ms})
                thought, action_raw = split_thought_action(raw)
                if self._abort.is_set():
                    record = StepRecord(
                        index=step_index, thought=thought, action_raw=action_raw,
                        status="cancelled", reason="aborted",
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started))
                    history.append(record)
                    emit_action(record)
                    status, reason = "cancelled", "aborted"
                    break
                if self.perception_stream is not None:
                    age = self._stream_age()
                    if age is not None and age > self.staleness_budget:
                        reason = (f"perception stream stale before dispatch "
                                  f"({age:.2f}s > {self.staleness_budget:.2f}s)")
                        receipt = self.receipts.append("stream.stale", {
                            "step": step_index,
                            "age_ms": int(max(0.0, age) * 1000),
                            "budget_ms": int(self.staleness_budget * 1000),
                        })
                        self._overlay_verdict("STREAM_STALE", native)
                        emit({"type": "stream_stale", "step": step_index,
                              "age_ms": int(max(0.0, age) * 1000),
                              "receipt_hash": receipt["hash"]})
                        record = StepRecord(
                            index=step_index, thought=thought, action_raw=action_raw,
                            status="stream_stale", reason=reason,
                            receipt_hash=receipt["hash"],
                            observation_sha256=frame_sha, frame=frame,
                            elapsed_ms=elapsed_since(step_started))
                        history.append(record)
                        emit_action(record)
                        status = "stream_stale"
                        break
                if native is None:
                    record = StepRecord(
                        index=step_index, thought=thought, action_raw=action_raw,
                        status="parse_failed", reason="unparseable native action",
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started))
                    if reflections >= self.max_reflections:
                        history.append(record)
                        emit_action(record)
                        status, reason = "parse_failed", record.reason
                        break
                    record.reflection = (
                        "The reply did not contain a valid Action. Reply with "
                        "Thought: ... and Action: ... using the action space.")
                    reflections += 1
                    history.append(record)
                    emit_action(record)
                    continue

                if native.name == "done":
                    verified: bool | None = None
                    verify_reason = ""
                    if self.task_verifier is not None:
                        try:
                            if (callable(self.task_verifier)
                                    and not hasattr(self.task_verifier, "verify")):
                                outcome_pair = self.task_verifier(obs, native.text)
                            else:
                                outcome_pair = self.task_verifier.verify(obs, native.text)
                            verified = bool(outcome_pair[0])
                            verify_reason = str(outcome_pair[1]) if len(outcome_pair) > 1 else ""
                        except Exception as exc:
                            verified = False
                            verify_reason = f"verifier error: {type(exc).__name__}"
                    if verified is False:
                        receipt = self.receipts.append("native.done_unverified", {
                            "steps": step_index,
                            "reason_sha256": _sha256_text(verify_reason),
                            "reason_len": len(verify_reason),
                        })
                        record = StepRecord(
                            index=step_index, thought=thought, action=native,
                            action_raw=action_raw, status="task_unverified",
                            reason=verify_reason or "task not verified",
                            receipt_hash=receipt["hash"], observation_sha256=frame_sha,
                            frame=frame, elapsed_ms=elapsed_since(step_started))
                        if reflections >= self.max_reflections:
                            history.append(record)
                            emit_action(record)
                            status, reason = "task_unverified", record.reason
                            task_verified = False
                            break
                        record.reflection = (
                            f"The task is not verified yet ({record.reason}). "
                            "Continue working toward the instruction.")
                        reflections += 1
                        history.append(record)
                        emit_action(record)
                        continue
                    done_payload = {
                        "steps": step_index,
                        "text_sha256": _sha256_text(native.text),
                        "text_len": len(native.text),
                    }
                    if verified is not None:
                        done_payload["task_verified"] = True
                    receipt = self.receipts.append("native.done", done_payload)
                    done_reason = "model finished"
                    if verify_reason:
                        done_reason += f"; {verify_reason}"
                    record = StepRecord(
                        index=step_index, thought=thought, action=native,
                        action_raw=action_raw, status="done", reason=done_reason,
                        receipt_hash=receipt["hash"], observation_sha256=frame_sha,
                        frame=frame, elapsed_ms=elapsed_since(step_started))
                    history.append(record)
                    emit_action(record)
                    status, final_text = "done", native.text
                    task_verified = True if verified is not None else None
                    if (self.memory_write and self.memory is not None
                            and hasattr(self.memory, "add")):
                        try:
                            note_text = _safe(
                                f"{instruction} -> {native.text or 'done'}",
                                secrets, limit=500)
                            self.memory.add(note_text, tags=("native", "done"),
                                            task_id=self.memory_task_id)
                        except Exception:
                            pass
                    break

                if native.name == "call_user":
                    receipt = self.receipts.append("native.call_user", {
                        "steps": step_index,
                        "reason_sha256": _sha256_text(native.text),
                        "reason_len": len(native.text),
                    })
                    record = StepRecord(
                        index=step_index, thought=thought, action=native,
                        action_raw=action_raw, status="user_input_required",
                        reason="model requested user help", receipt_hash=receipt["hash"],
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started))
                    history.append(record)
                    emit_action(record)
                    status, final_text = "user_input_required", native.text
                    break

                action = native.to_action(obs.width, obs.height)

                pre = self.precondition_checker.check(
                    native, obs, history, live=(self.mode == "live"))
                if not pre.ok:
                    receipt = self.receipts.append("native.precondition_blocked", {
                        "kind": pre.kind,
                        "action_sha256": _sha256_text(action_raw),
                    })
                    record = StepRecord(
                        index=step_index, thought=thought, action=native,
                        action_raw=action_raw, status="precondition_blocked",
                        reason=pre.hint, receipt_hash=receipt["hash"],
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started),
                        precondition=pre.kind)
                    precondition_blocks += 1
                    if reflections >= self.max_reflections:
                        history.append(record)
                        emit_action(record)
                        status, reason = "precondition_blocked", pre.hint
                        break
                    record.reflection = pre.hint
                    reflections += 1
                    history.append(record)
                    emit_action(record)
                    continue

                zoom_outcome = None
                if (self.zoom is not None
                        and native.point is not None
                        and native.name in _ZOOM_POINT_ACTIONS):
                    zoom_element = resolve_element(native.point, obs.elements,
                                                   obs.width, obs.height)
                    risk, _decision, _gate_reason = classify(action)
                    zoom_outcome = self.zoom.ground(
                        instruction, frame, obs.width, obs.height,
                        element_bounds=(zoom_element.bounds
                                        if zoom_element is not None else None),
                        risk=risk.value, pass1_point=native.point, pass1_raw=raw)
                    zoom_receipt = self.receipts.append("native.zoom", zoom_outcome.to_dict())
                    if zoom_outcome.fail_closed:
                        record = StepRecord(
                            index=step_index, thought=thought, action=native,
                            action_raw=action_raw, status="needs_approval",
                            reason=(f"zoom/verifier fail-closed: {zoom_outcome.reason}; "
                                    "ask the user"),
                            receipt_hash=zoom_receipt["hash"],
                            observation_sha256=frame_sha, frame=frame,
                            elapsed_ms=elapsed_since(step_started),
                            zoom=zoom_outcome.to_dict())
                        history.append(record)
                        emit_action(record)
                        status, reason = "needs_approval", record.reason
                        break
                    if (zoom_outcome.point_norm is not None
                            and zoom_outcome.point_norm != native.point):
                        native = replace(native, point=zoom_outcome.point_norm)
                        action = native.to_action(obs.width, obs.height)

                step_approved = approved_flag
                if self.overlay is not None:
                    gate_outcome, gate_note, gate_receipt = self._overlay_gate(
                        step_index, native, action, approved=approved_flag, secrets=secrets)
                    if gate_outcome == "interrupted":
                        emit({"type": "interrupt", "step": step_index,
                              "reason": gate_note})
                        record = StepRecord(
                            index=step_index, thought=thought, action=native,
                            action_raw=action_raw, status="cancelled",
                            reason=gate_note, observation_sha256=frame_sha,
                            frame=frame, elapsed_ms=elapsed_since(step_started))
                        history.append(record)
                        emit_action(record)
                        status, reason = "cancelled", gate_note
                        break
                    if gate_outcome == "deny":
                        emit({"type": "approval_decision", "step": step_index,
                              "granted": False, "reason": gate_note,
                              "receipt_hash": gate_receipt})
                        record = StepRecord(
                            index=step_index, thought=thought, action=native,
                            action_raw=action_raw, status="needs_approval",
                            reason=gate_note or "approval denied",
                            receipt_hash=gate_receipt,
                            observation_sha256=frame_sha, frame=frame,
                            elapsed_ms=elapsed_since(step_started))
                        history.append(record)
                        emit_action(record)
                        status, reason = "needs_approval", record.reason
                        break
                    if gate_outcome == "granted":
                        step_approved = True
                        emit({"type": "approval_decision", "step": step_index,
                              "granted": True, "reason": gate_note,
                              "receipt_hash": gate_receipt})

                if native.name in _TOOL_KINDS:
                    record, terminal = self._run_tool(
                        step_index, thought, native, action_raw, action, frame_sha, frame,
                        step_approved)
                    record.elapsed_ms = elapsed_since(step_started)
                    if terminal is not None:
                        history.append(record)
                        emit_action(record)
                        status, reason = terminal
                        break
                    if record.status in _REFUSED_STATUSES:
                        if reflections >= self.max_reflections:
                            history.append(record)
                            emit_action(record)
                            status, reason = record.status, record.reason
                            break
                        record.reflection = (
                            f"Previous action was refused ({record.status}): {record.reason}. "
                            "Propose a different action.")
                        reflections += 1
                    history.append(record)
                    emit_action(record)
                    continue

                element = resolve_element(native.point, obs.elements, obs.width, obs.height)
                point_px = ((native.point[0] * obs.width, native.point[1] * obs.height)
                            if native.point is not None else None)
                try:
                    outcome = self.actuator.act(
                        action, element, point_px, width=obs.width, height=obs.height,
                        approved=step_approved)
                    record = StepRecord(
                        index=step_index, thought=thought, action=native,
                        action_raw=action_raw, status=outcome.status, reason=outcome.reason,
                        receipt_hash=outcome.receipt_hash, command=outcome.command,
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started),
                        zoom=zoom_outcome.to_dict() if zoom_outcome is not None else None)
                except ActuationDenied as exc:
                    record = StepRecord(
                        index=step_index, thought=thought, action=native,
                        action_raw=action_raw, status="blocked", reason=str(exc),
                        observation_sha256=frame_sha, frame=frame,
                        elapsed_ms=elapsed_since(step_started),
                        zoom=zoom_outcome.to_dict() if zoom_outcome is not None else None)

                if record.status == "executed" and self.mode == "live":
                    self.precondition_checker.note_action(native, frame_sha, live=True)
                if record.status == "needs_approval":
                    history.append(record)
                    emit_action(record)
                    status, reason = "needs_approval", record.reason
                    break
                if record.status in _REFUSED_STATUSES:
                    if reflections >= self.max_reflections:
                        history.append(record)
                        emit_action(record)
                        status, reason = record.status, record.reason
                        break
                    record.reflection = (
                        f"Previous action was refused ({record.status}): {record.reason}. "
                        "Propose a different action.")
                    reflections += 1
                history.append(record)
                emit_action(record)

            receipts_count = int(getattr(self.receipts, "_seq", 0)) - start_seq
            receipts_verified: bool | None = None
            receipts_chain = ""
            receipts_path = str(getattr(self.receipts, "path", ""))
            if receipts_path and Path(receipts_path).exists():
                receipts_verified, receipts_chain = verify_receipts(receipts_path)
            result = RunResult(
                status=status, instruction=instruction, model=self.model, steps=history,
                receipts=receipts_count, reflections=reflections, final_text=final_text,
                reason=reason, receipts_path=receipts_path,
                receipts_verified=receipts_verified, receipts_chain=receipts_chain,
                elapsed_ms=elapsed_since(started), task_verified=task_verified,
                memory_recalled=memory_recalled, precondition_blocks=precondition_blocks)
            if trace_path is not None:
                result.trace_path = write_trace(trace_path, result, secrets=secrets)
            emit({"type": "run_finished", "status": result.status,
                  "sdk_status": result.sdk_status.value, "steps": len(history),
                  "receipts": receipts_count, "reflections": reflections,
                  "elapsed_ms": result.elapsed_ms,
                  "task_verified": result.task_verified,
                  "memory_recalled": result.memory_recalled,
                  "precondition_blocks": precondition_blocks})
            return result
        finally:
            if self.perception_stream is not None and self._stream_started:
                try:
                    self.perception_stream.stop()
                except Exception:
                    pass
            self._stream_started = False
            self._stream_iter = None
            if events_file is not None:
                events_file.close()

    def _run_tool(self, step_index: int, thought: str, native: NativeAction,
                  action_raw: str, action: Action, frame_sha: str,
                  frame: bytes | None, approved: bool
                  ) -> tuple[StepRecord, tuple[str, str] | None]:
        """Gate and (only when live) dispatch one hybrid SDK action."""
        _risk, decision, gate_reason = classify(action)
        base = dict(index=step_index, thought=thought, action=native,
                    action_raw=action_raw, observation_sha256=frame_sha, frame=frame)
        if decision is GateDecision.BLOCK:
            receipt = self.receipts.append("native.tool_blocked", {
                "kind": action.kind, "reason": _safe(gate_reason, limit=200)})
            return StepRecord(**base, status="blocked", reason=gate_reason,
                              receipt_hash=receipt["hash"]), None
        if decision is GateDecision.CONFIRM and not approved:
            receipt = self.receipts.append("native.tool_needs_approval", {
                "kind": action.kind, "reason": _safe(gate_reason, limit=200)})
            return StepRecord(**base, status="needs_approval", reason=gate_reason,
                              receipt_hash=receipt["hash"]), ("needs_approval", gate_reason)
        if self.mode != "live":
            receipt = self.receipts.append("native.tool_dry_run", {
                "kind": action.kind, "command_sha256": _sha256_text(action.text),
                "mode": "dry-run"})
            return StepRecord(**base, status="dry_run",
                              reason="dry-run: nothing dispatched", command=action.text,
                              receipt_hash=receipt["hash"]), None
        if self.tool_executor is None:
            receipt = self.receipts.append("native.tool_blocked", {
                "kind": action.kind, "reason": "no tool executor"})
            return StepRecord(**base, status="blocked",
                              reason="live tool action requires a tool executor",
                              receipt_hash=receipt["hash"]), None
        try:
            output = str(self.tool_executor(action))
        except Exception as exc:
            receipt = self.receipts.append("native.tool_error", {
                "kind": action.kind, "error": type(exc).__name__})
            return StepRecord(**base, status="blocked",
                              reason=f"tool executor error: {type(exc).__name__}",
                              receipt_hash=receipt["hash"]), None
        receipt = self.receipts.append("native.tool_executed", {
            "kind": action.kind, "output_sha256": _sha256_text(output),
            "output_len": len(output)})
        return StepRecord(**base, status="executed", reason="tool dispatched",
                          command=action.text, receipt_hash=receipt["hash"]), None
