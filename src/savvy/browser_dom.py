"""Browser DOM perception/actuation driver with a pluggable transport.

Savvy's pure core never imports a browser library: the embedding product
injects a ``Transport`` (Playwright, CDP, a test fake). The driver normalizes
one accessibility/DOM snapshot into a stable element list, numbers the
elements 1..N (the refs a planner may cite as ``press #N``, validated with
``to_element_table``), and forwards actuation calls to the transport.

Fail closed: any transport exception becomes a typed ``DomError`` naming the
failing method; a failed snapshot returns nothing partial. With no transport
the driver is in dry-run mode: snapshots are empty and actuation raises.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

__all__ = ["DomDriver", "DomError", "FakeTransport", "PlaywrightTransport", "Transport"]


class DomError(RuntimeError):
    """Typed DOM-transport failure; ``method`` is the call that failed."""

    def __init__(self, method: str, message: str = "") -> None:
        self.method = method
        detail = f": {message}" if message else ""
        super().__init__(f"dom transport call {method!r} failed{detail}")


@runtime_checkable
class Transport(Protocol):
    """Pluggable browser backend: one RPC-shaped call per driver action."""

    def call(self, method: str, params: dict) -> dict:
        ...


def _as_text(value: Any) -> str | None:
    """Coerce a snapshot field to text; None when it is not scalar."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def _normalize(raw: Any) -> dict | None:
    """One raw snapshot node -> {role,name,value,enabled}; None if malformed."""
    if not isinstance(raw, dict):
        return None
    role = raw.get("role")
    if not isinstance(role, str) or not role.strip():
        return None
    name = _as_text(raw.get("name"))
    value = _as_text(raw.get("value"))
    if name is None or value is None:
        return None
    enabled = raw.get("enabled")
    if enabled is None:
        enabled = not raw.get("disabled", False)
    return {"role": role, "name": name, "value": value, "enabled": bool(enabled)}


class DomDriver:
    """Perceive and actuate a browser DOM through a Transport (or dry-run)."""

    def __init__(self, transport: Transport | None = None) -> None:
        self.transport = transport

    # -- transport plumbing -------------------------------------------------
    def _call(self, method: str, params: dict | None = None) -> dict:
        if self.transport is None:
            raise DomError(method, "no transport (dry run)")
        try:
            result = self.transport.call(method, dict(params or {}))
        except Exception as exc:  # fail closed: typed, method-tagged, chained
            raise DomError(method, str(exc)) from exc
        if not isinstance(result, dict):
            raise DomError(method, f"transport returned {type(result).__name__}, expected dict")
        return result

    # -- perception ---------------------------------------------------------
    def snapshot(self) -> list[dict]:
        """Normalized elements with sequential refs; empty in dry-run."""
        if self.transport is None:
            return []
        payload = self._call("snapshot")
        elements = payload.get("elements")
        if not isinstance(elements, list):
            raise DomError("snapshot", "payload has no 'elements' list")
        out: list[dict] = []
        for raw in elements:
            norm = _normalize(raw)
            if norm is not None:
                out.append({"ref": len(out) + 1, **norm})
        return out

    def to_element_table(self) -> set[int]:
        """Refs from a fresh snapshot, for grammar element-id validation."""
        return {element["ref"] for element in self.snapshot()}

    def assert_text(self, text: str, present: bool = True) -> bool:
        """True when ``text`` (case-insensitive) occurs in any name or value."""
        needle = text.casefold()
        found = any(
            needle in element["name"].casefold() or needle in element["value"].casefold()
            for element in self.snapshot()
        )
        return found if present else not found

    # -- actuation ----------------------------------------------------------
    def click(self, ref: int) -> dict:
        return self._call("click", {"ref": ref})

    def fill(self, ref: int, text: str) -> dict:
        return self._call("fill", {"ref": ref, "text": text})

    def press(self, key: str) -> dict:
        return self._call("press", {"key": key})

    def navigate(self, url: str) -> dict:
        return self._call("navigate", {"url": url})


class FakeTransport:
    """Test double: records every call and replays scripted snapshots.

    ``snapshots`` is consumed in order and the last payload repeats, so one
    scripted snapshot serves many perception calls. Non-snapshot methods
    answer from ``responses`` (default ``{"ok": True}``).
    """

    def __init__(self, snapshots: list[dict] | None = None,
                 responses: dict[str, dict] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.snapshots = list(snapshots or [])
        self.responses = dict(responses or {})

    def call(self, method: str, params: dict) -> dict:
        self.calls.append((method, dict(params)))
        if method == "snapshot":
            if len(self.snapshots) > 1:
                return self.snapshots.pop(0)
            if self.snapshots:
                return self.snapshots[0]
            return {"elements": []}
        return self.responses.get(method, {"ok": True})


def _flatten_ax(node: Any, out: list[dict] | None = None) -> list[dict]:
    """Depth-first flatten of a Playwright accessibility tree node."""
    out = [] if out is None else out
    if not isinstance(node, dict):
        return out
    role = node.get("role")
    if isinstance(role, str) and role:
        out.append({
            "role": role,
            "name": node.get("name", ""),
            "value": node.get("value", ""),
            "enabled": not node.get("disabled", False),
        })
    for child in node.get("children") or []:
        _flatten_ax(child, out)
    return out


class PlaywrightTransport:
    """Playwright-backed transport; playwright is injected, never imported.

    ``page`` is a live Playwright page supplied by the embedding product, so
    this module imports nothing browser-related. Intended mapping:

    - ``snapshot`` -> ``page.accessibility.snapshot(interesting_only=True)``,
      flattened depth-first to ``{role, name, value, enabled}`` nodes. The
      driver numbers them 1..N; this transport keeps the matching
      ``page.get_by_role(role, name=name, exact=True)`` locators so a ref can
      be acted on for the lifetime of that snapshot.
    - ``click`` -> ``locator(ref).click()``
    - ``fill``  -> ``locator(ref).fill(text)``
    - ``press`` -> ``page.keyboard.press(key)``

    Without an injected page every call raises ``RuntimeError``.
    """

    def __init__(self, page: Any | None = None) -> None:
        self.page = page
        self._locators: dict[int, Any] = {}

    def call(self, method: str, params: dict) -> dict:
        if self.page is None:
            raise RuntimeError("playwright not installed")
        if method == "snapshot":
            tree = self.page.accessibility.snapshot(interesting_only=True) or {}
            elements = _flatten_ax(tree)
            self._locators = {}
            for ref, element in enumerate(elements, start=1):
                try:
                    self._locators[ref] = self.page.get_by_role(
                        element["role"], name=element["name"], exact=True)
                except Exception:  # non-ARIA roles (generic, StaticText, ...) stay unlocatable
                    self._locators[ref] = None
            return {"elements": elements}
        if method == "press":
            self.page.keyboard.press(params["key"])
            return {"ok": True}
        if method in ("click", "fill"):
            locator = self._locator(params["ref"])
            if method == "click":
                locator.click()
            else:
                locator.fill(params["text"])
            return {"ok": True}
        raise ValueError(f"unknown transport method {method!r}")

    def _locator(self, ref: int) -> Any:
        locator = self._locators.get(ref)
        if locator is None:
            raise RuntimeError(f"no locator for ref {ref!r}; call snapshot() first")
        return locator
