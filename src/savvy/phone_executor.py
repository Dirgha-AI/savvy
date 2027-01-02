"""Phone executor plugs: Android over ADB and iOS over WebDriverAgent.

Both executors wrap the injectable driver transports in ``drivers/android.py``
and ``drivers/wda.py`` with the same contract:

- **Gate first.** ``gate.classify`` runs before any transport call: ``BLOCK``
  never dispatches, ``CONFIRM`` needs an ``Approval``, and the mode allowlist
  applies before planning.
- **Dry-run by default.** ``ActuationMode.DRY_RUN`` records the planned action
  and dispatches nothing: no adb process, no HTTP request, no session.
- **Hash-only receipts.** Every path appends one ``phone_action`` record with
  fixed fields, ``command_sha256`` and artifact digests. Raw text, targets,
  exception messages and media never enter the receipt.
- **Hashed artifacts.** Screenshots, UI dumps and page sources are written to
  a content-addressed ``ArtifactStore`` (``<sha256>.<ext>``); receipts carry
  only ``{kind, sha256, bytes}``.
- **Typed outcomes.** ``timeout``, ``device_absent`` and ``error`` are distinct
  statuses, and a missing device or failing transport becomes an outcome with
  a receipt instead of a crash.

Semantic targeting is selector-free where possible: ``tap``/``type`` accept a
coordinate pair (normalized 0-1000), ``#N``/``ref:N`` from the last observation,
or an element name resolved from a fresh UI dump (Android) or page source (iOS).
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .approval_gate import approval_granted
from .devices import DeviceOutcome, PhoneAction
from .drivers.android import AdbError, AdbRunner, AndroidDriver, DUMP_PATH
from .drivers.wda import (
    HttpTransport,
    UrllibTransport,
    WdaClient,
    WdaError,
    WdaNotReady,
    parse_source_elements,
)
from .gate import Action, ActuationMode, GateDecision, classify, mode_allows
from .receipts import ReceiptLog

__all__ = [
    "AndroidPhoneExecutor",
    "Approval",
    "Artifact",
    "ArtifactStore",
    "DeviceAbsentError",
    "InvalidTargetError",
    "PhoneExecutorError",
    "PhoneOutcome",
    "PhoneTimeoutError",
    "SubprocessAdbRunner",
    "TargetNotFoundError",
    "UnsupportedActionError",
    "WdaPhoneExecutor",
]

_LIVE_MODES = frozenset({ActuationMode.BACKGROUND, ActuationMode.DRIVE})
_GATE_KINDS = {
    "tap": "click",
    "long_press": "long_press",
    "swipe": "scroll",
    "keyevent": "key",
    "type": "type",
    "launch": "api",
    "screenshot": "read",
    "observe": "read",
    "ui_dump": "read",
    "source": "read",
}
_ANDROID_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_IOS_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9][A-Za-z0-9_-]*)+$")
_KEYCODES = {
    "back": 4,
    "home": 3,
    "enter": 66,
    "menu": 82,
    "power": 26,
    "recent": 187,
    "volume_up": 24,
    "volume_down": 25,
}


# -- typed errors ------------------------------------------------------------


class PhoneExecutorError(RuntimeError):
    """Base class for phone executor transport failures."""


class DeviceAbsentError(PhoneExecutorError):
    """The device, daemon or binary needed for dispatch is not available."""


class PhoneTimeoutError(PhoneExecutorError):
    """A device command or transport request exceeded its timeout."""


class TargetNotFoundError(PhoneExecutorError):
    """A semantic target or element ref was not present in the observed tree."""


class UnsupportedActionError(ValueError):
    """The executor does not support this action kind."""


class InvalidTargetError(ValueError):
    """The action target or argument failed validation."""


@dataclass(frozen=True)
class Approval:
    """Human approval for a CONFIRM-gated action; ``granted=False`` refuses."""

    granted: bool = True
    note: str = ""


@dataclass(frozen=True)
class Artifact:
    """One hashed artifact on disk; ``receipt()`` is the receipt-safe view."""

    kind: str
    sha256: str
    size: int
    path: str
    media_type: str = ""

    def receipt(self) -> dict:
        return {"kind": self.kind, "sha256": self.sha256, "bytes": self.size}

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "sha256": self.sha256,
            "bytes": self.size,
            "path": self.path,
            "media_type": self.media_type,
        }


class ArtifactStore:
    """Content-addressed artifact directory keyed by SHA-256.

    With no ``root`` a temporary directory is created and owned; ``cleanup()``
    removes it. With a caller-supplied ``root`` only files this store wrote are
    removed. Nothing in the store is ever copied into a receipt.
    """

    def __init__(self, root: str | Path | None = None) -> None:
        self._owned = root is None
        if root is None:
            root = tempfile.mkdtemp(prefix="savvy-phone-")
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._created: set[Path] = set()

    def put(self, kind: str, data: bytes, extension: str,
            media_type: str = "") -> Artifact:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"artifact data must be bytes, got {type(data).__name__}")
        raw = bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        ext = extension.lstrip(".")
        path = self.root / (f"{digest}.{ext}" if ext else digest)
        if not path.exists():
            path.write_bytes(raw)
            self._created.add(path)
        return Artifact(kind=kind, sha256=digest, size=len(raw),
                        path=str(path), media_type=media_type)

    def cleanup(self) -> int:
        """Remove created artifacts; returns how many files were removed."""
        if self._owned:
            removed = 0
            if self.root.exists():
                removed = sum(1 for path in self.root.rglob("*") if path.is_file())
                shutil.rmtree(self.root, ignore_errors=True)
            self._created.clear()
            return removed
        removed = 0
        for path in list(self._created):
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            self._created.discard(path)
        return removed


@dataclass(frozen=True)
class PhoneOutcome:
    """One phone action's result: status, typed reason code, evidence, receipt."""

    status: str  # executed | dry_run | needs_approval | blocked | timeout | device_absent | error
    kind: str
    outcome: DeviceOutcome = DeviceOutcome.DONE
    reason: str = ""
    reason_code: str = ""
    result: Any = None
    command: str = ""
    artifacts: tuple[Artifact, ...] = ()
    receipt_hash: str = ""


# -- target / argument parsing ----------------------------------------------


def _parse_tap_target(target: str) -> tuple[str, Any]:
    text = (target or "").strip()
    if not text:
        raise InvalidTargetError("tap needs a target (name, ref or x,y)")
    if text.startswith("ref:"):
        rest = text[4:].strip()
        if not rest.isdigit():
            raise InvalidTargetError(f"invalid element ref {target!r}")
        return ("ref", int(rest))
    if text.startswith("#"):
        rest = text[1:].strip()
        if not rest.isdigit():
            raise InvalidTargetError(f"invalid element ref {target!r}")
        return ("ref", int(rest))
    parts = [part.strip() for part in text.split(",")]
    if len(parts) == 2 and all(part.isdigit() for part in parts):
        return ("coords", (int(parts[0]), int(parts[1])))
    return ("name", text)


def _preview_target(target: tuple[str, Any] | None) -> str:
    if target is None:
        return ""
    mode, value = target
    if mode == "coords":
        return f"{value[0]},{value[1]}"
    if mode == "ref":
        return f"ref={value}"
    return f"name={value}"


def _parse_swipe_target(target: str) -> tuple[int, int, int, int, int]:
    text = (target or "").strip()
    parts = [part.strip() for part in text.split(",")]
    if len(parts) not in (4, 5) or not all(
        part.lstrip("-").isdigit() and part != "" for part in parts
    ):
        raise InvalidTargetError("swipe target must be x1,y1,x2,y2[,duration_ms]")
    values = [int(part) for part in parts]
    duration = values[4] if len(values) == 5 else 300
    if duration < 0:
        raise InvalidTargetError("swipe duration must be non-negative")
    return values[0], values[1], values[2], values[3], duration


def _parse_keyevent(action: Action) -> tuple[int, str]:
    raw = (action.text or action.target or "").strip()
    if not raw:
        raise InvalidTargetError("keyevent needs a key name or numeric code")
    low = raw.lower()
    if low in _KEYCODES:
        return _KEYCODES[low], low
    if raw.isdigit() and int(raw) >= 0:
        return int(raw), raw
    raise InvalidTargetError(f"unsupported keyevent {raw!r}")


def _parse_launch(action: Action, pattern: re.Pattern[str], label: str) -> str:
    raw = (action.text or action.target or "").strip()
    if not raw:
        raise InvalidTargetError(f"launch needs a {label}")
    if not pattern.match(raw):
        raise InvalidTargetError(f"unsafe {label} {raw!r}")
    return raw


def _element_center(element: dict) -> tuple[int, int]:
    bounds = element.get("bounds")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise TargetNotFoundError("element has no bounds")
    x, y, width, height = (int(value) for value in bounds)
    return x + width // 2, y + height // 2


def _find_by_ref(elements: list[dict], ref: int) -> dict:
    for element in elements:
        if element.get("ref") == ref:
            return element
    raise TargetNotFoundError(f"element ref {ref} is not in the last observation")


def _find_by_name(elements: list[dict], name: str) -> dict:
    wanted = name.strip().casefold()
    for element in elements:
        if str(element.get("name", "")).strip().casefold() == wanted:
            return element
    raise TargetNotFoundError(f"no element named {name!r}")


def _gate_action(action: Action) -> Action:
    return Action(kind=_GATE_KINDS.get(action.kind, action.kind),
                  text=action.text, target=action.target)


def _command_hash(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8")).hexdigest() if command else ""


def _coerce_receipts(receipts: ReceiptLog | str | Path | None,
                     owned_dirs: list[Path]) -> ReceiptLog:
    if isinstance(receipts, ReceiptLog):
        return receipts
    if receipts is None:
        root = Path(tempfile.mkdtemp(prefix="savvy-phone-receipts-"))
        owned_dirs.append(root)
        return ReceiptLog(root / "receipts.jsonl")
    return ReceiptLog(receipts)


# -- base executor -----------------------------------------------------------


class _PhoneExecutorBase:
    """Shared gate -> plan -> dispatch -> receipt flow for phone executors."""

    supported_kinds: frozenset[str] = frozenset()

    def __init__(self, *, receipts: ReceiptLog | str | Path | None = None,
                 mode: ActuationMode = ActuationMode.DRY_RUN,
                 artifact_store: ArtifactStore | None = None,
                 log: Callable[[str], None] | list[str] | None = None) -> None:
        self.mode = ActuationMode(mode)
        self.log = log
        self._owned_receipt_dirs: list[Path] = []
        self.receipts = _coerce_receipts(receipts, self._owned_receipt_dirs)
        self._owned_artifacts = artifact_store is None
        self.artifacts = artifact_store if artifact_store is not None else ArtifactStore()
        self.history: list[PhoneOutcome] = []
        self.planned: list[dict] = []
        self._elements: list[dict] = []

    @property
    def receipt_path(self) -> Path:
        return self.receipts.path

    # -- public -----------------------------------------------------------
    def act(self, action: Action, approval: Approval | None = None) -> PhoneOutcome:
        """Gate, plan or perform one phone action; failures become outcomes."""
        if not isinstance(action, Action):
            raise TypeError(f"action must be gate.Action, got {type(action).__name__}")
        gate_action = _gate_action(action)
        _risk, decision, gate_reason = classify(gate_action)
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", action, reason=gate_reason,
                                reason_code="gate_blocked",
                                outcome=DeviceOutcome.LAUNCH_REFUSED)
        approved = approval_granted(approval, gate_action)
        if decision is GateDecision.CONFIRM and not approved:
            return self._finish("needs_approval", action,
                                reason=f"{gate_reason}; pass an Approval",
                                reason_code="needs_approval",
                                outcome=DeviceOutcome.NEEDS_HANDOVER)
        if not mode_allows(self.mode, gate_action):
            return self._finish("blocked", action,
                                reason=f"mode {self.mode.value} forbids {action.kind}",
                                reason_code="mode_forbidden",
                                outcome=DeviceOutcome.UNSUPPORTED)
        if action.kind not in self.supported_kinds:
            return self._finish("blocked", action,
                                reason=f"unsupported action kind {action.kind!r}",
                                reason_code="unsupported_action",
                                outcome=DeviceOutcome.UNSUPPORTED)
        try:
            plan = self._plan(action)
        except UnsupportedActionError as exc:
            return self._finish("blocked", action, reason=str(exc),
                                reason_code="unsupported_action",
                                outcome=DeviceOutcome.UNSUPPORTED)
        except InvalidTargetError as exc:
            return self._finish("blocked", action, reason=str(exc),
                                reason_code="invalid_target",
                                outcome=DeviceOutcome.UNSUPPORTED)
        if self.mode not in _LIVE_MODES:
            self.planned.append(plan)
            return self._finish("dry_run", action,
                                reason=f"{self.mode.value}: nothing dispatched",
                                reason_code="dry_run", command=plan["preview"])
        try:
            result, artifacts, command = self._execute(action, plan)
        except Exception as exc:  # fail closed: a device error is an outcome
            status, code, outcome = self._error_outcome(exc)
            return self._finish(status, action,
                                reason=f"{type(exc).__name__}: {exc}",
                                reason_code=code, outcome=outcome,
                                command=plan.get("preview", ""))
        return self._finish("executed", action, reason="dispatched",
                            reason_code="dispatched", result=result,
                            command=command, artifacts=artifacts)

    def cleanup(self) -> int:
        """Remove artifacts created by this executor; clears the observed table."""
        self._elements = []
        return self.artifacts.cleanup()

    def close(self) -> None:
        """Release owned temp resources; caller-supplied stores/logs persist."""
        self._elements = []
        if self._owned_artifacts:
            self.artifacts.cleanup()
        for root in self._owned_receipt_dirs:
            shutil.rmtree(root, ignore_errors=True)
        self._owned_receipt_dirs.clear()

    def __enter__(self) -> "_PhoneExecutorBase":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- subclass hooks ---------------------------------------------------
    def _plan(self, action: Action) -> dict:
        raise NotImplementedError

    def _execute(self, action: Action, plan: dict) -> tuple[Any, list[Artifact], str]:
        raise NotImplementedError

    # -- internals --------------------------------------------------------
    @staticmethod
    def _error_outcome(exc: BaseException) -> tuple[str, str, DeviceOutcome]:
        text = str(exc).lower()
        if isinstance(exc, (PhoneTimeoutError, TimeoutError)) or (
            isinstance(exc, WdaNotReady) and "timed out" in text
        ):
            return "timeout", "timeout", DeviceOutcome.UNSUPPORTED
        if isinstance(exc, (DeviceAbsentError, WdaNotReady)) or (
            isinstance(exc, AdbError)
            and ("device not found" in text or "no devices" in text)
        ):
            return "device_absent", "device_absent", DeviceOutcome.UNSUPPORTED
        if isinstance(exc, TargetNotFoundError):
            return "error", "target_not_found", DeviceOutcome.UNSUPPORTED
        return "error", "transport_error", DeviceOutcome.UNSUPPORTED

    def _finish(self, status: str, action: Action, *,
                outcome: DeviceOutcome = DeviceOutcome.DONE, reason: str = "",
                reason_code: str = "", result: Any = None,
                command: str = "",
                artifacts: list[Artifact] | tuple[Artifact, ...] = ()) -> PhoneOutcome:
        artifact_tuple = tuple(artifacts)
        payload = {
            "status": status,
            "kind": action.kind,
            "mode": self.mode.value,
            "reason": reason_code,
            "command_sha256": _command_hash(command),
            "artifacts": [artifact.receipt() for artifact in artifact_tuple],
        }
        record = self.receipts.append("phone_action", payload)
        outcome_record = PhoneOutcome(
            status=status, kind=action.kind, outcome=outcome, reason=reason,
            reason_code=reason_code, result=result, command=command,
            artifacts=artifact_tuple, receipt_hash=record["hash"],
        )
        self.history.append(outcome_record)
        self._log(f"{status} {action.kind}: {reason_code}")
        return outcome_record

    def _log(self, message: str) -> None:
        if self.log is None:
            return
        if callable(self.log):
            self.log(message)
        else:
            self.log.append(message)


# -- Android executor --------------------------------------------------------


class SubprocessAdbRunner:
    """Default ``AdbRunner``: argv-only subprocess with a bounded timeout.

    Missing adb becomes ``DeviceAbsentError`` and an expired command becomes
    ``PhoneTimeoutError``, both typed so the executor can report them honestly.
    """

    def __init__(self, timeout_s: float = 30.0) -> None:
        self.timeout_s = float(timeout_s)

    def run(self, argv: list[str]) -> tuple[int, bytes]:
        try:
            completed = subprocess.run(
                [str(arg) for arg in argv],
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DeviceAbsentError(f"adb binary not found: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PhoneTimeoutError(f"adb command timed out after {self.timeout_s}s") from exc
        except OSError as exc:
            raise PhoneExecutorError(f"adb launch failed: {exc}") from exc
        return int(completed.returncode), bytes(completed.stdout or b"")


class AndroidPhoneExecutor(_PhoneExecutorBase):
    """Gate-first Android executor over an injectable ``AdbRunner``."""

    supported_kinds = frozenset({
        "tap", "long_press", "swipe", "type", "keyevent", "screenshot", "observe",
        "ui_dump", "launch",
    })

    def __init__(self, runner: AdbRunner | None = None, *,
                 serial: str | None = None, width: int = 1080, height: int = 2400,
                 receipts: ReceiptLog | str | Path | None = None,
                 mode: ActuationMode = ActuationMode.DRY_RUN,
                 artifact_store: ArtifactStore | None = None,
                 log: Callable[[str], None] | list[str] | None = None) -> None:
        super().__init__(receipts=receipts, mode=mode,
                         artifact_store=artifact_store, log=log)
        self.runner = runner if runner is not None else SubprocessAdbRunner()
        self.driver = AndroidDriver(self.runner, serial=serial, width=width, height=height)

    # -- planning (pure; never touches the transport) ---------------------
    def _plan(self, action: Action) -> dict:
        kind = action.kind
        if kind in ("observe", "ui_dump"):
            return {"kind": kind, "preview": f"shell uiautomator dump {DUMP_PATH}"}
        if kind == "screenshot":
            return {"kind": kind, "preview": "exec-out screencap -p"}
        if kind == "tap":
            target = _parse_tap_target(action.target)
            if target[0] == "coords":
                preview = PhoneAction("tap", rx=target[1][0], ry=target[1][1]).to_adb(
                    self.driver.width, self.driver.height)
            else:
                preview = f"input tap {_preview_target(target)}"
            return {"kind": kind, "target": target, "preview": preview}
        if kind == "long_press":
            target = _parse_tap_target(action.target)
            if target[0] == "coords":
                preview = PhoneAction("long_press", rx=target[1][0],
                                      ry=target[1][1], duration_ms=600).to_adb(
                    self.driver.width, self.driver.height)
            else:
                preview = f"input swipe {_preview_target(target)} (long press)"
            return {"kind": kind, "target": target, "preview": preview}
        if kind == "type":
            if not action.text:
                raise InvalidTargetError("type needs text")
            target = _parse_tap_target(action.target) if (action.target or "").strip() else None
            type_cmd = PhoneAction("type", text=action.text).to_adb(
                self.driver.width, self.driver.height)
            preview = (f"input tap {_preview_target(target)}; " if target else "") + type_cmd
            return {"kind": kind, "text": action.text, "target": target,
                    "preview": preview}
        if kind == "swipe":
            rx1, ry1, rx2, ry2, duration = _parse_swipe_target(action.target)
            preview = PhoneAction("swipe", rx=rx1, ry=ry1, rx2=rx2, ry2=ry2,
                                  duration_ms=duration).to_adb(
                self.driver.width, self.driver.height)
            return {"kind": kind, "swipe": (rx1, ry1, rx2, ry2, duration),
                    "preview": preview}
        if kind == "keyevent":
            code, name = _parse_keyevent(action)
            return {"kind": kind, "keycode": code, "keyname": name,
                    "preview": f"input keyevent {code}"}
        if kind == "launch":
            package = _parse_launch(action, _ANDROID_PACKAGE_RE, "package id")
            preview = PhoneAction("launch", text=package).to_adb(
                self.driver.width, self.driver.height)
            return {"kind": kind, "package": package, "preview": preview}
        raise UnsupportedActionError(f"unsupported action kind {kind!r}")

    # -- live dispatch -----------------------------------------------------
    def _execute(self, action: Action, plan: dict) -> tuple[Any, list[Artifact], str]:
        kind = action.kind
        if kind in ("observe", "ui_dump"):
            xml = self.driver.ui_dump()
            artifact = self.artifacts.put("ui_dump", xml.encode("utf-8"), "xml",
                                          "application/xml")
            elements = self.driver.elements(xml)
            self._elements = elements
            result = {"count": len(elements), "elements": elements,
                      "artifact": artifact.to_dict()}
            return result, [artifact], f"shell uiautomator dump {DUMP_PATH}"
        if kind == "screenshot":
            data = self.driver.screenshot()
            artifact = self.artifacts.put("screenshot", data, "png", "image/png")
            return {"artifact": artifact.to_dict()}, [artifact], "exec-out screencap -p"
        if kind == "tap":
            artifacts: list[Artifact] = []
            command = self._tap(action.target, artifacts)
            return {"target": _preview_target(_parse_tap_target(action.target))}, artifacts, command
        if kind == "long_press":
            artifacts = []
            command = self._long_press(action.target, artifacts)
            return {"target": _preview_target(_parse_tap_target(action.target))}, \
                artifacts, command
        if kind == "type":
            artifacts = []
            fragments: list[str] = []
            if plan["target"] is not None:
                fragments.append(self._tap(action.target, artifacts))
            self.driver.type_text(plan["text"])
            type_cmd = PhoneAction("type", text=plan["text"]).to_adb(
                self.driver.width, self.driver.height)
            fragments.append(type_cmd)
            return {"chars": len(plan["text"]), "focused": plan["target"] is not None}, \
                artifacts, "; ".join(fragments)
        if kind == "swipe":
            rx1, ry1, rx2, ry2, duration = plan["swipe"]
            self.driver.swipe(rx1, ry1, rx2, ry2, duration_ms=duration)
            command = PhoneAction("swipe", rx=rx1, ry=ry1, rx2=rx2, ry2=ry2,
                                  duration_ms=duration).to_adb(
                self.driver.width, self.driver.height)
            return {"duration_ms": duration}, [], command
        if kind == "keyevent":
            code, name = plan["keycode"], plan["keyname"]
            if name == "back":
                self.driver.back()
            elif name == "home":
                self.driver.home()
            else:
                self.driver.keyevent(code)
            return {"keyevent": code}, [], f"input keyevent {code}"
        if kind == "launch":
            package = plan["package"]
            self.driver.launch(package)
            command = PhoneAction("launch", text=package).to_adb(
                self.driver.width, self.driver.height)
            return {"package": package}, [], command
        raise UnsupportedActionError(f"unsupported action kind {kind!r}")

    def _tap(self, target_text: str, artifacts: list[Artifact]) -> str:
        mode, value = _parse_tap_target(target_text)
        if mode == "coords":
            rx, ry = value
            self.driver.tap(rx, ry)
            return PhoneAction("tap", rx=rx, ry=ry).to_adb(
                self.driver.width, self.driver.height)
        if mode == "ref":
            element = _find_by_ref(self._elements, value)
            cx, cy = _element_center(element)
            self.driver.tap_pixels(cx, cy)
            return f"input tap {cx} {cy}"
        xml = self.driver.ui_dump()
        artifact = self.artifacts.put("ui_dump", xml.encode("utf-8"), "xml",
                                      "application/xml")
        artifacts.append(artifact)
        elements = self.driver.elements(xml)
        self._elements = elements
        element = _find_by_name(elements, value)
        cx, cy = _element_center(element)
        self.driver.tap_pixels(cx, cy)
        return f"input tap {cx} {cy}"

    def _long_press(self, target_text: str, artifacts: list[Artifact]) -> str:
        mode, value = _parse_tap_target(target_text)
        if mode == "coords":
            rx, ry = value
            self.driver.long_press(rx, ry)
            return PhoneAction("long_press", rx=rx, ry=ry, duration_ms=600).to_adb(
                self.driver.width, self.driver.height)
        if mode == "ref":
            element = _find_by_ref(self._elements, value)
            cx, cy = _element_center(element)
            self.driver.long_press_pixels(cx, cy)
            return f"input swipe {cx} {cy} {cx} {cy} 600"
        xml = self.driver.ui_dump()
        artifact = self.artifacts.put("ui_dump", xml.encode("utf-8"), "xml",
                                      "application/xml")
        artifacts.append(artifact)
        elements = self.driver.elements(xml)
        self._elements = elements
        element = _find_by_name(elements, value)
        cx, cy = _element_center(element)
        self.driver.long_press_pixels(cx, cy)
        return f"input swipe {cx} {cy} {cx} {cy} 600"


# -- iOS WebDriverAgent executor --------------------------------------------


class WdaPhoneExecutor(_PhoneExecutorBase):
    """Gate-first iOS executor over an injectable WDA ``HttpTransport``."""

    supported_kinds = frozenset({
        "tap", "long_press", "swipe", "type", "screenshot", "observe", "source",
        "launch", "home", "back",
    })

    def __init__(self, transport: HttpTransport | None = None, *,
                 session_id: str | None = None,
                 receipts: ReceiptLog | str | Path | None = None,
                 mode: ActuationMode = ActuationMode.DRY_RUN,
                 artifact_store: ArtifactStore | None = None,
                 log: Callable[[str], None] | list[str] | None = None) -> None:
        super().__init__(receipts=receipts, mode=mode,
                         artifact_store=artifact_store, log=log)
        self.transport = transport if transport is not None else UrllibTransport()
        self.session_id = session_id

    # -- planning (pure; never touches the transport) ---------------------
    def _plan(self, action: Action) -> dict:
        kind = action.kind
        if kind in ("observe", "source"):
            return {"kind": kind, "preview": "wda GET source"}
        if kind == "screenshot":
            return {"kind": kind, "preview": "wda GET screenshot"}
        if kind == "tap":
            target = _parse_tap_target(action.target)
            return {"kind": kind, "target": target,
                    "preview": f"wda tap {_preview_target(target)}"}
        if kind == "type":
            if not action.text:
                raise InvalidTargetError("type needs text")
            target = _parse_tap_target(action.target) if (action.target or "").strip() else None
            focus = f"wda tap {_preview_target(target)}; " if target else ""
            return {"kind": kind, "text": action.text, "target": target,
                    "preview": f"{focus}wda keys <{len(action.text)} chars>"}
        if kind == "long_press":
            target = _parse_tap_target(action.target)
            return {"kind": kind, "target": target,
                    "preview": f"wda hold {_preview_target(target)}"}
        if kind == "swipe":
            rx1, ry1, rx2, ry2, duration = _parse_swipe_target(action.target)
            return {"kind": kind, "swipe": (rx1, ry1, rx2, ry2, duration),
                    "preview": f"wda drag {rx1},{ry1}->{rx2},{ry2} ms={duration}"}
        if kind == "launch":
            bundle = _parse_launch(action, _IOS_BUNDLE_RE, "bundle id")
            return {"kind": kind, "bundle_id": bundle,
                    "preview": f"wda launch {bundle}"}
        if kind in ("home", "back"):
            if action.text.strip() or action.target.strip():
                raise InvalidTargetError(f"{kind} takes no text or target")
            preview = ("wda home" if kind == "home" else
                       "wda back (best-effort left-edge swipe)")
            return {"kind": kind, "preview": preview}
        raise UnsupportedActionError(f"unsupported action kind {kind!r}")

    # -- live dispatch -----------------------------------------------------
    def _client(self) -> WdaClient:
        if self.session_id is None:
            response = self.transport.request("POST", "/session", {"capabilities": {}})
            value = response.get("value") if isinstance(response, dict) else None
            sid = value.get("sessionId") if isinstance(value, dict) else None
            if sid is None and isinstance(response, dict):
                sid = response.get("sessionId")
            if not isinstance(sid, str) or not sid:
                raise PhoneExecutorError("WDA /session response has no sessionId")
            self.session_id = sid
        return WdaClient(self.transport, self.session_id)

    def _execute(self, action: Action, plan: dict) -> tuple[Any, list[Artifact], str]:
        client = self._client()
        sid = self.session_id
        kind = action.kind
        if kind in ("observe", "source"):
            xml = client.source()
            artifact = self.artifacts.put("page_source", xml.encode("utf-8"), "xml",
                                          "application/xml")
            elements = parse_source_elements(xml)
            self._elements = elements
            result = {"count": len(elements), "elements": elements,
                      "artifact": artifact.to_dict()}
            return result, [artifact], f"wda GET /session/{sid}/source"
        if kind == "screenshot":
            data = client.screenshot()
            artifact = self.artifacts.put("screenshot", data, "png", "image/png")
            return {"artifact": artifact.to_dict()}, [artifact], \
                f"wda GET /session/{sid}/screenshot"
        if kind == "tap":
            artifacts: list[Artifact] = []
            command, detail = self._tap(client, action.target, artifacts)
            return detail, artifacts, command
        if kind == "long_press":
            artifacts = []
            command, detail = self._long_press(client, action.target, artifacts)
            return detail, artifacts, command
        if kind == "type":
            artifacts = []
            fragments: list[str] = []
            if plan["target"] is not None:
                command, _detail = self._tap(client, action.target, artifacts)
                fragments.append(command)
            client.type_text(plan["text"])
            fragments.append(f"wda POST /session/{sid}/wda/keys")
            return {"chars": len(plan["text"]), "focused": plan["target"] is not None}, \
                artifacts, "; ".join(fragments)
        if kind == "swipe":
            rx1, ry1, rx2, ry2, duration = plan["swipe"]
            client.swipe(rx1, ry1, rx2, ry2, duration_ms=duration)
            return {"duration_ms": duration}, [], \
                f"wda POST /session/{sid}/wda/dragfromandto"
        if kind == "launch":
            bundle = plan["bundle_id"]
            client.launch_app(bundle)
            return {"bundle_id": bundle}, [], \
                f"wda POST /session/{sid}/wda/apps/launch"
        if kind == "home":
            client.home()
            return {"navigation": "home"}, [], f"wda POST /session/{sid}/wda/pressButton"
        if kind == "back":
            client.back()
            return {"navigation": "back", "gesture": "left-edge-swipe",
                    "semantics": "best_effort"}, [], \
                f"wda POST /session/{sid}/wda/dragfromandto"
        raise UnsupportedActionError(f"unsupported action kind {kind!r}")

    def _tap(self, client: WdaClient, target_text: str,
             artifacts: list[Artifact]) -> tuple[str, dict]:
        sid = self.session_id
        mode, value = _parse_tap_target(target_text)
        if mode == "coords":
            rx, ry = value
            client.tap(rx, ry)
            return f"wda POST /session/{sid}/wda/tap/0 rx={rx} ry={ry}", \
                {"target": _preview_target((mode, value))}
        if mode == "ref":
            element = _find_by_ref(self._elements, value)
            cx, cy = _element_center(element)
            client.tap_point(cx, cy)
            return f"wda POST /session/{sid}/wda/tap/0 x={cx} y={cy}", \
                {"target": _preview_target((mode, value))}
        xml = client.source()
        artifact = self.artifacts.put("page_source", xml.encode("utf-8"), "xml",
                                      "application/xml")
        artifacts.append(artifact)
        elements = parse_source_elements(xml)
        self._elements = elements
        element = _find_by_name(elements, value)
        cx, cy = _element_center(element)
        client.tap_point(cx, cy)
        return f"wda POST /session/{sid}/wda/tap/0 x={cx} y={cy}", \
            {"target": _preview_target((mode, value))}

    def _long_press(self, client: WdaClient, target_text: str,
                    artifacts: list[Artifact]) -> tuple[str, dict]:
        sid = self.session_id
        mode, value = _parse_tap_target(target_text)
        if mode == "coords":
            rx, ry = value
            client.long_press(rx, ry)
            return f"wda POST /session/{sid}/actions rx={rx} ry={ry} hold", \
                {"target": _preview_target((mode, value))}
        if mode == "ref":
            element = _find_by_ref(self._elements, value)
            cx, cy = _element_center(element)
            client.long_press_point(cx, cy)
            return f"wda POST /session/{sid}/actions x={cx} y={cy} hold", \
                {"target": _preview_target((mode, value))}
        xml = client.source()
        artifact = self.artifacts.put("page_source", xml.encode("utf-8"), "xml",
                                      "application/xml")
        artifacts.append(artifact)
        elements = parse_source_elements(xml)
        self._elements = elements
        element = _find_by_name(elements, value)
        cx, cy = _element_center(element)
        client.long_press_point(cx, cy)
        return f"wda POST /session/{sid}/actions x={cx} y={cy} hold", \
            {"target": _preview_target((mode, value))}
