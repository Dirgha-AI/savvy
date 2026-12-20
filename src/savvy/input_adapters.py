"""Cross-platform input adapters behind one injectable interface.

The adapter is the seam between Savvy's action vocabulary and a platform's
input injection (pointer, keyboard, text). This module owns only the
interface, a recording fake for tests/dry-run previews, and a delegating
adapter that takes an injected backend -- platform-specific glue lives
outside Savvy core, so importing this module never touches an OS API and
tests contain no OS-specific code.

``create_adapter(platform, backend=None, dry_run=False, real=False)`` fails
closed: a real platform with no backend wired raises
:class:`AdapterUnavailable` instead of pretending to type or click. Real OS
adapters are opt-in only (``real=True``); the default stays the dry-run fake.

``dispatch_gated`` is the mutating path: it runs the same ``gate.classify``
decision the actuator uses, so a blocked action or an unapproved
destructive/send surface never reaches an adapter.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .gate import Action, GateDecision, classify, is_credential_text

PLATFORMS = ("windows", "macos", "linux", "android", "ios")
REQUIRED_METHODS = ("click", "move", "type_text", "key", "scroll")


class AdapterUnavailable(RuntimeError):
    """No input backend is wired for the requested platform."""

    code = "adapter_unavailable"


class UnsupportedAction(ValueError):
    """The action kind has no input-adapter mapping."""

    code = "unsupported_action"


class InputRefused(PermissionError):
    """The input was refused by the gate (for example credential text)."""

    code = "input_refused"


class ApprovalRequired(PermissionError):
    """The gate demands human confirmation before this input may be sent."""

    code = "approval_required"


@runtime_checkable
class InputAdapter(Protocol):
    """Minimal pointer + keyboard + text input surface."""

    platform: str

    def click(self, x: float, y: float, *, button: str = "left") -> None: ...

    def move(self, x: float, y: float) -> None: ...

    def type_text(self, text: str) -> None: ...

    def key(self, key: str) -> None: ...

    def scroll(self, dx: int, dy: int) -> None: ...


class FakeInputAdapter:
    """Deterministic recording adapter: never touches a real device."""

    def __init__(self, platform: str = "fake") -> None:
        self.platform = platform
        self.calls: list[dict[str, Any]] = []

    def _record(self, action: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append({"action": action, "args": list(args), "kwargs": dict(kwargs)})

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self._record("click", float(x), float(y), button=button)

    def move(self, x: float, y: float) -> None:
        self._record("move", float(x), float(y))

    def type_text(self, text: str) -> None:
        self._record("type_text", str(text))

    def key(self, key: str) -> None:
        self._record("key", str(key))

    def scroll(self, dx: int, dy: int) -> None:
        self._record("scroll", int(dx), int(dy))


class BackendInputAdapter:
    """Delegate to an injected backend object with the same method names.

    The backend is supplied by the embedding product (for example a native
    accessibility bridge); this adapter only validates the surface and
    forwards calls, so the core stays free of OS imports.
    """

    def __init__(self, platform: str, backend: Any) -> None:
        if platform not in PLATFORMS:
            raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")
        missing = [name for name in REQUIRED_METHODS
                   if not callable(getattr(backend, name, None))]
        if missing:
            raise TypeError(f"input backend is missing callable methods: {missing}")
        self.platform = platform
        self.backend = backend

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self.backend.click(float(x), float(y), button=button)

    def move(self, x: float, y: float) -> None:
        self.backend.move(float(x), float(y))

    def type_text(self, text: str) -> None:
        self.backend.type_text(str(text))

    def key(self, key: str) -> None:
        self.backend.key(str(key))

    def scroll(self, dx: int, dy: int) -> None:
        self.backend.scroll(int(dx), int(dy))


def create_adapter(platform: str, backend: Any = None, *,
                   dry_run: bool = False, real: bool = False,
                   **options: Any) -> InputAdapter:
    """Build the adapter for a platform, failing closed without a backend.

    ``real=True`` opts into the probed OS adapter (``os_input``); it stays
    off by default so a bare call can never inject into the host. Extra
    ``options`` (runner, native, metrics, capability, env) are forwarded for
    tests and embedding products.
    """
    if dry_run or platform == "fake":
        return FakeInputAdapter(platform)
    if platform not in PLATFORMS:
        raise AdapterUnavailable(f"unknown platform {platform!r}; one of {PLATFORMS}")
    if real:
        from .os_input import OsUnavailable, create_os_adapter
        try:
            return create_os_adapter(platform, **options)
        except OsUnavailable as exc:
            raise AdapterUnavailable(str(exc)) from exc
    if backend is None:
        raise AdapterUnavailable(f"no input backend wired for {platform}")
    return BackendInputAdapter(platform, backend)


def dispatch_gated(adapter: InputAdapter, action: Action, *,
                   point: tuple[float, float] | None = None,
                   dx: int = 0, dy: int = 0, approved: bool = False) -> None:
    """Send mutating input only through the gate's classify/approval path."""
    _risk, decision, reason = classify(action)
    if decision is GateDecision.BLOCK:
        raise InputRefused(f"gate blocked {action.kind}: {reason}")
    if decision is GateDecision.CONFIRM and not approved:
        raise ApprovalRequired(f"{reason}; pass approved=True")
    dispatch_action(adapter, action, point=point, dx=dx, dy=dy)


def dispatch_action(adapter: InputAdapter, action: Action, *,
                    point: tuple[float, float] | None = None,
                    dx: int = 0, dy: int = 0) -> None:
    """Translate one Savvy Action into adapter calls (fail closed)."""
    kind = str(action.kind or "").strip().lower()
    if kind in ("click", "tap"):
        if point is None:
            raise ValueError(f"{kind} needs a point")
        adapter.click(float(point[0]), float(point[1]))
        return
    if kind == "move":
        if point is None:
            raise ValueError("move needs a point")
        adapter.move(float(point[0]), float(point[1]))
        return
    if kind == "type":
        if is_credential_text(action.text):
            raise InputRefused("credential text is never typed by an agent")
        adapter.type_text(action.text)
        return
    if kind == "key":
        if not action.text:
            raise ValueError("key needs a key name")
        adapter.key(action.text)
        return
    if kind == "scroll":
        adapter.scroll(int(dx), int(dy))
        return
    raise UnsupportedAction(f"no input adapter mapping for action kind {kind!r}")
