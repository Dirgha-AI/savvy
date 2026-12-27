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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Protocol

from .actuator import ActuationDenied, Actuator
from .adaptive_zoom import AdaptiveZoomGrounder, ImageOps, ZoomPolicy
from .click_verify import Verifier
from .gate import Action, ActuationMode, GateDecision, classify, is_credential_text
from .grounding_prompts import build_action_prompt
from .locate import Element
from .model_profiles import ModelProfile, get_profile
from .native_actions import NativeAction, parse_native_action, split_thought_action
from .observe import Observation
from .privacy import known_secret_values, redact_for_model
from .receipts import ReceiptLog, verify as verify_receipts

_REFUSED_STATUSES = frozenset({"blocked", "verify_failed", "identity_failed", "readback_failed"})
_ZOOM_POINT_ACTIONS = frozenset({"click", "double", "right_click", "long_press", "move"})
_TOOL_KINDS = frozenset({"script", "api"})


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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe(text: object, secrets: tuple[str, ...] = (), limit: int = 2000) -> str:
    if not isinstance(text, str):
        return ""
    if is_credential_text(text):
        return "[redacted credential]"
    out = redact_for_model(text, secrets=secrets)
    return out if len(out) <= limit else out[:limit] + "…"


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
    zoom: dict | None = None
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
            "reflection": _safe(self.reflection, secrets),
        }
        if self.zoom is not None:
            out["zoom"] = self.zoom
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

    def to_dict(self, secrets: tuple[str, ...] = ()) -> dict:
        return {
            "status": self.status,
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
        }


def build_native_messages(instruction: str, history: list[StepRecord],
                          profile: ModelProfile, *,
                          current_frame: bytes | None = None,
                          current_step: int = 1, max_steps: int = 10,
                          max_observations: int = 5, max_history_chars: int = 12000,
                          allow_tools: bool = True,
                          frame_encoder: Callable[[bytes], str | None] | None = None
                          ) -> list[dict]:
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
    if current_url:
        messages.append({"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": current_url}},
            {"type": "text", "text": prompt_text},
        ]})
    else:
        messages.append({"role": "user", "content": prompt_text})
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
                 model: str = "ui-tars-1.5-7b", profile: ModelProfile | None = None,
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
                 clock=None):
        if mode not in ("dry-run", "live"):
            raise ValueError("mode must be 'dry-run' or 'live'")
        if int(max_steps) < 1:
            raise ValueError("max_steps must be >= 1")
        if int(max_observations) < 1:
            raise ValueError("max_observations must be >= 1")
        if int(max_reflections) < 0:
            raise ValueError("max_reflections must be >= 0")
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
        history: list[StepRecord] = []
        reflections = 0
        status = "step_budget_exhausted"
        reason = ""
        final_text = ""

        if self.mode == "live" and not self._has_executor:
            status, reason = "blocked", "live mode requires an executor"

        for step_index in range(1, steps_limit + 1):
            if status == "blocked" and reason == "live mode requires an executor":
                break
            try:
                obs = self._observe()
            except Exception as exc:
                status = "observe_failed"
                reason = f"observer error: {type(exc).__name__}"
                break
            frame = obs.frame
            frame_sha = obs.frame_sha256 or (
                hashlib.sha256(frame).hexdigest() if frame else "")
            messages = build_native_messages(
                instruction, history, self.profile, current_frame=frame,
                current_step=step_index, max_steps=steps_limit,
                max_observations=self.max_observations,
                max_history_chars=self.max_history_chars,
                allow_tools=self.allow_tools, frame_encoder=self.frame_encoder)
            try:
                raw = self.transport.complete(messages)
            except Exception as exc:
                status = "model_error"
                reason = f"model transport error: {type(exc).__name__}"
                break
            if not isinstance(raw, str):
                status = "model_error"
                reason = "model transport returned a non-string reply"
                break
            thought, action_raw = split_thought_action(raw)
            native = parse_native_action(raw, model_id=self.model,
                                         width=obs.width, height=obs.height)
            if native is None:
                record = StepRecord(
                    index=step_index, thought=thought, action_raw=action_raw,
                    status="parse_failed", reason="unparseable native action",
                    observation_sha256=frame_sha, frame=frame)
                if reflections >= self.max_reflections:
                    history.append(record)
                    status, reason = "parse_failed", record.reason
                    break
                record.reflection = (
                    "The reply did not contain a valid Action. Reply with "
                    "Thought: ... and Action: ... using the action space.")
                reflections += 1
                history.append(record)
                continue

            if native.name == "done":
                receipt = self.receipts.append("native.done", {
                    "steps": step_index,
                    "text_sha256": _sha256_text(native.text),
                    "text_len": len(native.text),
                })
                record = StepRecord(
                    index=step_index, thought=thought, action=native,
                    action_raw=action_raw, status="done", reason="model finished",
                    receipt_hash=receipt["hash"], observation_sha256=frame_sha,
                    frame=frame)
                history.append(record)
                status, final_text = "done", native.text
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
                    observation_sha256=frame_sha, frame=frame)
                history.append(record)
                status, final_text = "user_input_required", native.text
                break

            action = native.to_action(obs.width, obs.height)

            zoom_outcome = None
            if (self.zoom is not None and frame is not None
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
                        zoom=zoom_outcome.to_dict())
                    history.append(record)
                    status, reason = "needs_approval", record.reason
                    break
                if (zoom_outcome.point_norm is not None
                        and zoom_outcome.point_norm != native.point):
                    native = replace(native, point=zoom_outcome.point_norm)
                    action = native.to_action(obs.width, obs.height)

            if native.name in _TOOL_KINDS:
                record, terminal = self._run_tool(
                    step_index, thought, native, action_raw, action, frame_sha, frame,
                    approved_flag)
                if terminal is not None:
                    history.append(record)
                    status, reason = terminal
                    break
                if record.status in _REFUSED_STATUSES:
                    if reflections >= self.max_reflections:
                        history.append(record)
                        status, reason = record.status, record.reason
                        break
                    record.reflection = (
                        f"Previous action was refused ({record.status}): {record.reason}. "
                        "Propose a different action.")
                    reflections += 1
                history.append(record)
                continue

            element = resolve_element(native.point, obs.elements, obs.width, obs.height)
            point_px = ((native.point[0] * obs.width, native.point[1] * obs.height)
                        if native.point is not None else None)
            try:
                outcome = self.actuator.act(
                    action, element, point_px, width=obs.width, height=obs.height,
                    approved=approved_flag)
                record = StepRecord(
                    index=step_index, thought=thought, action=native,
                    action_raw=action_raw, status=outcome.status, reason=outcome.reason,
                    receipt_hash=outcome.receipt_hash, command=outcome.command,
                    observation_sha256=frame_sha, frame=frame,
                    zoom=zoom_outcome.to_dict() if zoom_outcome is not None else None)
            except ActuationDenied as exc:
                record = StepRecord(
                    index=step_index, thought=thought, action=native,
                    action_raw=action_raw, status="blocked", reason=str(exc),
                    observation_sha256=frame_sha, frame=frame,
                    zoom=zoom_outcome.to_dict() if zoom_outcome is not None else None)

            if record.status == "needs_approval":
                history.append(record)
                status, reason = "needs_approval", record.reason
                break
            if record.status in _REFUSED_STATUSES:
                if reflections >= self.max_reflections:
                    history.append(record)
                    status, reason = record.status, record.reason
                    break
                record.reflection = (
                    f"Previous action was refused ({record.status}): {record.reason}. "
                    "Propose a different action.")
                reflections += 1
            history.append(record)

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
            receipts_verified=receipts_verified, receipts_chain=receipts_chain)
        if trace_path is not None:
            result.trace_path = write_trace(
                trace_path, result, secrets=known_secret_values(self.vault))
        return result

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
