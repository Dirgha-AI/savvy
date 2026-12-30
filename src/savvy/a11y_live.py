"""Live platform transports: parsed AT-SPI/AX trees or strict Windows UIA.

Tests inject snapshots and subprocess runners; no real API is mocked as live
evidence. Failures raise a live error instead of inventing a partial tree.
"""
from __future__ import annotations

import hashlib
import json
import json
import sys
from typing import Any, Callable, Mapping

from .drivers.ax import LiveAxTransport, to_elements as ax_elements
from .drivers.atspi import LiveAtspiTransport, live_enabled, to_elements as atspi_elements
from .locate import BASE_SCORE, Element

LIVE_ENV = "SAVVY_LIVE"


class LiveA11yError(RuntimeError):
    """The live accessibility path failed; nothing is invented."""

    code = "a11y_live_unavailable"


def platform_name(name: str | None = None) -> str:
    raw = str(name if name is not None else sys.platform).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def backend_for(platform: str) -> dict[str, Any]:
    """What the live path uses on a platform (for dry runs and docs)."""
    plat = platform_name(platform)
    requires = {
        "linux": ("atspi", "atspi", "gi + Atspi (python3-gi, gir1.2-atspi-2.0) and an AT-SPI bus"),
        "macos": ("ax", "ax", "macOS with Accessibility permission for the caller"),
        "windows": ("uia", "uia", "Windows PowerShell 5.1 with UIAutomationClient"),
    }.get(plat, ("none", "", f"no live accessibility backend for {plat!r}"))
    return {"platform": plat, "backend": requires[0], "source": requires[1],
            "requires": requires[2]}


def _bounds(value: object) -> tuple[int, int, int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            x, y, w, h = (int(v) for v in value)
        except (TypeError, ValueError):
            return None
        return (x, y, w, h) if w > 0 and h > 0 else None
    return None


def _uia_rows(tree: object) -> list[dict[str, Any]]:
    """UIA driver rows -> observation rows (keeps the ``offscreen`` flag)."""
    if not isinstance(tree, list):
        raise LiveA11yError(f"UIA dump returned {type(tree).__name__}, expected list")
    out: list[dict[str, Any]] = []
    for row in tree:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role", "")).strip()
        if not role:
            continue
        bounds = _bounds(row.get("bounds"))
        out.append({"ref": len(out) + 1, "role": role,
                    "name": str(row.get("name", "")),
                    "bounds": list(bounds) if bounds else None,
                    "enabled": bool(row.get("enabled", True)),
                    "offscreen": bool(row.get("offscreen", False)), "source": "uia"})
    return out


def elements_from_uia(tree: object) -> list[Element]:
    """Visible UIA driver rows as located Elements (refs match ``rows()``)."""
    return [Element(ref=row["ref"], source="uia", role=row["role"], name=row["name"],
                    bounds=tuple(row["bounds"]) if row["bounds"] else None,
                    enabled=row["enabled"], score=BASE_SCORE)
            for row in _uia_rows(tree) if not row["offscreen"]]


def _row(element: Element) -> dict[str, Any]:
    return {"ref": element.ref, "role": element.role, "name": element.name,
            "bounds": list(element.bounds) if element.bounds else None,
            "enabled": bool(element.enabled), "offscreen": False,
            "source": element.source}


class LiveA11y:
    """Live accessibility rows from the real OS tree on one platform."""

    def __init__(self, *, platform: str | None = None,
                 env: Mapping[str, str] | None = None,
                 require_live: bool = True, max_depth: int = 16,
                 max_nodes: int = 5000, timeout: float = 90.0,
                 transports: Mapping[str, object] | None = None,
                 uia_dump: Callable[..., list] | None = None,
                 runner: Callable | None = None, ax_app: str = "") -> None:
        self.platform = platform_name(platform)
        self.ax_app = str(ax_app)
        self.env = env
        self.require_live = bool(require_live)
        self.max_depth = int(max_depth)
        self.max_nodes = int(max_nodes)
        self.timeout = float(timeout)
        self._transports = dict(transports or {})
        self._uia_dump = uia_dump
        self._runner = runner
        self.last_source = ""

    def _check_gate(self) -> None:
        if self.require_live and not live_enabled(self.env):
            raise LiveA11yError(f"live accessibility perception requires {LIVE_ENV}=1")

    def _transport(self, name: str):
        existing = self._transports.get(name)
        if existing is not None:
            return existing
        if name == "atspi":
            transport = LiveAtspiTransport(
                runner=self._runner, timeout=self.timeout,
                max_depth=self.max_depth, max_nodes=self.max_nodes,
                require_live=self.require_live, env=self.env)
        elif name == "ax":
            transport = LiveAxTransport(
                app=self.ax_app, runner=self._runner, timeout=self.timeout,
                max_depth=self.max_depth, max_nodes=self.max_nodes,
                require_live=self.require_live, env=self.env)
        else:
            raise LiveA11yError(f"unknown accessibility transport {name!r}")
        self._transports[name] = transport
        return transport

    def _uia_tree(self) -> list:
        self.last_source = "uia"
        dump = self._uia_dump
        if dump is None:
            from .drivers import uia

            dump = lambda: uia.dump_tree(  # noqa: E731
                max_depth=self.max_depth, timeout_s=self.timeout, strict=True)
        try:
            tree = dump()
        except LiveA11yError:
            raise
        except Exception as exc:
            raise LiveA11yError(
                f"UIA dump failed: {type(exc).__name__}: {exc}") from exc
        if not isinstance(tree, list):
            raise LiveA11yError(f"UIA dump returned {type(tree).__name__}, expected list")
        return tree[:self.max_nodes]

    def elements(self) -> list[Element]:
        """Read the live accessibility tree and return visible located Elements."""
        self._check_gate()
        if self.platform == "windows":
            return elements_from_uia(self._uia_tree())
        if self.platform not in ("macos", "linux"):
            raise LiveA11yError(
                f"no live accessibility backend for platform {self.platform!r}")
        self.last_source = "ax" if self.platform == "macos" else "atspi"
        convert = ax_elements if self.platform == "macos" else atspi_elements
        try:
            return convert(self._transport(self.last_source).snapshot())
        except Exception as exc:
            raise LiveA11yError(str(exc)) from exc

    def rows(self) -> list[dict[str, Any]]:
        """Observation-schema rows for ``Observer(uia=live.rows)``."""
        if self.platform == "windows":
            self._check_gate()
            return _uia_rows(self._uia_tree())
        return [_row(element) for element in self.elements()]

    def summary(self, *, include_sample: bool = False) -> dict[str, Any]:
        """Digest-only snapshot (count, source, digest); sample only on request."""
        elements = self.elements()
        descriptor = [[e.source, e.role, e.name, list(e.bounds) if e.bounds else None]
                      for e in elements]
        digest = hashlib.sha256(
            json.dumps(descriptor, separators=(",", ":"), ensure_ascii=False)
            .encode("utf-8")).hexdigest()
        out: dict[str, Any] = {"platform": self.platform, "source": self.last_source,
                               "elements": len(elements), "digest": digest}
        if include_sample:
            out["sample"] = [{"ref": e.ref, "role": e.role, "name": e.name,
                              "bounds": list(e.bounds) if e.bounds else None}
                             for e in elements[:10]]
        return out
