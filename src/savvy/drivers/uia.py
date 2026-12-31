"""Windows UI Automation perception driver (read-only, stdlib only).

The UIA tree is walked by PowerShell 5.1 (``System.Windows.Automation``) and
flattened into ref-addressable elements the planner can reference as
``press #N``. Nothing here invokes a UIA pattern: the driver only reads names,
roles, bounds and state, so it can never click or type on its own.

Fail closed: a missing element, a dead PowerShell, a timeout or malformed
output all become ``[]`` (plus ``UiaDriver.last_error``), never an exception.
"""
from __future__ import annotations

import json
import math
import os
import platform
import subprocess

MAX_ELEMENTS = 2000

# Breadth-first walk of the control view from the desktop root. Depth is
# passed through the environment (SAVVY_UIA_MAX_DEPTH) so nothing user-supplied
# is ever spliced into the script text. Offscreen elements are not emitted
# (their children are still visited: a virtualized parent can have visible
# children). ConvertTo-Json -Depth 4 keeps the six flat fields intact.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$maxDepth = 4
if ($env:SAVVY_UIA_MAX_DEPTH -match '^\d+$') { $maxDepth = [int]$env:SAVVY_UIA_MAX_DEPTH }
$maxElements = 2000

$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$root = [System.Windows.Automation.AutomationElement]::RootElement

$results = New-Object System.Collections.ArrayList
$queue = New-Object System.Collections.Queue
$queue.Enqueue(@($root, 0))

while ($queue.Count -gt 0 -and $results.Count -lt $maxElements) {
    $item = $queue.Dequeue()
    $el = $item[0]
    $depth = [int]$item[1]
    try {
        $offscreen = [bool]$el.Current.IsOffscreen
        $role = ([string]$el.Current.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
        if (-not $role) { $role = [string]$el.Current.LocalizedControlType }
        $name = [string]$el.Current.Name
        $enabled = [bool]$el.Current.IsEnabled
        $rect = $el.Current.BoundingRectangle
    } catch { continue }   # element vanished mid-walk

    if (-not $offscreen) {
        if ($rect.IsEmpty -or [double]::IsInfinity($rect.Width) -or [double]::IsNaN($rect.Width)) {
            $bounds = @(0, 0, 0, 0)
        } else {
            $bounds = @([int]$rect.X, [int]$rect.Y, [int]$rect.Width, [int]$rect.Height)
        }
        $null = $results.Add([pscustomobject]@{
            ref       = $results.Count + 1
            role      = $role
            name      = $name
            bounds    = $bounds
            enabled   = $enabled
            offscreen = $false
        })
    }

    if ($depth -lt $maxDepth) {
        try {
            $child = $walker.GetFirstChild($el)
            while ($null -ne $child) {
                $queue.Enqueue(@($child, $depth + 1))
                $child = $walker.GetNextSibling($child)
            }
        } catch { }
    }
}

if ($results.Count -eq 0) {
    '[]'
} else {
    ConvertTo-Json -InputObject @($results) -Depth 4 -Compress
}
"""


def _extract_json(text: str):
    """First JSON value in text, tolerating a leading PowerShell banner."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    offsets = [0]
    pos = 0
    for line in text.splitlines(True):
        if line.strip().startswith(("[", "{")):
            offsets.append(pos)
        pos += len(line)
    for off in offsets:
        try:
            value, _ = decoder.raw_decode(text[off:].lstrip())
            return value
        except ValueError:
            continue
    return None


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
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


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _as_str(value: object) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _as_bounds(value: object) -> list[int]:
    if isinstance(value, dict):
        value = [value.get("x"), value.get("y"),
                 value.get("width", value.get("w")), value.get("height", value.get("h"))]
    if not isinstance(value, (list, tuple)):
        return [0, 0, 0, 0]
    nums = list(value[:4]) + [0] * (4 - min(len(value), 4))
    return [_as_int(n) for n in nums]


def parse_dump(text: str) -> list[dict]:
    """Coerce a PowerShell UIA dump into the element schema.

    Accepts a JSON array (or a single object, which ConvertTo-Json emits for a
    one-element dump), possibly preceded by a banner line. Entries without a
    role are dropped, missing/duplicate refs are renumbered sequentially, and
    the result is capped at MAX_ELEMENTS.
    """
    data = _extract_json(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    used: set[int] = set()
    for raw in data:
        if len(out) >= MAX_ELEMENTS:
            break
        if not isinstance(raw, dict):
            continue
        role = _as_str(raw.get("role")).strip()
        if not role:
            continue
        ref = _as_int(raw.get("ref"))
        if ref <= 0 or ref in used:
            ref = 1
            while ref in used:
                ref += 1
        used.add(ref)
        out.append({
            "ref": ref,
            "role": role,
            "name": _as_str(raw.get("name")),
            "bounds": _as_bounds(raw.get("bounds")),
            "enabled": _as_bool(raw.get("enabled")),
            "offscreen": _as_bool(raw.get("offscreen")),
        })
    return out


def find(tree: list[dict], name: str, role: str | None = None) -> dict | None:
    """First element whose name matches exactly (case-insensitive), optionally by role."""
    if not isinstance(tree, list):
        return None
    target = _as_str(name).strip().casefold()
    role_cf = role.strip().casefold() if isinstance(role, str) else None
    for el in tree:
        if not isinstance(el, dict):
            continue
        if _as_str(el.get("name")).strip().casefold() != target:
            continue
        if role_cf is not None and _as_str(el.get("role")).strip().casefold() != role_cf:
            continue
        return el
    return None


class UiaReadError(RuntimeError):
    """A strict live UIA read failed; no empty-tree fallback is allowed."""


def dump_text(max_depth: int = 4, timeout_s: int = 30, *, strict: bool = False) -> str:
    """Raw PowerShell UIA dump; off Windows/failure is "" unless strict.

    The optional strict live-read mode preserves transport errors. ``dump_text``
    retains its legacy empty-string failure mode for existing drivers.
    """
    if platform.system() != "Windows":
        if strict:
            raise UiaReadError("UIA is available only on Windows")
        return ""
    env = dict(os.environ)
    env["SAVVY_UIA_MAX_DEPTH"] = str(max(0, _as_int(max_depth, 4)))
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", _PS_SCRIPT],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise UiaReadError(f"UIA process failed: {type(exc).__name__}: {exc}") from exc
        return ""
    if proc.returncode != 0:
        if strict:
            detail = (proc.stderr or "").strip().splitlines()
            raise UiaReadError(f"UIA PowerShell exited {proc.returncode}"
                               + (f": {detail[-1][:200]}" if detail else ""))
        return ""
    return proc.stdout or ""


def dump_tree(max_depth: int = 4, timeout_s: int = 30, *, strict: bool = False) -> list[dict]:
    """UIA rows; legacy [] failures, or explicit fail-closed live reads."""
    raw = dump_text(max_depth=max_depth, timeout_s=timeout_s, strict=strict)
    if not strict:
        return parse_dump(raw)
    if not raw.strip():
        raise UiaReadError("UIA returned no tree")
    data = _extract_json(raw)
    if data is None:
        raise UiaReadError("UIA returned malformed JSON")
    if not isinstance(data, (list, dict)):
        raise UiaReadError("UIA returned JSON that was not a tree array")
    return parse_dump(raw)


class UiaDriver:
    """Holds a UIA tree snapshot; describe() and to_element_table() read it."""

    def __init__(self, dump_fn=dump_tree, max_depth: int = 4, timeout_s: int = 30):
        self._dump_fn = dump_fn
        self.max_depth = max_depth
        self.timeout_s = timeout_s
        self.tree: list[dict] = []
        self.last_error: str | None = None

    def refresh(self) -> list[dict]:
        try:
            tree = self._dump_fn(max_depth=self.max_depth, timeout_s=self.timeout_s)
        except Exception as exc:  # fail closed: a driver never takes the loop down
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.tree = []
            return []
        if not isinstance(tree, list):
            self.last_error = f"dump_fn returned {type(tree).__name__}, expected list"
            self.tree = []
            return []
        self.tree = tree
        self.last_error = None
        return list(tree)

    def describe(self, ref: int) -> str:
        el = next((e for e in self.tree if isinstance(e, dict) and e.get("ref") == ref), None)
        if el is None:
            return f"#{ref} not found"
        x, y, w, h = _as_bounds(el.get("bounds"))
        state = "enabled" if el.get("enabled") else "disabled"
        if el.get("offscreen"):
            state += ", offscreen"
        return (f'#{ref} {el.get("role", "")} "{el.get("name", "")}" '
                f"at ({x},{y}) size {w}x{h} {state}")

    def to_element_table(self) -> set[int]:
        """Refs the planner was shown; savvy.grammar validates `press #N` against this."""
        refs: set[int] = set()
        for el in self.tree:
            if isinstance(el, dict):
                ref = el.get("ref")
                if isinstance(ref, int) and not isinstance(ref, bool):
                    refs.add(ref)
        return refs
