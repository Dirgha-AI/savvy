"""Linux AT-SPI2 perception driver (fake-data tests on Windows).

The real path is pyatspi (or gi's Atspi) over the D-Bus accessibility bus;
AT-SPI2 is enabled with
``gsettings set org.gnome.desktop.interface toolkit-accessibility true``.
Those imports are lazy and belong to a future bus transport, never to
module import: this host is Windows, with no D-Bus and no gi, so importing
them here would take the whole package down. Parsing, element conversion
and the transport seam are pure Python, so Windows tests are fake-data
only; the acceptance run on a real Linux desktop is deferred to
dirgha-server.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..locate import BASE_SCORE, Element

MAX_DEPTH = 64

# AT-SPI role -> the kind the planner speaks. Anything else keeps its role.
_ROLE_KINDS = {
    "push button": "button",
    "entry": "input",
    "text": "input",
    "label": "text",
    "link": "link",
    "image": "image",
}


@dataclass(frozen=True)
class AtspiNode:
    """One accessible object: role, text, raw states and box, in tree order."""

    role: str
    name: str
    description: str
    states: frozenset[str]
    x: int
    y: int
    w: int
    h: int
    children: tuple[AtspiNode, ...] = ()


@dataclass(frozen=True)
class AtspiSnapshot:
    """A whole tree plus the reasons anything was dropped while parsing."""

    app: str
    root: AtspiNode
    reasons: tuple[str, ...] = ()


_EMPTY_NODE = AtspiNode(role="", name="", description="", states=frozenset(),
                       x=0, y=0, w=0, h=0)


# -- coercion -------------------------------------------------------------
def _as_str(value: object) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _first(value: dict, *keys: str):
    for key in keys:
        if key in value:
            return value[key]
    return None


def _pair(value: object, first: tuple[str, ...],
          second: tuple[str, ...]) -> tuple[int, int] | None:
    """Two ints from a dict (by key alternatives) or a 2-item list."""
    if isinstance(value, dict):
        a, b = _first(value, *first), _first(value, *second)
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        a, b = value[0], value[1]
    else:
        return None
    if a is None or b is None:
        return None
    return _as_int(a), _as_int(b)


def _quad(value: object) -> tuple[int, int, int, int] | None:
    """Four ints from an extents dict or list; None when incomplete."""
    if isinstance(value, dict):
        parts = (_first(value, "x"), _first(value, "y"),
                 _first(value, "width", "w"), _first(value, "height", "h"))
    elif isinstance(value, (list, tuple)) and len(value) >= 4:
        parts = tuple(value[:4])
    else:
        return None
    if any(part is None for part in parts):
        return None
    return tuple(_as_int(part) for part in parts)  # type: ignore[return-value]


def _geometry(raw: dict) -> tuple[int, int, int, int] | None:
    """(x, y, w, h) from extents, or position + size; None when absent."""
    geometry = _quad(raw.get("extents"))
    if geometry is not None:
        return geometry
    position = _pair(raw.get("position"), ("x",), ("y",))
    size = _pair(raw.get("size"), ("width", "w"), ("height", "h"))
    if position is not None and size is not None:
        return position[0], position[1], size[0], size[1]
    return None


def _states(raw: object) -> frozenset[str]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(_as_str(state) for state in raw)
    return frozenset()


def _has_state(node: AtspiNode, name: str) -> bool:
    wanted = name.casefold()
    return any(state.casefold() == wanted for state in node.states)


# -- parsing --------------------------------------------------------------
def _parse_node(raw: dict, reasons: list[str], depth: int) -> AtspiNode:
    role = _as_str(raw.get("role")).strip()
    name = _as_str(raw.get("name"))
    description = _as_str(raw.get("description"))
    states_raw = raw.get("states")
    if states_raw is not None and not isinstance(
            states_raw, (list, tuple, set, frozenset)):
        reasons.append(f"states of {role or 'node'!r}: expected list, "
                       f"got {type(states_raw).__name__}")
    states = _states(states_raw)

    geometry = _geometry(raw)
    if geometry is None:
        reasons.append(f"missing geometry: {role or 'node'} {name!r}")
        x = y = w = h = 0
    else:
        x, y, w, h = geometry

    children: list[AtspiNode] = []
    children_raw = raw.get("children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            reasons.append(f"children of {role or 'node'!r}: expected list, "
                           f"got {type(children_raw).__name__}")
        elif depth >= MAX_DEPTH:
            reasons.append(f"children of {role or 'node'!r}: depth limit "
                           f"{MAX_DEPTH} reached")
        else:
            for child in children_raw:
                if isinstance(child, dict):
                    children.append(_parse_node(child, reasons, depth + 1))
                else:
                    reasons.append(f"child of {role or 'node'!r}: expected "
                                   f"object, got {type(child).__name__}")
    return AtspiNode(role=role, name=name, description=description,
                     states=states, x=x, y=y, w=w, h=h,
                     children=tuple(children))


def parse_atspi_dump(data: dict) -> AtspiSnapshot:
    """Parse one serialized AT-SPI tree; never raises.

    ``data`` is the root object (a wrapper with ``app``/``root`` also works).
    Geometry comes from ``extents`` or ``position`` + ``size``. A node with
    no usable geometry keeps its place in the tree but gets no coordinates
    (zeros) and the reason is recorded in :attr:`AtspiSnapshot.reasons` -
    nothing is invented. Malformed children are skipped the same way.
    """
    reasons: list[str] = []
    if not isinstance(data, dict):
        return AtspiSnapshot(app="", root=_EMPTY_NODE, reasons=(
            f"dump: expected object, got {type(data).__name__}",))
    raw_root = data.get("root")
    if not isinstance(raw_root, dict):
        raw_root = data
    app = _as_str(data.get("app") or data.get("application")
                  or raw_root.get("name"))
    return AtspiSnapshot(app=app, root=_parse_node(raw_root, reasons, 0),
                         reasons=tuple(reasons))


# -- elements -------------------------------------------------------------
def _walk(node: AtspiNode) -> Iterator[AtspiNode]:
    """Depth-first pre-order: AT-SPI's reading order."""
    yield node
    for child in node.children:
        yield from _walk(child)


def _keep(node: AtspiNode, visible_only: bool) -> bool:
    if not visible_only:
        return True
    return _has_state(node, "SHOWING") and _has_state(node, "ENABLED")


def _kind(role: str) -> str:
    role = role.strip()
    return _ROLE_KINDS.get(role.casefold(), role)


def _element(node: AtspiNode, ref: int) -> Element:
    bounds = ((node.x, node.y, node.w, node.h)
              if node.w > 0 and node.h > 0 else None)
    return Element(ref=ref, source="atspi", role=_kind(node.role),
                   name=node.name.strip(), bounds=bounds,
                   enabled=_has_state(node, "ENABLED"), score=BASE_SCORE)


def _iter_elements(snapshot: AtspiSnapshot,
                   visible_only: bool = True) -> Iterator[tuple[AtspiNode, Element]]:
    ref = 0
    for node in _walk(snapshot.root):
        if not _keep(node, visible_only):
            continue
        ref += 1
        yield node, _element(node, ref)


def to_elements(snapshot: AtspiSnapshot,
                visible_only: bool = True) -> list[Element]:
    """Visible nodes in reading order, renumbered 1..N (stable per input)."""
    return [element for _, element in _iter_elements(snapshot, visible_only)]


def find(snapshot: AtspiSnapshot, text: str,
         role: str | None = None) -> Element | None:
    """First visible element matching ``text`` by name, then by description.

    Matching is exact after strip/casefold (the uia driver's rule). ``role``
    matches either the raw AT-SPI role or the mapped kind, case-insensitively.
    """
    target = _as_str(text).strip().casefold()
    if not target:
        return None
    role_cf = (role.strip().casefold()
               if isinstance(role, str) and role.strip() else None)
    pairs = list(_iter_elements(snapshot))
    for attribute in ("name", "description"):
        for node, element in pairs:
            if role_cf is not None and role_cf not in (
                    node.role.strip().casefold(),
                    element.role.strip().casefold()):
                continue
            value = _as_str(getattr(node, attribute)).strip().casefold()
            if value == target:
                return element
    return None


# -- transport ------------------------------------------------------------
@runtime_checkable
class AtspiTransport(Protocol):
    """Where a snapshot comes from: the D-Bus bus on Linux, a fake in tests."""

    def snapshot(self) -> AtspiSnapshot:
        ...


class FakeAtspiTransport:
    """In-memory transport: returns a canned snapshot and counts calls."""

    def __init__(self, snapshot: AtspiSnapshot | None = None,
                 error: Exception | None = None):
        self.current = snapshot if snapshot is not None else parse_atspi_dump({})
        self.error = error
        self.calls = 0

    def snapshot(self) -> AtspiSnapshot:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.current


class AtspiLiveError(RuntimeError):
    """The live AT-SPI dump could not be read; the transport refuses to guess."""

    code = "atspi_live_unavailable"


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get("SAVVY_LIVE", "")).strip() == "1"


class LiveAtspiTransport:
    """Run the bounded, read-only gi/AT-SPI dump and parse its saved tree."""

    def __init__(self, *, python: str = sys.executable, runner=None,
                 timeout: float = 90.0, max_depth: int = 16, max_nodes: int = 5000,
                 require_live: bool = True, env: Mapping[str, str] | None = None,
                 script: str | Path | None = None) -> None:
        self.python = python
        self.runner = runner or _default_runner
        self.timeout = float(timeout)
        self.max_depth = int(max_depth)
        self.max_nodes = int(max_nodes)
        self.require_live = bool(require_live)
        self.env = env
        self.script = Path(script) if script is not None else (
            Path(__file__).resolve().parents[3] / "scripts" / "atspi_smoke.py")
        self.calls = 0

    def argv(self, dump_path: Path) -> list[str]:
        return [self.python, str(self.script), "--live", "--save", str(dump_path),
                "--limit", "0", "--depth", str(self.max_depth),
                "--max-nodes", str(self.max_nodes)]

    def snapshot(self) -> AtspiSnapshot:
        self.calls += 1
        if self.require_live and not live_enabled(self.env):
            raise AtspiLiveError("live AT-SPI dump requires SAVVY_LIVE=1")
        with tempfile.TemporaryDirectory(prefix="savvy-atspi-") as tmp:
            dump_path = Path(tmp) / "dump.json"
            try:
                proc = self.runner(self.argv(dump_path), self.timeout)
            except Exception as exc:
                raise AtspiLiveError(
                    f"live AT-SPI dump did not run: {type(exc).__name__}: {exc}") from exc
            if getattr(proc, "returncode", 1) != 0:
                detail = _output_tail(proc)
                raise AtspiLiveError(
                    f"live AT-SPI dump exited {proc.returncode}"
                    + (f": {detail}" if detail else ""))
            if not dump_path.is_file():
                raise AtspiLiveError("live AT-SPI dump wrote no file")
            try:
                data = json.loads(dump_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AtspiLiveError(f"live AT-SPI dump is unreadable: {exc}") from exc
        try:
            return parse_atspi_dump(data)
        except Exception as exc:
            raise AtspiLiveError(f"live AT-SPI dump did not parse: {exc}") from exc


def _default_runner(argv: list[str], timeout: float):
    return subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=timeout, shell=False, check=False)


def _output_tail(proc) -> str:
    text = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
    lines = str(text).splitlines()
    return lines[-1][:200] if lines else ""
