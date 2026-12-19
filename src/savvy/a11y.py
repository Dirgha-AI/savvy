"""Cross-platform accessibility adapters over injectable JSON/text transports.

Savvy's accessibility layer is observe-only and stdlib-only. Each platform
adapter (Linux AT-SPI, Windows UIA, macOS AX, AccessKit-style JSON) reads a
platform-shaped payload through an injected transport and normalizes it into
one :class:`CanonicalTree` with stable 1-based refs, deterministic ids,
canonical roles, names, values, states, actions and bounds.

No platform library is bundled or imported at module scope. A backend that is
absent (no transport injected, a transport error, or a malformed payload)
returns an honest unavailable tree (``available=False`` with a reason) instead
of inventing elements. Tree size is bounded by ``max_nodes`` and
``max_depth``; truncation is recorded in ``warnings`` and ``truncated``.

Adapters never actuate. :class:`ObserveOnlySession` exposes snapshot/lookup
and a gate-first ``propose`` call that classifies an action through
``savvy.gate`` and returns a proposal marked ``executed=False``; it has no
dispatch path.

Backend license metadata lives in :data:`ADAPTER_BACKENDS` and is documented,
not bundled. ``scripts/license_scan.py`` checks it (and the rest of the tree)
for forbidden strong-copyleft linkage/imports.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .gate import Action, GateDecision, Risk, classify

DEFAULT_MAX_NODES = 2000
DEFAULT_MAX_DEPTH = 64
# Hard recursion guard while extracting raw platform payloads. Normalization
# applies the caller's smaller max_depth before any canonical node is built.
_EXTRACT_DEPTH_LIMIT = 256

#: Documented backend/license metadata. Nothing here is vendored or linked;
#: ``bundled`` is always False and the core imports no platform library.
ADAPTER_BACKENDS: dict[str, dict[str, Any]] = {
    "atspi": {
        "adapter": "atspi",
        "backend": "AT-SPI2 over D-Bus",
        "spdx": "LGPL-2.1-only",
        "linkage": "external-dbus-boundary",
        "bundled": False,
        "python_imports": (),
        "notes": (
            "D-Bus client boundary only; no gi/pyatspi import in core and no "
            "library bundled. Transport payload is a JSON/text D-Bus reply."
        ),
    },
    "uia": {
        "adapter": "uia",
        "backend": "Windows UI Automation (System.Windows.Automation)",
        "spdx": "Proprietary-OS-API",
        "linkage": "os-api",
        "bundled": False,
        "python_imports": (),
        "notes": (
            "OS-provided UI Automation API; core parses UIA-shaped JSON only "
            "and spawns no PowerShell in the adapter."
        ),
    },
    "ax": {
        "adapter": "ax",
        "backend": "macOS Accessibility (AXUIElement)",
        "spdx": "Proprietary-OS-API",
        "linkage": "os-api",
        "bundled": False,
        "python_imports": (),
        "notes": (
            "OS-provided Accessibility API; core parses AXUIElement-shaped "
            "JSON only and imports no pyobjc or osascript bridge."
        ),
    },
    "accesskit": {
        "adapter": "accesskit",
        "backend": "AccessKit-style JSON node tree",
        "spdx": "BSD-3-Clause",
        "linkage": "schema-only",
        "bundled": False,
        "python_imports": (),
        "notes": (
            "JSON node schema only; no crate, binding or library is bundled."
        ),
    },
}


class A11yUnavailable(RuntimeError):
    """An accessibility backend is absent or failed; never raised by adapters."""


class _Malformed(ValueError):
    """Internal parse failure converted into an honest unavailable tree."""


# -- transports -------------------------------------------------------------
@runtime_checkable
class A11yTransport(Protocol):
    """Injected read-only source: returns a JSON text or decoded payload."""

    def read(self) -> object:
        ...


class JsonTextTransport:
    """Injectable fixture transport: canned JSON text/dict/list or an error.

    Models the D-Bus/OS reply seam without importing a bus or platform library.
    ``payload`` may be a value or a zero-argument callable; ``error`` makes
    ``read()`` raise on every call so tests can exercise fail-closed paths.
    """

    def __init__(self, payload: object = None, *, error: Exception | None = None):
        self._payload = payload
        self._error = error
        self.calls = 0

    def read(self) -> object:
        self.calls += 1
        if self._error is not None:
            raise self._error
        payload = self._payload() if callable(self._payload) else self._payload
        return payload


# -- canonical model --------------------------------------------------------
@dataclass(frozen=True)
class CanonicalNode:
    """One normalized accessibility node with a stable ref and deterministic id."""

    ref: int
    id: str
    role: str
    raw_role: str
    name: str
    value: str = ""
    description: str = ""
    states: frozenset[str] = frozenset()
    actions: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None
    children: tuple["CanonicalNode", ...] = ()

    @property
    def enabled(self) -> bool:
        return "enabled" in self.states and "disabled" not in self.states

    @property
    def visible(self) -> bool:
        return "visible" in self.states and "offscreen" not in self.states


@dataclass(frozen=True)
class CanonicalTree:
    """Normalized observe-only tree; unavailable trees carry a reason."""

    source: str
    app: str = ""
    window: str = ""
    root: CanonicalNode | None = None
    node_count: int = 0
    truncated: bool = False
    warnings: tuple[str, ...] = ()
    available: bool = True
    reason: str = ""

    def nodes(self) -> tuple[CanonicalNode, ...]:
        """Pre-order tuple of every node (empty when unavailable)."""
        if self.root is None:
            return ()
        out: list[CanonicalNode] = []
        stack: list[CanonicalNode] = [self.root]
        while stack:
            node = stack.pop()
            out.append(node)
            stack.extend(reversed(node.children))
        return tuple(out)

    def ref(self, ref: int) -> CanonicalNode | None:
        """Node by 1-based ref, or None."""
        for node in self.nodes():
            if node.ref == ref:
                return node
        return None

    def _matches_role(self, node: CanonicalNode, role_key: str | None) -> bool:
        if role_key is None:
            return True
        return role_key in {_role_lookup_key(node.role), _role_lookup_key(node.raw_role)}

    def _visible_nodes(self, include_hidden: bool) -> list[CanonicalNode]:
        nodes = self.nodes()
        if include_hidden:
            return list(nodes)
        return [node for node in nodes if node.visible and node.enabled]

    def find(self, name: str, role: str | None = None, *,
             include_hidden: bool = False) -> CanonicalNode | None:
        """Exact semantic lookup by name (then value/description), casefolded.

        Hidden or disabled nodes are skipped unless ``include_hidden=True``.
        ``role`` matches either the canonical role or the platform raw role.
        """
        target = _norm_name(name)
        if not target:
            return None
        role_key = _role_lookup_key(role) if role is not None else None
        nodes = self._visible_nodes(include_hidden)
        for node in nodes:
            if self._matches_role(node, role_key) and _norm_name(node.name) == target:
                return node
        for node in nodes:
            if not self._matches_role(node, role_key):
                continue
            if _norm_name(node.value) == target or _norm_name(node.description) == target:
                return node
        return None

    def find_contains(self, text: str, role: str | None = None, *,
                      include_hidden: bool = False) -> CanonicalNode | None:
        """Substring semantic lookup over name, then value/description."""
        needle = _norm_name(text)
        if not needle:
            return None
        role_key = _role_lookup_key(role) if role is not None else None
        nodes = self._visible_nodes(include_hidden)
        for node in nodes:
            if self._matches_role(node, role_key) and needle in _norm_name(node.name):
                return node
        for node in nodes:
            if not self._matches_role(node, role_key):
                continue
            if needle in _norm_name(node.value) or needle in _norm_name(node.description):
                return node
        return None

    def find_by_role(self, role: str, *,
                     include_hidden: bool = False) -> CanonicalNode | None:
        """First visible/enabled node matching a canonical or raw role."""
        role_key = _role_lookup_key(role)
        if not role_key:
            return None
        for node in self._visible_nodes(include_hidden):
            if self._matches_role(node, role_key):
                return node
        return None

    def summary(self) -> str:
        if not self.available:
            return f"{self.source}: unavailable ({self.reason})"
        suffix = " (truncated)" if self.truncated else ""
        return (f"{self.source}: {self.node_count} nodes, app={self.app!r}, "
                f"window={self.window!r}{suffix}")


# -- coercion and normalization helpers ------------------------------------
def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return ""


def _clean_text(value: object) -> str:
    return " ".join(_as_text(value).split())


def _norm_name(value: object) -> str:
    return _clean_text(value).casefold()


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if math.isfinite(number) else None
    return None


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return default


def _first(mapping: dict, *keys: str):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _first_nonempty(mapping: dict, *keys: str) -> str:
    for key in keys:
        if key in mapping:
            value = _clean_text(mapping[key])
            if value:
                return value
    return ""


def _parse_bounds(value: object) -> tuple[int, int, int, int] | None:
    if isinstance(value, dict):
        x = _as_int(_first(value, "x", "X"))
        y = _as_int(_first(value, "y", "Y"))
        w = _as_int(_first(value, "width", "w", "Width"))
        h = _as_int(_first(value, "height", "h", "Height"))
        if None in (x, y, w, h):
            return None
        return int(x), int(y), max(0, int(w)), max(0, int(h))
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        numbers = [_as_int(item) for item in value[:4]]
        if any(number is None for number in numbers):
            return None
        x, y, w, h = (int(number) for number in numbers)  # type: ignore[arg-type]
        return x, y, max(0, w), max(0, h)
    return None


def _first_bounds(raw: dict, *keys: str) -> tuple[int, int, int, int] | None:
    for key in keys:
        if key in raw:
            parsed = _parse_bounds(raw[key])
            if parsed is not None:
                return parsed
    return None


def _position_size_bounds(position: object, size: object) -> tuple[int, int, int, int] | None:
    if isinstance(position, dict):
        x = _as_int(_first(position, "x", "X"))
        y = _as_int(_first(position, "y", "Y"))
    elif isinstance(position, (list, tuple)) and len(position) >= 2:
        x, y = _as_int(position[0]), _as_int(position[1])
    else:
        return None
    if isinstance(size, dict):
        w = _as_int(_first(size, "width", "w", "Width"))
        h = _as_int(_first(size, "height", "h", "Height"))
    elif isinstance(size, (list, tuple)) and len(size) >= 2:
        w, h = _as_int(size[0]), _as_int(size[1])
    else:
        return None
    if None in (x, y, w, h):
        return None
    return int(x), int(y), max(0, int(w)), max(0, int(h))


def _text_list(value: object, field: str, warnings: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple, set, frozenset)):
        warnings.append(f"{field}: expected list, got {type(value).__name__}")
        return ()
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            if item.strip():
                out.append(item)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            out.append(str(item))
        else:
            warnings.append(f"{field}: ignored {type(item).__name__}")
    return tuple(out)


def _decode_json_payload(payload: object) -> object:
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            raise _Malformed("empty payload")
        decoder = json.JSONDecoder()
        offsets = [0]
        position = 0
        for line in text.splitlines(True):
            if line.strip().startswith(("[", "{")):
                offsets.append(position)
            position += len(line)
        seen: set[int] = set()
        for offset in offsets:
            if offset in seen:
                continue
            seen.add(offset)
            try:
                value, _ = decoder.raw_decode(text[offset:].lstrip())
                return value
            except ValueError:
                continue
        raise _Malformed("payload is not valid JSON")
    return payload


# -- role/state/action normalization ---------------------------------------
def _role_lookup_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean_text(value).casefold())


_ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "application": ("application", "axapplication", "axapp"),
    "window": ("window", "frame", "axwindow", "axframe"),
    "dialog": ("dialog", "axdialog"),
    "button": ("button", "push button", "pushbutton", "axbutton",
               "toggle button", "split button"),
    "input": ("entry", "edit", "text field", "textfield", "axtextfield",
              "axtextarea", "text input", "textinput", "search box",
              "axsearchfield"),
    "text": ("label", "text", "static text", "statictext", "axstatictext",
             "heading", "axheading"),
    "link": ("link", "hyperlink", "axlink"),
    "image": ("image", "aximage", "picture"),
    "checkbox": ("check box", "checkbox", "axcheckbox"),
    "radio": ("radio button", "radiobutton", "axradiobutton"),
    "combobox": ("combo box", "combobox", "axcombobox"),
    "menuitem": ("menu item", "menuitem", "axmenuitem"),
    "menu": ("menu", "axmenu"),
    "list": ("list", "axlist"),
    "listitem": ("list item", "listitem", "axlistitem", "axrow"),
    "tab": ("tab", "tab item", "tabitem", "axtab"),
    "slider": ("slider", "axslider"),
    "scrollbar": ("scroll bar", "scrollbar", "axscrollbar"),
    "progressbar": ("progress bar", "progressbar", "axprogressindicator"),
    "toolbar": ("toolbar", "axtoolbar"),
    "pane": ("pane", "panel", "group", "axgroup"),
    "table": ("table", "axtable", "data grid", "datagrid"),
    "cell": ("cell", "axcell", "data grid cell", "datagridcell"),
}
_ROLE_MAP: dict[str, str] = {}
for _canonical, _aliases in _ROLE_ALIASES.items():
    for _alias in _aliases:
        _ROLE_MAP[_role_lookup_key(_alias)] = _canonical


def _canonical_role(raw_role: object) -> str:
    text = _clean_text(raw_role)
    if not text:
        return "unknown"
    mapped = _ROLE_MAP.get(_role_lookup_key(text))
    if mapped is not None:
        return mapped
    fallback = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")
    return fallback or "unknown"


_STATE_MAP: dict[str, str] = {
    "showing": "visible",
    "shown": "visible",
    "visible": "visible",
    "enabled": "enabled",
    "sensitive": "enabled",
    "disabled": "disabled",
    "insensitive": "disabled",
    "focused": "focused",
    "has_focus": "focused",
    "keyboard_focus": "focused",
    "axfocused": "focused",
    "checked": "checked",
    "selected": "selected",
    "axselected": "selected",
    "expanded": "expanded",
    "axexpanded": "expanded",
    "collapsed": "collapsed",
    "editable": "editable",
    "read_only": "readonly",
    "readonly": "readonly",
    "pressed": "pressed",
    "offscreen": "offscreen",
    "hidden": "offscreen",
    "invisible": "offscreen",
    "axhidden": "offscreen",
    "focusable": "focusable",
    "modal": "modal",
    "busy": "busy",
    "required": "required",
    "invalid": "invalid",
    "mixed": "mixed",
}


def _state_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_")


def _canonical_states(raw_states: tuple[str, ...], enabled: bool,
                      visible: bool) -> frozenset[str]:
    mapped: set[str] = set()
    for raw in raw_states:
        key = _state_key(raw)
        if not key:
            continue
        mapped.add(_STATE_MAP.get(key, key))
    if "disabled" in mapped:
        enabled = False
    if "offscreen" in mapped:
        visible = False
    mapped.discard("enabled")
    mapped.discard("disabled")
    mapped.add("enabled" if enabled else "disabled")
    mapped.discard("visible")
    mapped.discard("offscreen")
    mapped.add("visible" if visible else "offscreen")
    return frozenset(mapped)


_ACTION_MAP: dict[str, str] = {
    "click": "click",
    "press": "click",
    "invoke": "click",
    "invokepattern": "click",
    "axpress": "click",
    "activate": "click",
    "doaction": "click",
    "focus": "focus",
    "setfocus": "focus",
    "axfocus": "focus",
    "setvalue": "set_value",
    "setvaluepattern": "set_value",
    "axsetvalue": "set_value",
    "settext": "set_value",
    "type": "type",
    "typetext": "type",
    "toggle": "toggle",
    "axtoggle": "toggle",
    "togglepattern": "toggle",
    "select": "select",
    "axselect": "select",
    "selectionitempattern": "select",
    "expand": "expand",
    "axexpand": "expand",
    "expandcollapse": "expand",
    "expandcollapsepattern": "expand",
    "scroll": "scroll",
    "scrollpattern": "scroll",
    "scrollintoview": "scroll",
    "increment": "increment",
    "decrement": "decrement",
    "showmenu": "show_menu",
}


def _canonical_actions(raw_actions: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in raw_actions:
        key = re.sub(r"[^a-z0-9]+", "", raw.strip().casefold())
        if not key:
            continue
        mapped = _ACTION_MAP.get(key)
        if mapped is None:
            mapped = re.sub(r"[^a-z0-9]+", "_", raw.strip().casefold()).strip("_")
        if mapped and mapped not in out:
            out.append(mapped)
    return tuple(out)


# -- raw extraction ---------------------------------------------------------
@dataclass
class _RawNode:
    role: str
    name: str = ""
    value: str = ""
    description: str = ""
    states: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None
    enabled: bool = True
    visible: bool = True
    children: tuple["_RawNode", ...] = ()


@dataclass
class _Extracted:
    app: str = ""
    window: str = ""
    root: _RawNode | None = None
    warnings: tuple[str, ...] = ()


def _normalize(source: str, extracted: _Extracted, max_nodes: int,
               max_depth: int) -> CanonicalTree:
    warnings = list(extracted.warnings)
    state = {"count": 0, "truncated": False, "ids": set(),
             "nodes_warned": False, "depth_warned": False}

    def warn(message: str) -> None:
        if message not in warnings:
            warnings.append(message)

    def build(raw: _RawNode, path: tuple[int, ...], depth: int) -> CanonicalNode | None:
        if state["count"] >= max_nodes:
            state["truncated"] = True
            if not state["nodes_warned"]:
                warn(f"tree truncated at max_nodes={max_nodes}")
                state["nodes_warned"] = True
            return None
        if depth > max_depth:
            state["truncated"] = True
            if not state["depth_warned"]:
                warn(f"tree truncated at max_depth={max_depth}")
                state["depth_warned"] = True
            return None
        state["count"] += 1
        ref = state["count"]
        raw_role = _clean_text(raw.role) or "unknown"
        role = _canonical_role(raw_role)
        name = _clean_text(raw.name)
        value = _clean_text(raw.value)
        description = _clean_text(raw.description)
        states = _canonical_states(raw.states, raw.enabled, raw.visible)
        actions = _canonical_actions(raw.actions)

        children: list[CanonicalNode] = []
        if depth >= max_depth and raw.children:
            state["truncated"] = True
            if not state["depth_warned"]:
                warn(f"tree truncated at max_depth={max_depth}")
                state["depth_warned"] = True
        else:
            for index, child in enumerate(raw.children):
                if state["count"] >= max_nodes:
                    state["truncated"] = True
                    if not state["nodes_warned"]:
                        warn(f"tree truncated at max_nodes={max_nodes}")
                        state["nodes_warned"] = True
                    break
                built = build(child, path + (index,), depth + 1)
                if built is not None:
                    children.append(built)

        digest = hashlib.sha256(
            f"{source}|{'/'.join(str(p) for p in path)}|{raw_role}|{_norm_name(name)}"
            .encode("utf-8")
        ).hexdigest()[:16]
        node_id = f"{source}:{digest}"
        suffix = 2
        while node_id in state["ids"]:
            node_id = f"{source}:{digest}-{suffix}"
            suffix += 1
        state["ids"].add(node_id)
        return CanonicalNode(
            ref=ref,
            id=node_id,
            role=role,
            raw_role=raw_role,
            name=name,
            value=value,
            description=description,
            states=states,
            actions=actions,
            bounds=raw.bounds,
            children=tuple(children),
        )

    root = build(extracted.root, (), 0) if extracted.root is not None else None
    return CanonicalTree(
        source=source,
        app=_clean_text(extracted.app),
        window=_clean_text(extracted.window),
        root=root,
        node_count=state["count"],
        truncated=state["truncated"],
        warnings=tuple(warnings),
        available=True,
        reason="",
    )


# -- adapters ---------------------------------------------------------------
class A11yAdapter:
    """Base observe-only adapter over an injected transport."""

    name = "base"
    backend_key = "base"

    def __init__(self, transport: A11yTransport | None = None, *,
                 max_nodes: int = DEFAULT_MAX_NODES,
                 max_depth: int = DEFAULT_MAX_DEPTH):
        if isinstance(max_nodes, bool) or not isinstance(max_nodes, int) or max_nodes < 1:
            raise ValueError(f"max_nodes must be a positive int, got {max_nodes!r}")
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise ValueError(f"max_depth must be a non-negative int, got {max_depth!r}")
        self.transport = transport
        self.max_nodes = max_nodes
        self.max_depth = max_depth
        self.reads = 0
        self.last_tree: CanonicalTree | None = None

    @property
    def backend(self) -> dict[str, Any]:
        return dict(ADAPTER_BACKENDS[self.backend_key])

    def _unavailable(self, reason: str) -> CanonicalTree:
        tree = CanonicalTree(source=self.name, available=False, reason=reason)
        self.last_tree = tree
        return tree

    def _extract(self, payload: object) -> _Extracted:
        raise NotImplementedError

    def snapshot(self) -> CanonicalTree:
        """Read one tree; absent/error/malformed backends return unavailable."""
        if self.transport is None:
            return self._unavailable(
                f"{self.name} backend unavailable: no transport injected "
                "(platform backend not bundled)"
            )
        self.reads += 1
        try:
            payload = self.transport.read()
        except Exception as exc:
            return self._unavailable(
                f"{self.name} backend unavailable: transport error: "
                f"{type(exc).__name__}: {exc}"
            )
        try:
            extracted = self._extract(payload)
        except _Malformed as exc:
            return self._unavailable(
                f"{self.name} backend unavailable: malformed payload: {exc}"
            )
        except Exception as exc:
            return self._unavailable(
                f"{self.name} backend unavailable: {type(exc).__name__}: {exc}"
            )
        if extracted.root is None:
            return self._unavailable(
                f"{self.name} backend unavailable: malformed payload: missing root"
            )
        tree = _normalize(self.name, extracted, self.max_nodes, self.max_depth)
        self.last_tree = tree
        return tree

    def observe(self) -> CanonicalTree:
        """Alias for :meth:`snapshot`; adapters expose no actuation path."""
        return self.snapshot()


def _atspi_node(raw: object, warnings: list[str], depth: int,
                path: str) -> _RawNode:
    if not isinstance(raw, dict):
        raise _Malformed(f"{path}: expected node object, got {type(raw).__name__}")
    role = _first_nonempty(raw, "role")
    name = _clean_text(raw.get("name"))
    value = _clean_text(_first(raw, "value", "text"))
    description = _clean_text(raw.get("description"))
    states = _text_list(raw.get("states"), "states", warnings)
    actions = _text_list(
        _first(raw, "actions", "action_names", "actions_names"),
        "actions", warnings,
    )
    bounds = _first_bounds(raw, "extents", "bounds")
    if bounds is None:
        bounds = _position_size_bounds(
            _first(raw, "position", "pos"), _first(raw, "size")
        )
    if bounds is None:
        warnings.append(f"missing geometry: {role or 'node'} {name!r}")

    state_keys = {state.casefold() for state in states}
    enabled = "enabled" in state_keys or "sensitive" in state_keys
    visible = "showing" in state_keys or "visible" in state_keys

    children: list[_RawNode] = []
    children_raw = raw.get("children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            warnings.append(
                f"children of {role or 'node'!r}: expected list, "
                f"got {type(children_raw).__name__}"
            )
        elif depth >= _EXTRACT_DEPTH_LIMIT:
            warnings.append(f"children of {role or 'node'!r}: extraction depth limit reached")
        else:
            for index, child in enumerate(children_raw):
                if not isinstance(child, dict):
                    warnings.append(
                        f"child of {role or 'node'!r}: expected object, "
                        f"got {type(child).__name__}"
                    )
                    continue
                children.append(
                    _atspi_node(child, warnings, depth + 1, f"{path}.children[{index}]")
                )
    return _RawNode(
        role=role,
        name=name,
        value=value,
        description=description,
        states=states,
        actions=actions,
        bounds=bounds,
        enabled=enabled,
        visible=visible,
        children=tuple(children),
    )


class AtspiAdapter(A11yAdapter):
    """Linux AT-SPI2 adapter over a D-Bus JSON/text fixture transport."""

    name = "atspi"
    backend_key = "atspi"

    def _extract(self, payload: object) -> _Extracted:
        data = _decode_json_payload(payload)
        if not isinstance(data, dict):
            raise _Malformed(f"expected object, got {type(data).__name__}")
        raw_root = data.get("root")
        if not isinstance(raw_root, dict):
            raw_root = data
        warnings: list[str] = []
        root = _atspi_node(raw_root, warnings, 0, "root")
        app = _clean_text(
            _first(data, "app", "application") or root.name
        )
        window = _clean_text(data.get("window") or "")
        if not window and _canonical_role(root.role) == "window":
            window = root.name
        return _Extracted(app=app, window=window, root=root, warnings=tuple(warnings))


def _uia_role(raw: dict) -> str:
    return _first_nonempty(
        raw, "role", "ControlType", "control_type", "controlType"
    )


def _uia_node(raw: object, warnings: list[str], depth: int, path: str) -> _RawNode:
    if not isinstance(raw, dict):
        raise _Malformed(f"{path}: expected node object, got {type(raw).__name__}")
    role = _uia_role(raw)
    if not role:
        raise _Malformed(f"{path}: node missing role")
    if role.casefold().startswith("controltype."):
        role = role[len("ControlType."):]
    name = _clean_text(_first(raw, "name", "Name"))
    value = _clean_text(_first(raw, "value", "Value"))
    description = _clean_text(_first(raw, "description", "HelpText", "help_text"))
    bounds = _first_bounds(
        raw, "bounds", "BoundingRectangle", "bounding_rectangle"
    )
    if bounds is None:
        warnings.append(f"missing geometry: {role} {name!r}")
    enabled_raw = _first(raw, "enabled", "IsEnabled", "is_enabled")
    enabled = True if enabled_raw is None else _as_bool(enabled_raw, True)
    offscreen_raw = _first(raw, "offscreen", "IsOffscreen", "is_offscreen")
    offscreen = False if offscreen_raw is None else _as_bool(offscreen_raw, False)
    visible = not offscreen

    states = list(_text_list(_first(raw, "states"), "states", warnings))
    for keys, state in (
        (("focused", "HasKeyboardFocus", "has_keyboard_focus"), "focused"),
        (("selected", "IsSelected", "is_selected"), "selected"),
        (("expanded", "IsExpanded", "is_expanded"), "expanded"),
        (("focusable", "IsKeyboardFocusable", "is_keyboard_focusable"), "focusable"),
    ):
        value_raw = _first(raw, *keys)
        if value_raw is not None and _as_bool(value_raw, False):
            states.append(state)
    actions = _text_list(
        _first(raw, "actions", "patterns", "supported_patterns"),
        "actions", warnings,
    )

    children: list[_RawNode] = []
    children_raw = _first(raw, "children", "Children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            warnings.append(
                f"children of {role!r}: expected list, "
                f"got {type(children_raw).__name__}"
            )
        elif depth >= _EXTRACT_DEPTH_LIMIT:
            warnings.append(f"children of {role!r}: extraction depth limit reached")
        else:
            for index, child in enumerate(children_raw):
                if not isinstance(child, dict):
                    warnings.append(
                        f"child of {role!r}: expected object, "
                        f"got {type(child).__name__}"
                    )
                    continue
                try:
                    children.append(
                        _uia_node(child, warnings, depth + 1,
                                  f"{path}.children[{index}]")
                    )
                except _Malformed as exc:
                    warnings.append(str(exc))
    return _RawNode(
        role=role,
        name=name,
        value=value,
        description=description,
        states=tuple(states),
        actions=actions,
        bounds=bounds,
        enabled=enabled,
        visible=visible,
        children=tuple(children),
    )


class UiaAdapter(A11yAdapter):
    """Windows UIA-shaped tree adapter (nested nodes or flat driver rows)."""

    name = "uia"
    backend_key = "uia"

    def _extract(self, payload: object) -> _Extracted:
        data = _decode_json_payload(payload)
        warnings: list[str] = []
        wrapper: dict = {}
        if isinstance(data, dict) and isinstance(data.get("root"), (dict, list)):
            wrapper = data
            root_payload = data["root"]
        elif isinstance(data, dict):
            wrapper = data
            root_payload = data
        elif isinstance(data, list):
            root_payload = data
        else:
            raise _Malformed(f"expected object or list, got {type(data).__name__}")

        app = _clean_text(_first(wrapper, "app", "application"))
        window = _clean_text(wrapper.get("window"))
        if isinstance(root_payload, list):
            children: list[_RawNode] = []
            for index, item in enumerate(root_payload):
                if not isinstance(item, dict):
                    warnings.append(
                        f"child[{index}]: expected object, got {type(item).__name__}"
                    )
                    continue
                try:
                    children.append(
                        _uia_node(item, warnings, 1, f"child[{index}]")
                    )
                except _Malformed as exc:
                    warnings.append(str(exc))
            root = _RawNode(
                role="application",
                name=app,
                children=tuple(children),
            )
        else:
            root = _uia_node(root_payload, warnings, 0, "root")
        if not window and _canonical_role(root.role) == "window":
            window = root.name
        return _Extracted(app=app, window=window, root=root, warnings=tuple(warnings))


def _ax_node(raw: object, warnings: list[str], depth: int, path: str) -> _RawNode:
    if not isinstance(raw, dict):
        raise _Malformed(f"{path}: expected node object, got {type(raw).__name__}")
    role = _first_nonempty(raw, "AXRole", "role") or "AXUnknown"
    title = _clean_text(_first(raw, "AXTitle", "title"))
    description = _clean_text(_first(raw, "AXDescription", "description"))
    value = _clean_text(_first(raw, "AXValue", "value"))
    name = title or description
    bounds = _first_bounds(raw, "frame", "AXFrame", "bounds")
    if bounds is None:
        bounds = _position_size_bounds(
            _first(raw, "AXPosition", "position"),
            _first(raw, "AXSize", "size"),
        )
    if bounds is None:
        warnings.append(f"missing geometry: {role} {name!r}")
    enabled_raw = _first(raw, "AXEnabled", "enabled")
    enabled = True if enabled_raw is None else _as_bool(enabled_raw, True)
    hidden_raw = _first(raw, "AXHidden", "hidden")
    offscreen_raw = _first(raw, "AXOffscreen", "offscreen")
    visible = not (
        _as_bool(hidden_raw, False) or _as_bool(offscreen_raw, False)
    )

    states = list(_text_list(_first(raw, "states"), "states", warnings))
    for keys, state in (
        (("AXFocused", "focused"), "focused"),
        (("AXSelected", "selected"), "selected"),
        (("AXExpanded", "expanded"), "expanded"),
        (("AXChecked", "checked"), "checked"),
    ):
        value_raw = _first(raw, *keys)
        if value_raw is not None and _as_bool(value_raw, False):
            states.append(state)
    actions = _text_list(
        _first(raw, "AXActions", "AXActionNames", "actions"),
        "actions", warnings,
    )

    children: list[_RawNode] = []
    children_raw = _first(raw, "AXChildren", "children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            raise _Malformed(
                f"{path}: AXChildren must be a list, "
                f"got {type(children_raw).__name__}"
            )
        if depth >= _EXTRACT_DEPTH_LIMIT:
            warnings.append(f"{path}: extraction depth limit reached")
        else:
            for index, child in enumerate(children_raw):
                if not isinstance(child, dict):
                    raise _Malformed(
                        f"{path}.AXChildren[{index}]: expected object, "
                        f"got {type(child).__name__}"
                    )
                children.append(
                    _ax_node(child, warnings, depth + 1,
                             f"{path}.AXChildren[{index}]")
                )
    return _RawNode(
        role=role,
        name=name,
        value=value,
        description=description,
        states=tuple(states),
        actions=actions,
        bounds=bounds,
        enabled=enabled,
        visible=visible,
        children=tuple(children),
    )


class AxAdapter(A11yAdapter):
    """macOS AXUIElement-shaped tree adapter."""

    name = "ax"
    backend_key = "ax"

    def _extract(self, payload: object) -> _Extracted:
        data = _decode_json_payload(payload)
        if not isinstance(data, dict):
            raise _Malformed(f"expected object, got {type(data).__name__}")
        if isinstance(data.get("root"), dict):
            wrapper = data
            raw_root = data["root"]
        else:
            wrapper = data
            raw_root = data
        warnings: list[str] = []
        root = _ax_node(raw_root, warnings, 0, "root")
        app = _clean_text(_first(wrapper, "app", "application"))
        window = _clean_text(wrapper.get("window"))
        if not window and _canonical_role(root.role) == "window":
            window = root.name
        return _Extracted(app=app, window=window, root=root, warnings=tuple(warnings))


def _ak_node(raw: object, warnings: list[str], depth: int, path: str) -> _RawNode:
    if not isinstance(raw, dict):
        raise _Malformed(f"{path}: expected node object, got {type(raw).__name__}")
    role = _first_nonempty(raw, "role", "Role")
    if not role:
        raise _Malformed(f"{path}: node missing role")
    name = _clean_text(_first(raw, "label", "name", "Label", "Name"))
    value = _clean_text(_first(raw, "value", "Value"))
    description = _clean_text(_first(raw, "description", "Description"))
    bounds = _first_bounds(
        raw, "bounds", "BoundingBox", "bounding_box", "frame"
    )
    if bounds is None:
        warnings.append(f"missing geometry: {role} {name!r}")
    enabled_raw = _first(raw, "enabled", "Enabled")
    disabled_raw = _first(raw, "disabled", "Disabled")
    if enabled_raw is not None:
        enabled = _as_bool(enabled_raw, True)
    elif disabled_raw is not None:
        enabled = not _as_bool(disabled_raw, False)
    else:
        enabled = True
    hidden_raw = _first(raw, "hidden", "Hidden")
    offscreen_raw = _first(raw, "offscreen", "Offscreen")
    visible = not (
        _as_bool(hidden_raw, False) or _as_bool(offscreen_raw, False)
    )

    states = list(_text_list(
        _first(raw, "states", "flags", "States"), "states", warnings
    ))
    for keys, state in (
        (("focused", "Focused"), "focused"),
        (("selected", "Selected"), "selected"),
        (("checked", "Checked"), "checked"),
        (("expanded", "Expanded"), "expanded"),
        (("pressed", "Pressed"), "pressed"),
    ):
        value_raw = _first(raw, *keys)
        if value_raw is not None and _as_bool(value_raw, False):
            states.append(state)
    actions = _text_list(
        _first(raw, "actions", "Actions", "action_names"),
        "actions", warnings,
    )

    children: list[_RawNode] = []
    children_raw = _first(raw, "children", "Children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            warnings.append(
                f"children of {role!r}: expected list, "
                f"got {type(children_raw).__name__}"
            )
        elif depth >= _EXTRACT_DEPTH_LIMIT:
            warnings.append(f"children of {role!r}: extraction depth limit reached")
        else:
            for index, child in enumerate(children_raw):
                if not isinstance(child, dict):
                    warnings.append(
                        f"child of {role!r}: expected object, "
                        f"got {type(child).__name__}"
                    )
                    continue
                try:
                    children.append(
                        _ak_node(child, warnings, depth + 1,
                                 f"{path}.children[{index}]")
                    )
                except _Malformed as exc:
                    warnings.append(str(exc))
    return _RawNode(
        role=role,
        name=name,
        value=value,
        description=description,
        states=tuple(states),
        actions=actions,
        bounds=bounds,
        enabled=enabled,
        visible=visible,
        children=tuple(children),
    )


class AccessKitAdapter(A11yAdapter):
    """Cross-platform AccessKit-style JSON node tree adapter."""

    name = "accesskit"
    backend_key = "accesskit"

    def _extract(self, payload: object) -> _Extracted:
        data = _decode_json_payload(payload)
        if not isinstance(data, dict):
            raise _Malformed(f"expected object, got {type(data).__name__}")
        if isinstance(data.get("root"), dict):
            wrapper = data
            raw_root = data["root"]
        else:
            wrapper = data
            raw_root = data
        warnings: list[str] = []
        root = _ak_node(raw_root, warnings, 0, "root")
        app = _clean_text(_first(wrapper, "app", "application"))
        window = _clean_text(wrapper.get("window"))
        if not window and _canonical_role(root.role) == "window":
            window = root.name
        return _Extracted(app=app, window=window, root=root, warnings=tuple(warnings))


# -- observe-only, gate-first session --------------------------------------
@dataclass(frozen=True)
class ActionProposal:
    """Gate-first classification of a proposed action; never executed here."""

    kind: str
    text: str
    target_ref: int | None
    risk: Risk
    decision: GateDecision
    reason: str
    executed: bool = False


class ObserveOnlySession:
    """Observe/find through an adapter; classify proposals without dispatch."""

    def __init__(self, adapter: A11yAdapter):
        self.adapter = adapter
        self.tree: CanonicalTree | None = None

    def observe(self) -> CanonicalTree:
        """Read one snapshot from the adapter (the only transport read path)."""
        self.tree = self.adapter.snapshot()
        return self.tree

    def find(self, name: str, role: str | None = None, *,
             include_hidden: bool = False) -> CanonicalNode | None:
        tree = self.tree if self.tree is not None else self.observe()
        return tree.find(name, role=role, include_hidden=include_hidden)

    def propose(self, kind: str, *, ref: int | None = None,
                text: str = "") -> ActionProposal:
        """Classify an action through the gate; return it with executed=False.

        The gate runs first on the action itself. This session has no
        dispatch method, so even an ALLOW proposal is only a proposal.
        """
        action = Action(
            kind=_clean_text(kind),
            text=str(text),
            target="element" if ref is not None else "",
        )
        risk, decision, reason = classify(action)
        return ActionProposal(
            kind=action.kind,
            text=action.text,
            target_ref=ref,
            risk=risk,
            decision=decision,
            reason=reason,
            executed=False,
        )
