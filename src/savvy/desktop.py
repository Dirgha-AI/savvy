"""Desktop executor plug: one injectable contract for desktop control (S1).

A desktop backend is a plug: it reports honest :class:`DesktopCapabilities`,
observes the screen as element rows, locates a target, performs an action and
can read the result back through a hook. Savvy core never imports a desktop
runtime: probes and drivers import optional libraries lazily and a missing
library, a wrong platform or a missing graphical display is reported as
``available=False`` with a reason instead of a silent fallback.

Backends shipped here:

* accessibility-first adapters: Windows UIA (optional ``pywinauto`` probe),
  macOS AX (optional ``pyobjc`` ApplicationServices probe) and Linux AT-SPI
  (display plus ``pyatspi``/``gi`` Atspi probe);
* a pixel input fallback (optional ``pyautogui`` probe);
* ``auto`` which picks the first available adapter for the current platform;
* ``fake`` which is deterministic, needs no OS and is the test backend.

The dry-run invariant is enforced by :class:`DesktopRunner`: a dry-run run and
a live run of the same :class:`DesktopTask` produce the same canonical action
sequence; only dispatch (and the receipt status that records it) differs.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import platform
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from .gate import Action, ActuationMode, GateDecision, classify, mode_allows
from .locate import Element
from .receipts import ReceiptLog, timing_payload

#: Pointer/keyboard actions that mutate or inject input.
INPUT_ACTIONS = ("click", "type", "key", "scroll", "drag")
#: Observation, timing and read-back actions.
CONTROL_ACTIONS = ("wait", "observe", "locate", "readback")
#: Every action kind the desktop executor contract covers.
DESKTOP_ACTIONS = INPUT_ACTIONS + CONTROL_ACTIONS
#: Actions that mutate state and therefore trigger a live read-back.
WRITE_KINDS = frozenset(INPUT_ACTIONS)
#: Backend slugs understood by :func:`probe_desktop`.
BACKENDS = ("windows-uia", "macos-ax", "linux-atspi", "pyautogui")


class DesktopError(RuntimeError):
    """Base error for the desktop executor plug."""


class DesktopUnavailable(DesktopError):
    """The backend is not available on this host; the reason says why."""


class DesktopActionError(DesktopError):
    """A desktop action is malformed or failed; callers fail closed."""


# -- data model ------------------------------------------------------------

def _as_optional_int(value: object, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be an integer, got {value!r}")
    return value


def _as_str(value: object, what: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class DesktopAction:
    """One desktop step: coordinates, text, target, role and timing fields."""

    kind: str
    x: int | None = None
    y: int | None = None
    to_x: int | None = None
    to_y: int | None = None
    text: str = ""
    target: str = ""
    role: str = ""
    amount: int = 0
    duration_ms: int = 0
    element_ref: int | None = None

    def to_dict(self) -> dict:
        """Canonical dict used for plans, diffs and hashing."""
        return {
            "kind": self.kind,
            "x": self.x,
            "y": self.y,
            "to_x": self.to_x,
            "to_y": self.to_y,
            "text": self.text,
            "target": self.target,
            "role": self.role,
            "amount": self.amount,
            "duration_ms": self.duration_ms,
            "element_ref": self.element_ref,
        }

    @classmethod
    def from_dict(cls, data: object) -> "DesktopAction":
        """Parse one action; unknown or malformed fields fail closed."""
        if not isinstance(data, dict):
            raise ValueError(f"desktop action must be an object, got {type(data).__name__}")
        allowed = set(cls.__dataclass_fields__)
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unknown desktop action fields: {sorted(unknown)}")
        kind = data.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("desktop action needs a non-empty kind")
        try:
            return cls(
                kind=kind.strip(),
                x=_as_optional_int(data.get("x"), "x"),
                y=_as_optional_int(data.get("y"), "y"),
                to_x=_as_optional_int(data.get("to_x"), "to_x"),
                to_y=_as_optional_int(data.get("to_y"), "to_y"),
                text=_as_str(data.get("text"), "text"),
                target=_as_str(data.get("target"), "target"),
                role=_as_str(data.get("role"), "role"),
                amount=_as_optional_int(data.get("amount"), "amount") or 0,
                duration_ms=_as_optional_int(data.get("duration_ms"), "duration_ms") or 0,
                element_ref=_as_optional_int(data.get("element_ref"), "element_ref"),
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def validate_action(action: object) -> None:
    """Reject a malformed action before the gate or a backend sees it."""
    if not isinstance(action, DesktopAction):
        raise DesktopActionError(
            f"expected DesktopAction, got {type(action).__name__}")
    if action.kind not in DESKTOP_ACTIONS:
        raise DesktopActionError(f"unknown desktop action kind {action.kind!r}")
    if action.kind == "click":
        if action.x is None and action.y is None and not action.target and action.element_ref is None:
            raise DesktopActionError("click needs x/y coordinates, a target or an element_ref")
        if (action.x is None) != (action.y is None):
            raise DesktopActionError("click needs both x and y when using coordinates")
    elif action.kind == "type":
        if not action.text:
            raise DesktopActionError("type needs non-empty text")
    elif action.kind == "key":
        if not action.text:
            raise DesktopActionError("key needs a non-empty key name")
    elif action.kind == "scroll":
        if action.amount == 0:
            raise DesktopActionError("scroll needs a non-zero amount")
    elif action.kind == "drag":
        if None in (action.x, action.y, action.to_x, action.to_y):
            raise DesktopActionError("drag needs x, y, to_x and to_y")
    elif action.kind == "wait":
        if action.duration_ms < 0:
            raise DesktopActionError("wait duration_ms must be non-negative")
    elif action.kind == "locate":
        if not (action.target or action.text):
            raise DesktopActionError("locate needs a target query")
    elif action.kind == "readback":
        if not (action.target or action.text):
            raise DesktopActionError("readback needs a target or expected text")


@dataclass(frozen=True)
class DesktopCapabilities:
    """Honest availability and supported actions for one desktop backend."""

    backend: str
    platform: str
    available: bool
    reason: str = ""
    accessibility: bool = False
    input: bool = False
    readback: bool = False
    actions: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "platform": self.platform,
            "available": self.available,
            "reason": self.reason,
            "accessibility": self.accessibility,
            "input": self.input,
            "readback": self.readback,
            "actions": list(self.actions),
        }


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of an optional-dependency/platform probe."""

    available: bool
    reason: str
    library: str = ""


@dataclass(frozen=True)
class ReadbackResult:
    """What a read-back hook observed versus what the action expected."""

    ok: bool
    expected: str = ""
    observed: str = ""
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "expected": self.expected,
            "observed": self.observed,
            "reason": self.reason,
        }


@dataclass
class DesktopResult:
    """One dispatched or planned step."""

    ok: bool
    status: str  # executed | dry_run | blocked | needs_approval | not_found | readback_failed | unavailable
    action: DesktopAction
    backend: str
    dispatched: bool = False
    detail: str = ""
    element_ref: int | None = None
    readback: ReadbackResult | None = None
    receipt_hash: str = ""


@dataclass(frozen=True)
class DesktopTask:
    """A named sequence of desktop steps."""

    name: str
    steps: tuple[DesktopAction, ...]
    approved: bool = False

    @classmethod
    def from_dict(cls, data: object) -> "DesktopTask":
        if not isinstance(data, dict):
            raise ValueError(f"desktop task must be an object, got {type(data).__name__}")
        unknown = set(data) - {"name", "steps", "approved"}
        if unknown:
            raise ValueError(f"unknown desktop task fields: {sorted(unknown)}")
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("desktop task needs a non-empty name")
        steps_raw = data.get("steps")
        if not isinstance(steps_raw, list) or not steps_raw:
            raise ValueError(f"task {name!r} needs a non-empty steps list")
        approved = data.get("approved", False)
        if not isinstance(approved, bool):
            raise ValueError(f"task {name!r} approved must be a boolean")
        return cls(
            name=name.strip(),
            steps=tuple(DesktopAction.from_dict(step) for step in steps_raw),
            approved=approved,
        )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "steps": [step.to_dict() for step in self.steps],
            "approved": self.approved,
        }


def load_tasks(path: str | Path) -> list[DesktopTask]:
    """Load a JSON task fixture (a list or an object with a ``tasks`` list)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks_raw = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(tasks_raw, list):
        raise ValueError("desktop task fixture must hold a list of tasks")
    return [DesktopTask.from_dict(item) for item in tasks_raw]


@dataclass
class TaskOutcome:
    """Result of running one task in dry-run or live mode."""

    task: str
    mode: str
    backend: str
    available: bool
    ok: bool
    reason: str = ""
    results: list[DesktopResult] = field(default_factory=list)
    plan: list[dict] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    dispatched: list[dict] = field(default_factory=list)
    readbacks: list[ReadbackResult] = field(default_factory=list)
    receipt_hashes: list[str] = field(default_factory=list)
    plan_sha256: str = ""

    def audit(self) -> dict:
        """JSON-safe audit trail: hashes and fixed fields only, no raw text."""
        return {
            "task": self.task,
            "mode": self.mode,
            "backend": self.backend,
            "available": self.available,
            "ok": self.ok,
            "reason": self.reason,
            "plan_sha256": self.plan_sha256,
            "steps": [
                {
                    "index": index,
                    "kind": result.action.kind,
                    "status": result.status,
                    "dispatched": result.dispatched,
                    "action_sha256": result.action.sha256(),
                    "readback_ok": (result.readback.ok if result.readback is not None else None),
                    "receipt_hash": result.receipt_hash,
                }
                for index, result in enumerate(self.results)
            ],
            "readbacks": [readback.as_dict() for readback in self.readbacks],
            "receipt_hashes": list(self.receipt_hashes),
        }


# -- availability probes ---------------------------------------------------

def detect_platform(platform_name: str | None = None) -> str:
    return platform_name if platform_name is not None else platform.system()


def _has_display(platform_name: str, env: Mapping[str, str]) -> bool:
    if platform_name == "Linux":
        return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    return True


def probe_pywinauto(*, platform_name: str | None = None,
                    env: Mapping[str, str] | None = None,
                    importer: Callable[[str], Any] | None = None) -> ProbeResult:
    """Probe optional pywinauto (Windows UIA adapter)."""
    host = detect_platform(platform_name)
    if host != "Windows":
        return ProbeResult(False, f"pywinauto requires Windows (host is {host})", "pywinauto")
    load = importer or importlib.import_module
    try:
        load("pywinauto")
    except Exception as exc:
        return ProbeResult(
            False,
            "pywinauto not installed or not importable "
            f"({type(exc).__name__}); optional: pip install pywinauto",
            "pywinauto",
        )
    return ProbeResult(True, "pywinauto UIA backend available", "pywinauto")


def probe_pyobjc_ax(*, platform_name: str | None = None,
                    env: Mapping[str, str] | None = None,
                    importer: Callable[[str], Any] | None = None) -> ProbeResult:
    """Probe optional pyobjc ApplicationServices (macOS AX adapter)."""
    host = detect_platform(platform_name)
    if host != "Darwin":
        return ProbeResult(False, f"macOS Accessibility requires macOS (host is {host})",
                           "ApplicationServices")
    load = importer or importlib.import_module
    try:
        load("ApplicationServices")
    except Exception as exc:
        return ProbeResult(
            False,
            "pyobjc ApplicationServices (AXUIElement) not installed or not importable "
            f"({type(exc).__name__}); optional: pip install pyobjc-framework-ApplicationServices",
            "ApplicationServices",
        )
    return ProbeResult(True, "pyobjc Accessibility (AXUIElement) available", "ApplicationServices")


def probe_atspi(*, platform_name: str | None = None,
                env: Mapping[str, str] | None = None,
                importer: Callable[[str], Any] | None = None) -> ProbeResult:
    """Probe Linux AT-SPI bindings and a graphical display."""
    host = detect_platform(platform_name)
    if host != "Linux":
        return ProbeResult(False, f"AT-SPI requires Linux (host is {host})", "atspi")
    environment = os.environ if env is None else env
    if not _has_display(host, environment):
        return ProbeResult(False, "no graphical display (DISPLAY/WAYLAND_DISPLAY unset)",
                           "atspi")
    load = importer or importlib.import_module
    try:
        load("pyatspi")
        return ProbeResult(True, "AT-SPI available via pyatspi", "pyatspi")
    except Exception:
        pass
    try:
        gi = load("gi")
        require_version = getattr(gi, "require_version", None)
        if callable(require_version):
            require_version("Atspi", "2.0")
        load("gi.repository.Atspi")
        return ProbeResult(True, "AT-SPI available via gi Atspi", "gi")
    except Exception as exc:
        return ProbeResult(
            False,
            "AT-SPI bindings not installed or not importable "
            f"({type(exc).__name__}); optional: pyatspi or python3-gi + gir1.2-atspi-2.0",
            "atspi",
        )


def probe_pyautogui(*, platform_name: str | None = None,
                    env: Mapping[str, str] | None = None,
                    importer: Callable[[str], Any] | None = None) -> ProbeResult:
    """Probe optional pyautogui pixel input fallback (and display on Linux)."""
    host = detect_platform(platform_name)
    environment = os.environ if env is None else env
    if host == "Linux" and not _has_display(host, environment):
        return ProbeResult(False, "no graphical display (DISPLAY/WAYLAND_DISPLAY unset)",
                           "pyautogui")
    load = importer or importlib.import_module
    try:
        load("pyautogui")
    except Exception as exc:
        return ProbeResult(
            False,
            "pyautogui not installed or not importable "
            f"({type(exc).__name__}); optional: pip install pyautogui",
            "pyautogui",
        )
    return ProbeResult(True, "pyautogui input fallback available", "pyautogui")


_PROBES: dict[str, Callable[..., ProbeResult]] = {
    "windows-uia": probe_pywinauto,
    "macos-ax": probe_pyobjc_ax,
    "linux-atspi": probe_atspi,
    "pyautogui": probe_pyautogui,
}


def probe_desktop(backend: str, *, platform_name: str | None = None,
                  env: Mapping[str, str] | None = None,
                  importer: Callable[[str], Any] | None = None) -> ProbeResult:
    """Probe one named desktop backend; unknown names fail closed."""
    probe = _PROBES.get(backend)
    if probe is None:
        raise ValueError(f"unknown desktop backend {backend!r}; known: {sorted(_PROBES)}")
    return probe(platform_name=platform_name, env=env, importer=importer)


def probe_all(*, platform_name: str | None = None,
              env: Mapping[str, str] | None = None,
              importer: Callable[[str], Any] | None = None) -> dict[str, dict]:
    """Honest availability report for every backend (no imports of missing libs)."""
    report: dict[str, dict] = {}
    for name in BACKENDS:
        result = probe_desktop(name, platform_name=platform_name, env=env, importer=importer)
        report[name] = {
            "available": result.available,
            "reason": result.reason,
            "library": result.library,
        }
    return report


# -- shared helpers --------------------------------------------------------

def locate_in_rows(rows: Sequence[object], query: str,
                   role: str | None = None) -> Element | None:
    """First enabled, onscreen element matching query (exact before substring)."""
    needle = str(query or "").strip().casefold()
    if not needle:
        return None
    role_cf = str(role or "").strip().casefold() or None
    candidates: list[tuple[int, dict]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if row.get("enabled") in (False, 0, "0", "false", "False"):
            continue
        if row.get("offscreen"):
            continue
        row_role = str(row.get("role", "")).strip().casefold()
        if role_cf is not None and row_role != role_cf:
            continue
        candidates.append((index, row))
    for exact in (True, False):
        for index, row in candidates:
            name = str(row.get("name", "")).strip().casefold()
            if (name == needle) if exact else (needle in name):
                bounds = row.get("bounds")
                box = None
                if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
                    try:
                        box = tuple(int(value) for value in bounds)
                    except (TypeError, ValueError):
                        box = None
                ref = row.get("ref")
                if not isinstance(ref, int) or isinstance(ref, bool) or ref <= 0:
                    ref = index + 1
                return Element(
                    ref=ref,
                    source=str(row.get("source", "desktop")),
                    role=str(row.get("role", "")),
                    name=str(row.get("name", "")),
                    bounds=box,
                    enabled=True,
                    score=1.0,
                )
    return None


def _plan_sha(actions: Sequence[DesktopAction]) -> str:
    payload = json.dumps(
        [action.to_dict() for action in actions],
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# -- plug protocol ---------------------------------------------------------

ReadbackHook = Callable[[DesktopAction, "DesktopExecutor"], ReadbackResult]


@runtime_checkable
class DesktopExecutor(Protocol):
    """Injectible desktop backend: capabilities, observe/locate/act, readback."""

    def capabilities(self) -> DesktopCapabilities: ...

    def observe(self) -> list[dict]: ...

    def locate(self, query: str, role: str | None = None) -> Element | None: ...

    def act(self, action: DesktopAction) -> DesktopResult: ...

    def readback(self, action: DesktopAction) -> ReadbackResult: ...


# -- fake backend ----------------------------------------------------------

FAKE_ELEMENTS: tuple[dict, ...] = (
    {"role": "button", "name": "Save", "bounds": [10, 20, 80, 24]},
    {"role": "button", "name": "Cancel", "bounds": [300, 20, 80, 24]},
    {"role": "input", "name": "Name", "bounds": [100, 60, 200, 24]},
    {"role": "input", "name": "Notes", "bounds": [100, 100, 200, 24]},
    {"role": "button", "name": "Delete", "bounds": [200, 140, 80, 24]},
    {"role": "text", "name": "Status", "bounds": [100, 180, 120, 20]},
    {"role": "link", "name": "Home", "bounds": [10, 200, 60, 20]},
    {"role": "image", "name": "Icon", "bounds": [400, 200, 40, 40]},
)


class FakeDesktopExecutor:
    """Deterministic in-memory desktop backend for tests; never touches the OS."""

    backend = "fake"

    def __init__(self, elements: Sequence[dict] | None = None,
                 fields: Mapping[str, str] | None = None,
                 *, available: bool = True, reason: str = "",
                 platform_name: str | None = None,
                 readback_hook: ReadbackHook | None = None,
                 fail_on: str | None = None):
        self.elements = [
            {
                "role": row.get("role", ""),
                "name": row.get("name", ""),
                "bounds": list(row.get("bounds", [0, 0, 0, 0])),
                "enabled": bool(row.get("enabled", True)),
                "offscreen": bool(row.get("offscreen", False)),
            }
            for row in (FAKE_ELEMENTS if elements is None else elements)
        ]
        self.fields = dict({"Name": "", "Notes": ""} if fields is None else fields)
        self.focused: str | None = next(iter(self.fields), None)
        self.platform_name = detect_platform(platform_name)
        self._available = available
        self._reason = reason or ("fake backend available" if available else "fake backend unavailable")
        self._readback_hook = readback_hook
        self._fail_on = fail_on
        self.observations = 0
        self.located: list[tuple[str, str | None]] = []
        self.dispatched: list[DesktopAction] = []
        self.clicked: list[DesktopAction] = []
        self.typed: list[str] = []
        self.keys: list[str] = []
        self.scroll_offset = 0
        self.drags: list[DesktopAction] = []
        self.waits: list[int] = []
        self.readbacks: list[ReadbackResult] = []

    def capabilities(self) -> DesktopCapabilities:
        return DesktopCapabilities(
            backend=self.backend,
            platform=self.platform_name,
            available=self._available,
            reason=self._reason,
            accessibility=self._available,
            input=self._available,
            readback=self._available,
            actions=DESKTOP_ACTIONS if self._available else (),
        )

    def _require(self) -> None:
        if not self._available:
            raise DesktopUnavailable(f"{self.backend} unavailable: {self._reason}")

    def observe(self) -> list[dict]:
        self._require()
        if self._fail_on == "observe":
            raise DesktopActionError("fake observe failure")
        self.observations += 1
        return [
            {
                "ref": index + 1,
                "source": self.backend,
                "role": row["role"],
                "name": row["name"],
                "bounds": list(row["bounds"]),
                "enabled": row["enabled"],
                "offscreen": row["offscreen"],
            }
            for index, row in enumerate(self.elements)
        ]

    def locate(self, query: str, role: str | None = None) -> Element | None:
        self._require()
        if self._fail_on == "locate":
            raise DesktopActionError("fake locate failure")
        self.located.append((query, role))
        return locate_in_rows(self.observe_rows(), query, role)

    def observe_rows(self) -> list[dict]:
        return [
            {
                "ref": index + 1,
                "source": self.backend,
                **row,
            }
            for index, row in enumerate(self.elements)
        ]

    def _focus_at(self, action: DesktopAction) -> None:
        if action.target in self.fields:
            self.focused = action.target
            return
        if action.x is None or action.y is None:
            return
        for row in self.elements:
            name = row["name"]
            if name not in self.fields:
                continue
            x, y, w, h = (int(value) for value in row["bounds"])
            if x <= action.x < x + w and y <= action.y < y + h:
                self.focused = name
                return

    def _apply_key(self, key: str) -> None:
        low = key.strip().lower()
        if low in ("backspace", "bksp", "delete"):
            if self.focused is not None:
                value = self.fields.get(self.focused, "")
                self.fields[self.focused] = value[:-1]
        elif low == "tab" and self.fields:
            names = list(self.fields)
            if self.focused in names:
                self.focused = names[(names.index(self.focused) + 1) % len(names)]
            else:
                self.focused = names[0]

    def act(self, action: DesktopAction) -> DesktopResult:
        self._require()
        validate_action(action)
        if action.kind not in INPUT_ACTIONS and action.kind != "wait":
            raise DesktopActionError(
                f"{self.backend} act handles input/wait actions, not {action.kind!r}")
        if self._fail_on == action.kind:
            raise DesktopActionError(f"fake failure on {action.kind}")
        self.dispatched.append(action)
        if action.kind == "wait":
            self.waits.append(action.duration_ms)
        elif action.kind == "click":
            self.clicked.append(action)
            self._focus_at(action)
        elif action.kind == "type":
            if self.focused is None:
                raise DesktopActionError("no focused field to type into")
            self.fields[self.focused] = self.fields.get(self.focused, "") + action.text
            self.typed.append(action.text)
        elif action.kind == "key":
            self.keys.append(action.text)
            self._apply_key(action.text)
        elif action.kind == "scroll":
            self.scroll_offset += action.amount
        elif action.kind == "drag":
            self.drags.append(action)
        return DesktopResult(ok=True, status="executed", action=action,
                             backend=self.backend, dispatched=True)

    def readback(self, action: DesktopAction) -> ReadbackResult:
        self._require()
        validate_action(action)
        if self._fail_on == "readback":
            result = ReadbackResult(False, reason="fake readback failure")
            self.readbacks.append(result)
            return result
        if self._readback_hook is not None:
            result = self._readback_hook(action, self)
            if not isinstance(result, ReadbackResult):
                result = ReadbackResult(False, reason="readback hook returned invalid result")
            self.readbacks.append(result)
            return result
        if action.kind == "readback":
            target = action.target or action.text
            expected = action.text if action.target else ""
            if target in self.fields:
                observed = self.fields[target]
                ok = expected in observed if expected else True
                reason = "field value matches" if ok else "field value mismatch"
            else:
                element = locate_in_rows(self.observe_rows(), target, action.role or None)
                observed = element.name if element is not None else ""
                ok = element is not None
                reason = "target observed" if ok else "target not observed"
            result = ReadbackResult(ok=ok, expected=expected, observed=observed, reason=reason)
        elif action.kind == "type":
            observed = self.fields.get(self.focused or "", "")
            ok = action.text in observed
            result = ReadbackResult(ok=ok, expected=action.text, observed=observed,
                                    reason="typed text observed" if ok else "typed text missing")
        elif action.kind == "key":
            observed = self.keys[-1] if self.keys else ""
            ok = observed == action.text
            result = ReadbackResult(ok=ok, expected=action.text, observed=observed,
                                    reason="key observed" if ok else "key missing")
        elif action.kind == "click":
            expected = action.target or (
                f"{action.x},{action.y}" if action.x is not None else "")
            ok = bool(self.clicked)
            result = ReadbackResult(ok=ok, expected=expected,
                                    observed=str(len(self.clicked)),
                                    reason="click observed" if ok else "click missing")
        elif action.kind == "scroll":
            result = ReadbackResult(ok=True, expected=str(action.amount),
                                    observed=str(self.scroll_offset),
                                    reason="scroll offset updated")
        elif action.kind == "drag":
            ok = bool(self.drags)
            result = ReadbackResult(ok=ok, expected=f"{action.to_x},{action.to_y}",
                                    observed=str(len(self.drags)),
                                    reason="drag observed" if ok else "drag missing")
        else:
            result = ReadbackResult(ok=True, reason="nothing to read back")
        self.readbacks.append(result)
        return result


# -- optional platform drivers (lazy imports only) -------------------------

class _PywinautoDriver:
    """Thin pywinauto driver: UIA observation plus pywinauto input methods."""

    def _desktop(self):
        try:
            from pywinauto import Desktop
        except Exception as exc:
            raise DesktopActionError(
                f"pywinauto unavailable: {type(exc).__name__}") from exc
        return Desktop(backend="uia")

    @staticmethod
    def _row(wrapper, ref: int) -> dict:
        try:
            rect = wrapper.rectangle()
            bounds = [int(rect.left), int(rect.top),
                      max(0, int(rect.width())), max(0, int(rect.height()))]
        except Exception:
            bounds = [0, 0, 0, 0]
        try:
            name = wrapper.window_text() or ""
        except Exception:
            name = ""
        try:
            role = wrapper.element_info.control_type or ""
        except Exception:
            role = ""
        try:
            enabled = bool(wrapper.is_enabled())
        except Exception:
            enabled = True
        return {"ref": ref, "role": role, "name": name, "bounds": bounds,
                "enabled": enabled, "offscreen": False}

    def observe(self) -> list[dict]:
        desktop = self._desktop()
        rows: list[dict] = []
        for window in desktop.windows():
            rows.append(self._row(window, len(rows) + 1))
            try:
                for child in list(window.descendants())[:500]:
                    rows.append(self._row(child, len(rows) + 1))
            except Exception:
                continue
        return rows

    def act(self, action: DesktopAction) -> None:
        try:
            from pywinauto import keyboard, mouse
        except Exception as exc:
            raise DesktopActionError(
                f"pywinauto input unavailable: {type(exc).__name__}") from exc
        if action.kind == "click":
            coords = (action.x, action.y) if action.x is not None else None
            mouse.click(button="left", coords=coords)
        elif action.kind == "type":
            keyboard.send_keys(action.text, with_spaces=True, pause=0.01)
        elif action.kind == "key":
            keyboard.send_keys(action.text)
        elif action.kind == "scroll":
            mouse.scroll(coords=(action.x or 0, action.y or 0),
                         wheel_dist=action.amount)
        elif action.kind == "drag":
            mouse.press(coords=(action.x, action.y))
            mouse.move(coords=(action.to_x, action.to_y))
            mouse.release(coords=(action.to_x, action.to_y))

    def readback(self, action: DesktopAction) -> ReadbackResult:
        if action.target:
            element = locate_in_rows(self.observe(), action.target, action.role or None)
            ok = element is not None
            return ReadbackResult(ok=ok, expected=action.target,
                                  observed=element.name if element else "",
                                  reason="target observed" if ok else "target not observed")
        return ReadbackResult(False, reason="pywinauto readback needs a target or hook")


class _PyobjcAxDriver:
    """Thin pyobjc driver: AXUIElement tree walk plus Quartz input events."""

    @staticmethod
    def _ax():
        try:
            import ApplicationServices as ax
        except Exception as exc:
            raise DesktopActionError(
                f"pyobjc ApplicationServices unavailable: {type(exc).__name__}") from exc
        return ax

    @staticmethod
    def _attr(ax, element, key):
        try:
            err, value = ax.AXUIElementCopyAttributeValue(element, key, None)
            return value if err == 0 else None
        except Exception:
            return None

    def _row(self, ax, element, ref: int) -> dict:
        role = self._attr(ax, element, "AXRole") or ""
        name = self._attr(ax, element, "AXTitle") or self._attr(ax, element, "AXValue") or ""
        enabled = self._attr(ax, element, "AXEnabled")
        bounds = [0, 0, 0, 0]
        try:
            pos = self._attr(ax, element, "AXPosition")
            size = self._attr(ax, element, "AXSize")
            _, point = ax.AXValueGetValue(pos, ax.kAXValueCGPointType, None)
            _, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
            bounds = [int(point.x), int(point.y), max(0, int(extent.width)),
                      max(0, int(extent.height))]
        except Exception:
            pass
        return {"ref": ref, "role": str(role), "name": str(name), "bounds": bounds,
                "enabled": True if enabled is None else bool(enabled),
                "offscreen": False}

    def observe(self) -> list[dict]:
        ax = self._ax()
        try:
            system = ax.AXUIElementCreateSystemWide()
            app = self._attr(ax, system, "AXFocusedApplication")
        except Exception as exc:
            raise DesktopActionError(f"AX system query failed: {type(exc).__name__}") from exc
        if app is None:
            return []
        rows: list[dict] = []
        queue = [app]
        while queue and len(rows) < 500:
            element = queue.pop(0)
            rows.append(self._row(ax, element, len(rows) + 1))
            children = self._attr(ax, element, "AXChildren") or []
            try:
                queue.extend(list(children))
            except Exception:
                continue
        return rows

    @staticmethod
    def _quartz():
        try:
            import Quartz
        except Exception as exc:
            raise DesktopActionError(
                f"pyobjc Quartz unavailable: {type(exc).__name__}") from exc
        return Quartz

    def act(self, action: DesktopAction) -> None:
        quartz = self._quartz()
        if action.kind == "click":
            point = (action.x or 0, action.y or 0)
            for kind in (quartz.kCGEventLeftMouseDown, quartz.kCGEventLeftMouseUp):
                event = quartz.CGEventCreateMouseEvent(
                    None, kind, point, quartz.kCGMouseButtonLeft)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        elif action.kind == "drag":
            start = (action.x or 0, action.y or 0)
            end = (action.to_x or 0, action.to_y or 0)
            down = quartz.CGEventCreateMouseEvent(
                None, quartz.kCGEventLeftMouseDown, start, quartz.kCGMouseButtonLeft)
            quartz.CGEventPost(quartz.kCGHIDEventTap, down)
            move = quartz.CGEventCreateMouseEvent(
                None, quartz.kCGEventLeftMouseDragged, end, quartz.kCGMouseButtonLeft)
            quartz.CGEventPost(quartz.kCGHIDEventTap, move)
            up = quartz.CGEventCreateMouseEvent(
                None, quartz.kCGEventLeftMouseUp, end, quartz.kCGMouseButtonLeft)
            quartz.CGEventPost(quartz.kCGHIDEventTap, up)
        elif action.kind == "scroll":
            event = quartz.CGEventCreateScrollWheelEvent(
                None, quartz.kCGScrollEventUnitLine, 1, action.amount)
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        elif action.kind in ("type", "key"):
            text = action.text
            for char in text:
                for is_down in (True, False):
                    event = quartz.CGEventCreateKeyboardEvent(None, 0, is_down)
                    try:
                        quartz.CGEventKeyboardSetUnicodeString(event, len(char), char)
                    except Exception:
                        pass
                    quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    def readback(self, action: DesktopAction) -> ReadbackResult:
        if action.target:
            element = locate_in_rows(self.observe(), action.target, action.role or None)
            ok = element is not None
            return ReadbackResult(ok=ok, expected=action.target,
                                  observed=element.name if element else "",
                                  reason="target observed" if ok else "target not observed")
        return ReadbackResult(False, reason="AX readback needs a target or hook")


class _AtspiDriver:
    """Thin AT-SPI driver over pyatspi or gi Atspi (D-Bus boundary only)."""

    def __init__(self) -> None:
        self._module: Any = None

    def _load(self):
        if self._module is not None:
            return self._module
        try:
            import pyatspi
            self._module = pyatspi
            return pyatspi
        except Exception:
            pass
        try:
            import gi
            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi
            self._module = Atspi
            return Atspi
        except Exception as exc:
            raise DesktopActionError(
                f"AT-SPI bindings unavailable: {type(exc).__name__}") from exc

    def observe(self) -> list[dict]:
        module = self._load()
        try:
            desktop = (module.Registry.getDesktop(0)
                       if hasattr(module, "Registry")
                       else module.get_desktop(0))
        except Exception as exc:
            raise DesktopActionError(f"AT-SPI desktop query failed: {type(exc).__name__}") from exc
        rows: list[dict] = []
        queue = [desktop]
        while queue and len(rows) < 500:
            node = queue.pop(0)
            try:
                role = node.getRoleName() or ""
                name = getattr(node, "name", "") or ""
                states = node.getState()
                enabled = bool(states.contains(module.StateType.ENABLED)) if hasattr(module, "StateType") else True
                showing = bool(states.contains(module.StateType.SHOWING)) if hasattr(module, "StateType") else True
                try:
                    extents = node.queryComponent().getExtents(module.CoordType.SCREEN)
                    bounds = [int(extents.x), int(extents.y),
                              max(0, int(extents.width)), max(0, int(extents.height))]
                except Exception:
                    bounds = [0, 0, 0, 0]
            except Exception:
                continue
            rows.append({"ref": len(rows) + 1, "role": role, "name": name,
                         "bounds": bounds, "enabled": enabled,
                         "offscreen": not showing})
            try:
                count = int(node.getChildCount())
                queue.extend(node.getChildAtIndex(i) for i in range(count))
            except Exception:
                continue
        return rows

    def act(self, action: DesktopAction) -> None:
        module = self._load()
        registry = getattr(module, "Registry", None)
        try:
            if action.kind == "click" and action.x is not None and action.y is not None:
                registry.generateMouseEvent(action.x, action.y, "b1p")
                registry.generateMouseEvent(action.x, action.y, "b1r")
            elif action.kind == "scroll" and action.x is not None and action.y is not None:
                button = "b4p" if action.amount > 0 else "b5p"
                for _ in range(abs(action.amount)):
                    registry.generateMouseEvent(action.x, action.y, button)
            elif action.kind == "drag":
                registry.generateMouseEvent(action.x or 0, action.y or 0, "b1p")
                registry.generateMouseEvent(action.to_x or 0, action.to_y or 0, "b1r")
            elif action.kind in ("type", "key"):
                for char in action.text:
                    registry.generateKeyboardEvent(0, char, 0)
            else:
                raise DesktopActionError(f"AT-SPI driver cannot act on {action.kind!r}")
        except DesktopError:
            raise
        except Exception as exc:
            raise DesktopActionError(f"AT-SPI action failed: {type(exc).__name__}") from exc

    def readback(self, action: DesktopAction) -> ReadbackResult:
        if action.target:
            element = locate_in_rows(self.observe(), action.target, action.role or None)
            ok = element is not None
            return ReadbackResult(ok=ok, expected=action.target,
                                  observed=element.name if element else "",
                                  reason="target observed" if ok else "target not observed")
        return ReadbackResult(False, reason="AT-SPI readback needs a target or hook")


class _PyAutoGuiDriver:
    """Thin pyautogui driver for the pixel fallback backend."""

    def _load(self):
        try:
            import pyautogui
        except Exception as exc:
            raise DesktopActionError(
                f"pyautogui unavailable: {type(exc).__name__}") from exc
        return pyautogui

    def observe(self) -> list[dict]:
        self._load()
        # A pixel backend has no element tree; it reports no elements honestly.
        return []

    def act(self, action: DesktopAction) -> None:
        gui = self._load()
        if action.kind == "click":
            if action.x is not None and action.y is not None:
                gui.click(action.x, action.y)
            else:
                gui.click()
        elif action.kind == "type":
            gui.typewrite(action.text)
        elif action.kind == "key":
            gui.press(action.text)
        elif action.kind == "scroll":
            gui.scroll(action.amount, x=action.x, y=action.y)
        elif action.kind == "drag":
            gui.moveTo(action.x, action.y)
            gui.dragTo(action.to_x, action.to_y)

    def readback(self, action: DesktopAction) -> ReadbackResult:
        return ReadbackResult(False, reason="pyautogui has no element read-back; supply a hook")


# -- platform adapter base -------------------------------------------------

class _PlatformExecutor:
    """Shared adapter: honest probe, lazy driver, readback hook, fail closed."""

    backend = "platform"
    supports_accessibility = True
    supports_input = True
    supports_readback = True
    actions: tuple[str, ...] = DESKTOP_ACTIONS

    def __init__(self, *, probe: Callable[[], ProbeResult] | None = None,
                 driver: Any = None,
                 platform_name: str | None = None,
                 env: Mapping[str, str] | None = None,
                 importer: Callable[[str], Any] | None = None,
                 readback_hook: ReadbackHook | None = None,
                 sleeper: Callable[[float], None] | None = None):
        self.platform_name = detect_platform(platform_name)
        self._env = os.environ if env is None else env
        self._importer = importer or importlib.import_module
        self._driver = driver
        self._readback_hook = readback_hook
        self._sleeper = sleeper or time.sleep
        self.last_error: str | None = None
        try:
            result = probe() if probe is not None else self._default_probe()
        except Exception as exc:
            result = ProbeResult(False, f"probe failed: {type(exc).__name__}: {exc}")
        if not isinstance(result, ProbeResult):
            result = ProbeResult(False, "probe returned an invalid result")
        self._probe = result

    def _default_probe(self) -> ProbeResult:
        raise NotImplementedError

    def _make_driver(self):
        raise NotImplementedError

    def capabilities(self) -> DesktopCapabilities:
        available = self._probe.available
        return DesktopCapabilities(
            backend=self.backend,
            platform=self.platform_name,
            available=available,
            reason=self._probe.reason,
            accessibility=bool(available and self.supports_accessibility),
            input=bool(available and self.supports_input),
            readback=bool(available and (self.supports_readback or self._readback_hook is not None)),
            actions=self.actions if available else (),
        )

    def _require(self) -> None:
        if not self._probe.available:
            raise DesktopUnavailable(
                f"{self.backend} unavailable: {self._probe.reason}")

    def _get_driver(self):
        if self._driver is None:
            try:
                self._driver = self._make_driver()
            except DesktopError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise DesktopActionError(
                    f"{self.backend} driver unavailable: {type(exc).__name__}") from exc
        return self._driver

    def observe(self) -> list[dict]:
        self._require()
        driver = self._get_driver()
        try:
            rows = driver.observe()
        except DesktopError:
            raise
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise DesktopActionError(
                f"{self.backend} observe failed: {type(exc).__name__}") from exc
        if not isinstance(rows, list):
            self.last_error = f"observe returned {type(rows).__name__}, expected list"
            raise DesktopActionError(f"{self.backend} observe returned a non-list")
        return [dict(row) for row in rows if isinstance(row, dict)]

    def locate(self, query: str, role: str | None = None) -> Element | None:
        self._require()
        driver = self._get_driver()
        locate = getattr(driver, "locate", None)
        if callable(locate):
            try:
                found = locate(query, role)
            except DesktopError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise DesktopActionError(
                    f"{self.backend} locate failed: {type(exc).__name__}") from exc
            if found is None or isinstance(found, Element):
                return found
            raise DesktopActionError(
                f"{self.backend} locate returned {type(found).__name__}, expected Element")
        return locate_in_rows(self.observe(), query, role)

    def act(self, action: DesktopAction) -> DesktopResult:
        self._require()
        validate_action(action)
        if action.kind == "wait":
            self._sleeper(max(0, action.duration_ms) / 1000.0)
            return DesktopResult(ok=True, status="executed", action=action,
                                 backend=self.backend, dispatched=True, detail="waited")
        if action.kind == "observe":
            rows = self.observe()
            return DesktopResult(ok=True, status="executed", action=action,
                                 backend=self.backend, dispatched=True,
                                 detail=f"{len(rows)} elements")
        if action.kind == "locate":
            element = self.locate(action.target or action.text, action.role or None)
            if element is None:
                return DesktopResult(ok=False, status="not_found", action=action,
                                     backend=self.backend, dispatched=True,
                                     detail="target not located")
            return DesktopResult(ok=True, status="executed", action=action,
                                 backend=self.backend, dispatched=True,
                                 detail=f"#{element.ref} {element.role} {element.name}",
                                 element_ref=element.ref)
        if action.kind == "readback":
            result = self.readback(action)
            return DesktopResult(ok=result.ok,
                                 status="executed" if result.ok else "readback_failed",
                                 action=action, backend=self.backend, dispatched=True,
                                 detail=result.reason, readback=result)
        driver = self._get_driver()
        act = getattr(driver, "act", None)
        if not callable(act):
            raise DesktopActionError(f"{self.backend} driver has no act method")
        try:
            act(action)
        except DesktopError:
            raise
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise DesktopActionError(
                f"{self.backend} act failed: {type(exc).__name__}") from exc
        return DesktopResult(ok=True, status="executed", action=action,
                             backend=self.backend, dispatched=True)

    @staticmethod
    def _normalize_readback(raw: object, action: DesktopAction) -> ReadbackResult:
        if isinstance(raw, ReadbackResult):
            return raw
        if isinstance(raw, dict):
            return ReadbackResult(
                ok=bool(raw.get("ok")),
                expected=str(raw.get("expected", "")),
                observed=str(raw.get("observed", "")),
                reason=str(raw.get("reason", "")),
            )
        if isinstance(raw, bool):
            return ReadbackResult(ok=raw)
        return ReadbackResult(False, reason="readback returned an invalid result")

    def readback(self, action: DesktopAction) -> ReadbackResult:
        self._require()
        validate_action(action)
        if self._readback_hook is not None:
            try:
                raw = self._readback_hook(action, self)
            except Exception as exc:
                return ReadbackResult(False, reason=f"readback hook error: {type(exc).__name__}")
            return self._normalize_readback(raw, action)
        driver = self._get_driver()
        method = getattr(driver, "readback", None)
        if callable(method):
            try:
                raw = method(action)
            except DesktopError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return ReadbackResult(False, reason=f"{self.backend} readback failed: {type(exc).__name__}")
            return self._normalize_readback(raw, action)
        return ReadbackResult(
            False, reason=f"{self.backend} has no read-back; supply a readback hook")


class WindowsUiaExecutor(_PlatformExecutor):
    """Accessibility-first Windows adapter (optional pywinauto probe)."""

    backend = "windows-uia"

    def _default_probe(self) -> ProbeResult:
        return probe_pywinauto(platform_name=self.platform_name, env=self._env,
                               importer=self._importer)

    def _make_driver(self):
        return _PywinautoDriver()


class MacosAxExecutor(_PlatformExecutor):
    """Accessibility-first macOS adapter (optional pyobjc AX probe)."""

    backend = "macos-ax"

    def _default_probe(self) -> ProbeResult:
        return probe_pyobjc_ax(platform_name=self.platform_name, env=self._env,
                               importer=self._importer)

    def _make_driver(self):
        return _PyobjcAxDriver()


class LinuxAtspiExecutor(_PlatformExecutor):
    """Accessibility-first Linux adapter (AT-SPI probe over D-Bus boundary)."""

    backend = "linux-atspi"

    def _default_probe(self) -> ProbeResult:
        return probe_atspi(platform_name=self.platform_name, env=self._env,
                           importer=self._importer)

    def _make_driver(self):
        return _AtspiDriver()


class PyAutoGuiExecutor(_PlatformExecutor):
    """Pixel input fallback (optional pyautogui probe, no element tree)."""

    backend = "pyautogui"
    supports_accessibility = False
    supports_input = True
    supports_readback = False
    actions = ("click", "type", "key", "scroll", "drag", "wait", "observe")

    def _default_probe(self) -> ProbeResult:
        return probe_pyautogui(platform_name=self.platform_name, env=self._env,
                               importer=self._importer)

    def _make_driver(self):
        return _PyAutoGuiDriver()


class AutoDesktopExecutor:
    """Accessibility-first selection for the host, with pyautogui fallback."""

    backend = "auto"

    def __init__(self, *, platform_name: str | None = None,
                 env: Mapping[str, str] | None = None,
                 importer: Callable[[str], Any] | None = None,
                 executors: Sequence[DesktopExecutor] | None = None,
                 probe_map: Mapping[str, Callable[..., ProbeResult]] | None = None):
        self.platform_name = detect_platform(platform_name)
        self._env = os.environ if env is None else env
        self._importer = importer or importlib.import_module
        self._reasons: list[str] = []
        self._selected: DesktopExecutor | None = None
        candidates = list(executors) if executors is not None else self._default_candidates(
            platform_name=self.platform_name, env=self._env,
            importer=self._importer, probe_map=probe_map)
        for candidate in candidates:
            caps = candidate.capabilities()
            if caps.available:
                self._selected = candidate
                break
            self._reasons.append(f"{caps.backend}: {caps.reason}")

    @staticmethod
    def _default_candidates(*, platform_name: str, env: Mapping[str, str],
                            importer: Callable[[str], Any],
                            probe_map: Mapping[str, Callable[..., ProbeResult]] | None):
        def make(cls, name: str):
            override = (probe_map or {}).get(name)
            if override is not None:
                probe = lambda: override(platform_name=platform_name, env=env, importer=importer)
            else:
                probe = None
            return cls(probe=probe, platform_name=platform_name, env=env, importer=importer)

        if platform_name == "Windows":
            return [make(WindowsUiaExecutor, "windows-uia"),
                    make(PyAutoGuiExecutor, "pyautogui")]
        if platform_name == "Darwin":
            return [make(MacosAxExecutor, "macos-ax"),
                    make(PyAutoGuiExecutor, "pyautogui")]
        if platform_name == "Linux":
            return [make(LinuxAtspiExecutor, "linux-atspi"),
                    make(PyAutoGuiExecutor, "pyautogui")]
        return [make(PyAutoGuiExecutor, "pyautogui")]

    @property
    def selected(self) -> DesktopExecutor | None:
        return self._selected

    def capabilities(self) -> DesktopCapabilities:
        if self._selected is not None:
            return self._selected.capabilities()
        return DesktopCapabilities(
            backend=self.backend,
            platform=self.platform_name,
            available=False,
            reason="; ".join(self._reasons) or "no desktop backend available",
        )

    def _require(self) -> DesktopExecutor:
        if self._selected is None:
            raise DesktopUnavailable(f"auto unavailable: {self.capabilities().reason}")
        return self._selected

    def observe(self) -> list[dict]:
        return self._require().observe()

    def locate(self, query: str, role: str | None = None) -> Element | None:
        return self._require().locate(query, role)

    def act(self, action: DesktopAction) -> DesktopResult:
        return self._require().act(action)

    def readback(self, action: DesktopAction) -> ReadbackResult:
        return self._require().readback(action)


# -- runner: gate, dry-run invariant, receipts -----------------------------

def _gate_action(action: DesktopAction) -> Action:
    kind = action.kind
    if kind in ("scroll", "drag"):
        kind = "click"  # state-changing pointer action: same risk as a click
    return Action(kind=kind, text=action.text, target=action.target)


def diff_dry_live(dry: TaskOutcome, live: TaskOutcome) -> dict:
    """Compare dry-run plan and live action sequence; only dispatch may differ."""
    dry_actions = dry.actions
    live_actions = live.actions
    mismatches: list[dict] = []
    length = max(len(dry_actions), len(live_actions))
    for index in range(length):
        dry_step = dry_actions[index] if index < len(dry_actions) else None
        live_step = live_actions[index] if index < len(live_actions) else None
        if dry_step != live_step:
            mismatches.append({"index": index, "dry": dry_step, "live": live_step})
    same_actions = not mismatches and len(dry_actions) == len(live_actions)
    dispatch_only = bool(
        same_actions
        and not dry.dispatched
        and len(live.dispatched) == len(live.actions)
        and all(result.status == "dry_run" for result in dry.results)
        and all(result.status == "executed" for result in live.results)
    )
    return {
        "same_actions": same_actions,
        "same_length": len(dry_actions) == len(live_actions),
        "mismatches": mismatches,
        "dispatch_only": dispatch_only,
        "dry_count": len(dry_actions),
        "live_count": len(live_actions),
        "dry_dispatched": len(dry.dispatched),
        "live_dispatched": len(live.dispatched),
    }


class DesktopRunner:
    """Runs tasks through a DesktopExecutor plug with gate, receipts and dry-run.

    Dry-run mode validates and plans every step without calling the executor.
    Live mode dispatches through the executor and triggers the read-back hook
    after every write action; a failed read-back fails the step closed.
    """

    def __init__(self, executor: DesktopExecutor,
                 receipts: ReceiptLog | None = None,
                 mode: str | ActuationMode = "dry-run", *,
                 readback_after_write: bool = True,
                 clock: Callable[[], float] = time.perf_counter):
        self.executor = executor
        self.receipts = receipts
        if isinstance(mode, ActuationMode):
            value = mode.value
        else:
            value = str(mode).strip().lower()
        if value in ("dry-run", "dry_run", "dryrun"):
            self.mode = "dry-run"
            self.live = False
        elif value in ("live", "drive"):
            self.mode = "live"
            self.live = True
        else:
            raise ValueError(f"desktop runner mode must be dry-run or live, got {mode!r}")
        self.readback_after_write = readback_after_write
        self._clock = clock

    def _receipt(self, kind: str, payload: dict) -> str:
        if self.receipts is None:
            return ""
        record = self.receipts.append(kind, payload)
        return record["hash"]

    def _record(self, task: DesktopTask, index: int, action: DesktopAction,
                result: DesktopResult, *, observe: float = 0.0,
                dispatch: float = 0.0) -> DesktopResult:
        readback_ok = None if result.readback is None else bool(result.readback.ok)
        payload = {
            "task": task.name,
            "step": index,
            "kind": action.kind,
            "status": result.status,
            "mode": self.mode,
            "dispatched": bool(result.dispatched),
            "action_sha256": action.sha256(),
            "readback_ok": readback_ok,
            **timing_payload(observe=observe, dispatch=dispatch),
        }
        result.receipt_hash = self._receipt("desktop.step", payload)
        return result

    def _step(self, task: DesktopTask, index: int, action: DesktopAction,
              approved: bool) -> DesktopResult:
        caps = self.executor.capabilities()
        backend = caps.backend
        try:
            validate_action(action)
            gate_action = _gate_action(action)
            _, decision, reason = classify(gate_action)
            if decision is GateDecision.BLOCK:
                result = DesktopResult(False, "blocked", action, backend, detail=reason)
                return self._record(task, index, action, result)
            if decision is GateDecision.CONFIRM and not approved:
                result = DesktopResult(
                    False, "needs_approval", action, backend,
                    detail=f"{reason}; pass approved=True")
                return self._record(task, index, action, result)
            allowed_mode = ActuationMode.DRIVE if self.live else ActuationMode.DRY_RUN
            if not mode_allows(allowed_mode, gate_action):
                result = DesktopResult(
                    False, "blocked", action, backend,
                    detail=f"mode {self.mode} forbids {action.kind}")
                return self._record(task, index, action, result)
        except DesktopError as exc:
            result = DesktopResult(False, "blocked", action, backend, detail=str(exc))
            return self._record(task, index, action, result)

        if not self.live:
            result = DesktopResult(True, "dry_run", action, backend, dispatched=False,
                                   detail="dry-run: planned, nothing dispatched")
            return self._record(task, index, action, result)

        started = self._clock()
        try:
            if action.kind == "observe":
                rows = self.executor.observe()
                result = DesktopResult(True, "executed", action, backend, dispatched=True,
                                       detail=f"{len(rows)} elements")
            elif action.kind == "locate":
                element = self.executor.locate(action.target or action.text,
                                               action.role or None)
                if element is None:
                    result = DesktopResult(False, "not_found", action, backend,
                                           dispatched=True, detail="target not located")
                else:
                    result = DesktopResult(
                        True, "executed", action, backend, dispatched=True,
                        detail=f"#{element.ref} {element.role} {element.name}",
                        element_ref=element.ref)
            elif action.kind == "readback":
                readback = self.executor.readback(action)
                result = DesktopResult(
                    readback.ok, "executed" if readback.ok else "readback_failed",
                    action, backend, dispatched=True, detail=readback.reason,
                    readback=readback)
            else:
                raw = self.executor.act(action)
                if not isinstance(raw, DesktopResult):
                    raw = DesktopResult(bool(raw), "executed" if raw else "error",
                                        action, backend, dispatched=bool(raw))
                result = DesktopResult(
                    ok=raw.ok, status=raw.status, action=action,
                    backend=raw.backend or backend, dispatched=raw.dispatched,
                    detail=raw.detail, element_ref=raw.element_ref,
                    readback=raw.readback)
                if result.ok and self.readback_after_write and action.kind in WRITE_KINDS:
                    try:
                        readback = self.executor.readback(action)
                    except Exception as exc:
                        readback = ReadbackResult(
                            False, reason=f"readback error: {type(exc).__name__}: {exc}")
                    result.readback = readback
                    if not readback.ok:
                        result.ok = False
                        result.status = "readback_failed"
                        result.detail = readback.reason or "readback failed"
                    elif not result.detail:
                        result.detail = "executed; readback ok"
        except DesktopUnavailable as exc:
            result = DesktopResult(False, "unavailable", action, backend,
                                   dispatched=False, detail=str(exc))
        except DesktopError as exc:
            result = DesktopResult(False, "blocked", action, backend,
                                   dispatched=False, detail=str(exc))
        except Exception as exc:
            result = DesktopResult(
                False, "blocked", action, backend, dispatched=False,
                detail=f"executor error: {type(exc).__name__}: {exc}")
        elapsed = self._clock() - started
        observe_time = elapsed if action.kind == "observe" else 0.0
        return self._record(task, index, action, result,
                            observe=observe_time, dispatch=elapsed)

    def run_task(self, task: DesktopTask, *, approved: bool | None = None) -> TaskOutcome:
        """Run one task; unavailable backends and failures fail closed."""
        if not isinstance(task, DesktopTask):
            raise TypeError("task must be a DesktopTask")
        use_approval = task.approved if approved is None else bool(approved)
        caps = self.executor.capabilities()
        plan = [action.to_dict() for action in task.steps]
        plan_sha = _plan_sha(task.steps)
        if not caps.available:
            payload = {
                "task": task.name,
                "mode": self.mode,
                "backend": caps.backend,
                "available": False,
                "ok": False,
                "steps": 0,
                "dispatched": 0,
                "plan_sha256": plan_sha,
                **timing_payload(observe=0.0, dispatch=0.0),
            }
            receipt = self._receipt("desktop.task", payload)
            return TaskOutcome(
                task=task.name, mode=self.mode, backend=caps.backend,
                available=False, ok=False, reason=caps.reason,
                plan=plan, plan_sha256=plan_sha,
                receipt_hashes=[receipt] if receipt else [],
            )

        results: list[DesktopResult] = []
        actions: list[dict] = []
        dispatched: list[dict] = []
        readbacks: list[ReadbackResult] = []
        receipt_hashes: list[str] = []
        stopped_reason = ""
        for index, action in enumerate(task.steps):
            result = self._step(task, index, action, use_approval)
            results.append(result)
            actions.append(action.to_dict())
            if result.dispatched:
                dispatched.append(action.to_dict())
            if result.readback is not None:
                readbacks.append(result.readback)
            if result.receipt_hash:
                receipt_hashes.append(result.receipt_hash)
            if not result.ok:
                stopped_reason = result.detail or result.status
                break
        ok = (not stopped_reason and len(results) == len(task.steps)
              and all(result.ok for result in results))
        payload = {
            "task": task.name,
            "mode": self.mode,
            "backend": caps.backend,
            "available": True,
            "ok": ok,
            "steps": len(results),
            "dispatched": len(dispatched),
            "plan_sha256": plan_sha,
            **timing_payload(observe=0.0, dispatch=0.0),
        }
        receipt = self._receipt("desktop.task", payload)
        if receipt:
            receipt_hashes.append(receipt)
        return TaskOutcome(
            task=task.name, mode=self.mode, backend=caps.backend,
            available=True, ok=ok, reason=stopped_reason, results=results,
            plan=plan, actions=actions, dispatched=dispatched,
            readbacks=readbacks, receipt_hashes=receipt_hashes,
            plan_sha256=plan_sha,
        )
