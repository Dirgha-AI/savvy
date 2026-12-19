#!/usr/bin/env python
"""Auto-labelled desktop grounding rows: one UIA tree + one screenshot -> SFT.

    python scripts/autolabel_desktop.py --out-dir <dir> [--window <substr>]
        [--dry-run] [--max-rows N]
        [--dump-file <json> --width W --height H [--screenshot-ref <path>]]

A row is byte-identical to what modal/train_grounder.py writes, so the output
drops into the same normalized SFT mix:

    {"messages": [{"role": "user",
                   "content": "<image>Click on the Save button. Answer with the click point."},
                  {"role": "assistant", "content": "0.512,0.083"}],
     "images": ["<screenshot path>"]}

The label is free: UIA already knows the name, the control type and the
bounding rectangle, and the rectangle's centre is the ground-truth click point.
Nothing here clicks, types or focuses a window -- the UIA driver only reads.

Coordinates. ``SystemInformation.VirtualScreen`` (all monitors, origin possibly
negative) is what gets captured, and UIA bounds are virtual-screen coordinates,
so the tree is translated by ``(-left, -top)`` before normalizing by the
captured width/height. That keeps a secondary monitor to the left of the
primary from producing negative centres. The capture process is made
DPI-aware so the PNG is in the same physical pixels UIA reports.

Privacy. A screenshot is the user's whole desktop. Output is local only, never
committed, and refused inside this repository tree; review before sharing.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# _as_bounds is the driver's own coercion (list or {x,y,w,h}, strings, junk),
# reused so a raw dump and a parse_dump()ed one normalize identically.
from savvy.drivers.uia import _as_bounds, dump_tree, parse_dump  # noqa: E402

USER_TEMPLATE = "<image>Click on the {instruction}. Answer with the click point."
SCHEMA = "savvy-grounding-v1"
GENERATOR = "scripts/autolabel_desktop.py"
DEFAULT_MAX_ROWS = 200
MIN_SIZE = 4          # a 4px-wide "button" is a scrollbar artefact, not a target
DEFAULT_TIMEOUT_S = 30

# UIA ControlType programmatic names, minus the "ControlType." prefix (see
# drivers/uia.py: role = ProgrammaticName -replace '^ControlType\.', '').
ROLE_NOUN = {
    "Button": "button",
    "Edit": "text field",
    "MenuItem": "menu item",
    "TabItem": "tab",
    "CheckBox": "checkbox",
    "RadioButton": "radio button",
    "ComboBox": "dropdown",
    "ListItem": "list item",
    "Hyperlink": "link",
    "TreeItem": "tree item",
}
_ROLE_BY_CASEFOLD = {role.casefold(): noun for role, noun in ROLE_NOUN.items()}

# Window-scoped walk: finds the first top-level window whose Name contains
# SAVVY_UIA_WINDOW and walks only its subtree (depth 0 = the window itself).
# The flat desktop dump has no parent links, so a background window's controls
# can sit geometrically inside the target's rectangle (two Notepads often have
# identical bounds); only a walk rooted at the window tells ownership.
# Substring travels through the environment, same six fields as uia.py.
_WIN_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$maxDepth = 6
if ($env:SAVVY_UIA_MAX_DEPTH -match '^\d+$') { $maxDepth = [int]$env:SAVVY_UIA_MAX_DEPTH }
$needle = [string]$env:SAVVY_UIA_WINDOW
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$root = [System.Windows.Automation.AutomationElement]::RootElement

$target = $null
try {
    $child = $walker.GetFirstChild($root)
    while ($null -ne $child) {
        try {
            $n = [string]$child.Current.Name
            if ($n -and $n.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                $target = $child
                break
            }
        } catch { }
        $child = $walker.GetNextSibling($child)
    }
} catch { }

if ($null -eq $target) { '[]'; exit 0 }

$results = New-Object System.Collections.ArrayList
$queue = New-Object System.Collections.Queue
$queue.Enqueue(@($target, 0))

while ($queue.Count -gt 0 -and $results.Count -lt 2000) {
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
    } catch { continue }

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

if ($results.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($results) -Depth 4 -Compress }
"""

# Full virtual screen -> PNG on disk. The destination travels through the
# environment (SAVVY_SHOT_PATH) so no user-supplied text is ever spliced into
# the script. The last stdout line is "left top width height" so Python never
# has to guess the geometry it normalized against.
_SHOT_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
try {
    Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();' -Name Dpi -Namespace Savvy | Out-Null
    [void][Savvy.Dpi]::SetProcessDPIAware()
} catch { }
$path = $env:SAVVY_SHOT_PATH
if (-not $path) { throw "SAVVY_SHOT_PATH is empty" }
$b = [System.Windows.Forms.SystemInformation]::VirtualScreen
if ($b.Width -le 0 -or $b.Height -le 0) { throw "virtual screen has no area" }
$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
try { $g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size) }
finally { $g.Dispose() }
try { $bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png) }
finally { $bmp.Dispose() }
"{0} {1} {2} {3}" -f $b.Left, $b.Top, $b.Width, $b.Height
"""


class AutolabelError(RuntimeError):
    """A capture or dump could not be turned into rows; nothing was written."""


class RepoWriteRefused(AutolabelError):
    """Refused to write inside the repository tree (data is desktop content)."""


# --------------------------------------------------------------------------- #
# Pure functions: no OS, no I/O. Everything below is unit-testable offline.
# --------------------------------------------------------------------------- #

def _as_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value and abs(value) != float("inf") else default
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _clean_name(value) -> str:
    """One line, single spaces, stripped; '' when there is no usable name."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return " ".join(text.split())


def role_noun(role) -> str | None:
    """'button' for role 'Button'; None when the control type is not a target."""
    if not isinstance(role, str):
        return None
    return _ROLE_BY_CASEFOLD.get(role.strip().casefold())


def noun_phrase(element) -> str | None:
    """'Save button' for a Button named Save; None when not labelable.

    The article is deliberately absent: USER_TEMPLATE already reads
    "Click on the ...", so an instruction of "the Save button" would render
    "Click on the the Save button." Use describe() for the spoken form.
    """
    if not isinstance(element, dict):
        return None
    noun = role_noun(element.get("role"))
    name = _clean_name(element.get("name"))
    if noun is None or not name:
        return None
    return f"{name} {noun}"


def describe(element) -> str:
    """'the Save button' -- the human-readable phrase for logs and manifests."""
    phrase = noun_phrase(element)
    return f"the {phrase}" if phrase else ""


def _rect(window) -> tuple[float, float, float, float] | None:
    """Accept None, an element dict, or a 4-sequence as a window rectangle."""
    if window is None:
        return None
    if isinstance(window, dict):
        x, y, w, h = _as_bounds(window.get("bounds"))
        return (x, y, w, h)
    if isinstance(window, (list, tuple)) and len(window) == 4:
        return tuple(float(n) for n in window)  # type: ignore[return-value]
    raise ValueError(f"window must be None, an element dict or 4 numbers, got {window!r}")


def triples(tree, width: int, height: int, screenshot_ref: str,
            window=None, max_rows: int | None = DEFAULT_MAX_ROWS) -> list[dict]:
    """Grounding rows for every labelable on-screen control, deterministically.

    Kept: a known interactive role, enabled, on-screen, a non-empty name,
    bounds wider and taller than MIN_SIZE, and a centre inside [0, 1] of the
    captured frame (an element whose centre is off-frame is dropped whole --
    a clipped click point would train the model to click the edge).
    Duplicates are collapsed by (name, rounded centre) and the survivors are
    sorted by (name, y, x, role), so the same dump always yields the same rows.
    """
    if not isinstance(tree, list):
        return []
    width = _as_int(width)
    height = _as_int(height)
    if width <= 0 or height <= 0:
        raise ValueError(f"width and height must be positive, got {width}x{height}")
    if not isinstance(screenshot_ref, str) or not screenshot_ref.strip():
        raise ValueError("screenshot_ref must be a non-empty string")
    rect = _rect(window)
    limit = None if max_rows is None else max(0, _as_int(max_rows, DEFAULT_MAX_ROWS))

    seen: set[tuple[str, float, float]] = set()
    kept: list[tuple[str, float, float, str]] = []
    for element in tree:
        if not isinstance(element, dict):
            continue
        phrase = noun_phrase(element)
        if phrase is None:
            continue
        if element.get("offscreen"):
            continue
        if not element.get("enabled", True):  # absent key means "not marked disabled"
            continue
        x, y, w, h = _as_bounds(element.get("bounds"))
        if w <= MIN_SIZE or h <= MIN_SIZE:
            continue
        cx = (x + w / 2) / width
        cy = (y + h / 2) / height
        if not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0):
            continue
        if rect is not None:
            wx, wy, ww, wh = rect
            px, py = x + w / 2, y + h / 2
            if not (wx <= px <= wx + ww and wy <= py <= wy + wh):
                continue
        cx3, cy3 = round(cx, 3), round(cy, 3)
        key = (phrase.casefold(), cx3, cy3)
        if key in seen:
            continue
        seen.add(key)
        kept.append((phrase, cx3, cy3, str(element.get("role") or "")))
    kept.sort(key=lambda t: (t[0].casefold(), t[2], t[1], t[3].casefold()))

    rows: list[dict] = []
    for phrase, cx, cy, _role in kept[:limit]:
        rows.append({
            "messages": [
                {"role": "user",
                 "content": USER_TEMPLATE.format(instruction=phrase)},
                {"role": "assistant", "content": f"{cx:.3f},{cy:.3f}"},
            ],
            "images": [screenshot_ref],
        })
    return rows


def build_manifest(rows, app: str, window_title: str, screenshot_path: str,
                   width: int, height: int) -> dict:
    """Provenance for one capture: what, where, how big, how many rows."""
    rows = list(rows or [])
    return {
        "schema": SCHEMA,
        "generator": GENERATOR,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "app": str(app or ""),
        "window_title": str(window_title or ""),
        "screenshot": str(screenshot_path or ""),
        "width": _as_int(width),
        "height": _as_int(height),
        "rows": len(rows),
        "row_key": "messages+images (modal/train_grounder.py)",
        "privacy": "local only; contains desktop content; review before sharing",
    }


def app_hint(window_title: str) -> str:
    """'Untitled - Notepad' -> 'Notepad' (the Windows title convention)."""
    title = _clean_name(window_title)
    if not title:
        return ""
    return title.rsplit(" - ", 1)[-1].strip() if " - " in title else ""


def top_level_windows(tree) -> list[dict]:
    """Named ControlType.Window elements; Pane is the fallback some apps use."""
    if not isinstance(tree, list):
        return []
    windows = [e for e in tree if isinstance(e, dict)
               and str(e.get("role") or "").strip().casefold() == "window"
               and _clean_name(e.get("name"))]
    if windows:
        return windows
    return [e for e in tree if isinstance(e, dict)
            and str(e.get("role") or "").strip().casefold() == "pane"
            and _clean_name(e.get("name")).casefold() not in ("", "desktop")]


def find_window(tree, substr: str) -> tuple[dict | None, list[str]]:
    """First top-level window whose name contains substr (case-insensitive).

    Returns (element, observed top-level names) so a miss can fail honestly
    instead of writing rows for whatever happened to be on screen.
    """
    observed = [_clean_name(e.get("name")) for e in top_level_windows(tree)]
    needle = _clean_name(substr).casefold()
    if not needle:
        return None, observed
    for element in top_level_windows(tree):
        if needle in _clean_name(element.get("name")).casefold():
            return element, observed
    return None, observed


def translate_tree(tree, dx: int, dy: int) -> list[dict]:
    """Shift every bounds rectangle by (dx, dy); copies, never mutates input."""
    out: list[dict] = []
    for element in tree if isinstance(tree, list) else []:
        if not isinstance(element, dict):
            continue
        moved = dict(element)
        x, y, w, h = _as_bounds(element.get("bounds"))
        moved["bounds"] = [x + dx, y + dy, w, h]
        out.append(moved)
    return out


# --------------------------------------------------------------------------- #
# Live capture (Windows). Offline tests never reach this section.
# --------------------------------------------------------------------------- #

def _run_powershell(script: str, env: dict[str, str], timeout_s: int):
    """One PowerShell 5.1 process: argv list, no profile, never shell=True."""
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout_s, shell=False, env=env,
    )


def screen_bounds() -> dict | None:
    """Virtual screen geometry without capturing; None when unavailable."""
    if platform.system() != "Windows":
        return None
    try:
        metrics = ctypes.windll.user32.GetSystemMetrics
        left, top = metrics(76), metrics(77)          # SM_XVIRTUALSCREEN/Y
        width, height = metrics(78), metrics(79)      # SM_CXVIRTUALSCREEN/Y
    except (AttributeError, OSError):
        return None
    if width <= 0 or height <= 0:
        return None
    return {"left": int(left), "top": int(top),
            "width": int(width), "height": int(height)}


def dump_window_tree(substr: str, max_depth: int = 6,
                     timeout_s: int = DEFAULT_TIMEOUT_S) -> list[dict]:
    """UIA walk rooted at the first top-level window whose name has substr.

    Returns [] on a non-Windows host, no match or a dead PowerShell. The first
    element is the window itself; everything after it is its own subtree, so
    background windows that merely overlap the rectangle cannot leak in.
    """
    if platform.system() != "Windows" or not _clean_name(substr):
        return []
    env = dict(os.environ)
    env["SAVVY_UIA_WINDOW"] = _clean_name(substr)
    env["SAVVY_UIA_MAX_DEPTH"] = str(max(0, _as_int(max_depth, 6)))
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", _WIN_PS],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s, shell=False, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_dump(proc.stdout or "")


def capture_screenshot(path, timeout_s: int = DEFAULT_TIMEOUT_S, runner=None) -> dict:
    """Write the full virtual screen to a PNG; return its geometry and path.

    ``runner`` is injectable as ``runner(script, env, timeout_s)`` and must
    return a CompletedProcess-like object, so tests never spawn PowerShell.
    Raises AutolabelError when the image is missing, empty or unparseable.
    """
    target = Path(path)
    run = runner or _run_powershell
    env = dict(os.environ)
    env["SAVVY_SHOT_PATH"] = str(target)
    try:
        proc = run(_SHOT_PS, env, timeout_s)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AutolabelError(f"PowerShell capture did not run: {exc}") from exc
    if getattr(proc, "returncode", 1) != 0:
        detail = (getattr(proc, "stderr", "") or "").strip()[:400]
        raise AutolabelError(f"PowerShell capture exited {proc.returncode}: {detail}")
    geometry = None
    for line in reversed((getattr(proc, "stdout", "") or "").splitlines()):
        parts = line.split()
        if len(parts) == 4 and all(p.lstrip("-").isdigit() for p in parts):
            geometry = [int(p) for p in parts]
            break
    if geometry is None:
        raise AutolabelError("PowerShell capture printed no screen geometry")
    left, top, width, height = geometry
    if width <= 0 or height <= 0:
        raise AutolabelError(f"captured geometry has no area: {geometry}")
    if not target.is_file() or target.stat().st_size == 0:
        raise AutolabelError(f"PowerShell reported success but wrote no image to {target}")
    return {"path": str(target), "left": left, "top": top,
            "width": width, "height": height}


def _inside_repo(path: Path) -> bool:
    """True when path is the repo root or anywhere below it (case-insensitive)."""
    try:
        candidate = os.path.normcase(os.path.abspath(str(path)))
        root = os.path.normcase(os.path.abspath(str(ROOT)))
        return os.path.commonpath([candidate, root]) == root
    except ValueError:  # different drives on Windows: cannot be inside
        return False


def refuse_repo_path(path) -> Path:
    """Raise RepoWriteRefused for any output directory inside the repo tree."""
    target = Path(path)
    if _inside_repo(target):
        raise RepoWriteRefused(
            f"refusing to write inside the repository tree ({target}); "
            f"rows and screenshots contain desktop content -- pick a path "
            f"outside {ROOT}")
    return target


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def capture(out_dir, window: str | None = None, max_rows: int = DEFAULT_MAX_ROWS,
            *, dump=None, shot=None, screen=None, window_dump=None,
            dry_run: bool = False, screenshot_ref: str | None = None) -> dict:
    """One capture pass: UIA tree -> rows.jsonl + screenshot.png + manifest.json.

    Every OS edge is injectable (``dump``, ``shot``, ``screen``, ``window_dump``)
    so the whole pipeline is exercised offline. With ``window``, the desktop
    dump first proves the window exists (or lists what is actually there), then
    a walk rooted at that window supplies its own subtree -- background windows
    that overlap its rectangle cannot contribute labels. Raises before writing
    anything when the window is missing, a dump is empty or the shot fails.
    """
    out = refuse_repo_path(out_dir)
    dump_fn = dump or dump_tree
    window_dump_fn = window_dump or dump_window_tree
    shot_fn = shot or capture_screenshot
    screen_fn = screen or screen_bounds

    tree = dump_fn(max_depth=6, timeout_s=DEFAULT_TIMEOUT_S)
    if not isinstance(tree, list) or not tree:
        raise AutolabelError("UIA dump returned no elements (locked screen or a dead "
                             "PowerShell); nothing written")

    window_element = None
    if window:
        window_element, observed = find_window(tree, window)
        if window_element is None:
            shown = ", ".join(repr(n) for n in observed[:12]) or "none"
            raise AutolabelError(f"no top-level window matches {window!r}; "
                                 f"observed: {shown}")
        scoped = window_dump_fn(window, max_depth=6, timeout_s=DEFAULT_TIMEOUT_S)
        if not isinstance(scoped, list) or not scoped:
            raise AutolabelError(f"window-scoped UIA walk for {window!r} returned "
                                 f"no elements; nothing written")
        tree = scoped
        window_element = scoped[0]

    rows_path = out / "rows.jsonl"
    shot_path = out / "screenshot.png"
    manifest_path = out / "manifest.json"

    if dry_run:
        geometry = screen_fn()
        if not geometry:
            raise AutolabelError("could not read the virtual screen geometry")
        ref = screenshot_ref or str(shot_path)
    else:
        out.mkdir(parents=True, exist_ok=True)
        geometry = shot_fn(shot_path)
        ref = screenshot_ref or geometry["path"]

    left, top = _as_int(geometry["left"]), _as_int(geometry["top"])
    moved = translate_tree(tree, -left, -top)
    rect = None
    if window_element is not None:
        wx, wy, ww, wh = _as_bounds(window_element.get("bounds"))
        rect = [wx - left, wy - top, ww, wh]
    rows = triples(moved, geometry["width"], geometry["height"], ref,
                   window=rect, max_rows=max_rows)

    title = _clean_name((window_element or {}).get("name")) if window_element else ""
    if not title:
        candidates = top_level_windows(moved)
        if candidates:
            title = _clean_name(max(
                candidates,
                key=lambda e: _as_bounds(e.get("bounds"))[2] * _as_bounds(e.get("bounds"))[3],
            ).get("name"))
    manifest = build_manifest(rows, app_hint(title), title, ref,
                              geometry["width"], geometry["height"])

    summary = {
        "rows": len(rows), "rows_path": str(rows_path),
        "screenshot_path": str(shot_path) if not dry_run else "",
        "manifest_path": str(manifest_path),
        "width": geometry["width"], "height": geometry["height"],
        "window_title": title, "app": manifest["app"],
        "dry_run": dry_run, "written": not dry_run,
    }
    if dry_run:
        return summary

    _write_jsonl(rows_path, rows)
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return summary


def capture_from_dump(dump_file, out_dir, width: int, height: int,
                      screenshot_ref: str | None = None,
                      window: str | None = None, max_rows: int = DEFAULT_MAX_ROWS,
                      dry_run: bool = False) -> dict:
    """Offline path: label a saved UIA dump. No screen, no PowerShell, no PNG."""
    out = refuse_repo_path(out_dir)
    if _as_int(width) <= 0 or _as_int(height) <= 0:
        raise ValueError(f"--width/--height must be positive, got {width}x{height}")
    source = Path(dump_file)
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise AutolabelError(f"cannot read dump file {source}: {exc}") from exc
    tree = parse_dump(text)
    if not tree:
        raise AutolabelError(f"{source} contains no UIA elements (needs a JSON dump)")

    window_element = None
    if window:
        window_element, observed = find_window(tree, window)
        if window_element is None:
            shown = ", ".join(repr(n) for n in observed[:12]) or "none"
            raise AutolabelError(f"no top-level window matches {window!r}; "
                                 f"observed: {shown}")

    rows_path = out / "rows.jsonl"
    manifest_path = out / "manifest.json"
    ref = screenshot_ref or str(out / "screenshot.png")
    rect = window_element.get("bounds") if window_element is not None else None
    rows = triples(tree, width, height, ref, window=rect, max_rows=max_rows)

    title = _clean_name(window_element.get("name")) if window_element else ""
    if not title:
        candidates = top_level_windows(tree)
        if candidates:
            title = _clean_name(max(
                candidates,
                key=lambda e: _as_bounds(e.get("bounds"))[2] * _as_bounds(e.get("bounds"))[3],
            ).get("name"))
    manifest = build_manifest(rows, app_hint(title), title, ref, width, height)
    summary = {
        "rows": len(rows), "rows_path": str(rows_path), "screenshot_path": "",
        "manifest_path": str(manifest_path), "width": _as_int(width),
        "height": _as_int(height), "window_title": title, "app": manifest["app"],
        "dry_run": dry_run, "written": not dry_run,
    }
    if dry_run:
        return summary
    out.mkdir(parents=True, exist_ok=True)
    _write_jsonl(rows_path, rows)
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _print_rows(rows: list[dict], limit: int = 2) -> None:
    for index, row in enumerate(rows[:limit], 1):
        print(f"row {index}: {json.dumps(row, ensure_ascii=False)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Auto-label desktop grounding rows from a UIA tree + screenshot.")
    parser.add_argument("--out-dir", required=True,
                        help="output directory (must be outside the repo tree)")
    parser.add_argument("--window", default=None,
                        help="substring of a top-level window name to label")
    parser.add_argument("--dry-run", action="store_true",
                        help="print counts and planned paths, write nothing")
    parser.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    parser.add_argument("--dump-file", default=None,
                        help="label a saved UIA JSON dump instead of the live screen")
    parser.add_argument("--width", type=int, default=None,
                        help="frame width for --dump-file normalization")
    parser.add_argument("--height", type=int, default=None,
                        help="frame height for --dump-file normalization")
    parser.add_argument("--screenshot-ref", default=None,
                        help="image reference stored in rows (default: screenshot path)")
    args = parser.parse_args(argv)

    if args.dump_file:
        if args.width is None or args.height is None:
            print("autolabel: --dump-file needs --width and --height", file=sys.stderr)
            return 2
        if args.width <= 0 or args.height <= 0:
            print(f"autolabel: --width/--height must be positive, got "
                  f"{args.width}x{args.height}", file=sys.stderr)
            return 2
        try:
            summary = capture_from_dump(
                args.dump_file, args.out_dir, args.width, args.height,
                screenshot_ref=args.screenshot_ref, window=args.window,
                max_rows=args.max_rows, dry_run=args.dry_run)
        except RepoWriteRefused as exc:
            print(f"autolabel: {exc}", file=sys.stderr)
            return 2
        except (AutolabelError, ValueError) as exc:
            print(f"autolabel: {exc}", file=sys.stderr)
            return 1
        source = Path(args.dump_file)
        rows = []
        if not args.dry_run and Path(summary["rows_path"]).is_file():
            rows = [json.loads(line) for line in
                    Path(summary["rows_path"]).read_text(encoding="utf-8").splitlines()
                    if line.strip()]
    else:
        if args.screenshot_ref:
            print("autolabel: --screenshot-ref is only valid with --dump-file",
                  file=sys.stderr)
            return 2
        try:
            summary = capture(args.out_dir, window=args.window,
                              max_rows=args.max_rows, dry_run=args.dry_run)
        except RepoWriteRefused as exc:
            print(f"autolabel: {exc}", file=sys.stderr)
            return 2
        except (AutolabelError, ValueError) as exc:
            print(f"autolabel: {exc}", file=sys.stderr)
            return 1
        source = None
        rows = []
        if not args.dry_run and Path(summary["rows_path"]).is_file():
            rows = [json.loads(line) for line in
                    Path(summary["rows_path"]).read_text(encoding="utf-8").splitlines()
                    if line.strip()]

    mode = "dry-run" if args.dry_run else "wrote"
    origin = f" from {source}" if source else ""
    print(f"autolabel: {mode} {summary['rows']} rows{origin} "
          f"| {summary['width']}x{summary['height']} "
          f"| window {summary['window_title']!r} app {summary['app']!r}")
    if args.dry_run:
        print(f"would write: {summary['rows_path']}")
        if not args.dump_file:
            print(f"would write: {summary['screenshot_path']}")
        print(f"would write: {summary['manifest_path']}")
    else:
        print(f"rows: {summary['rows_path']}")
        if summary["screenshot_path"]:
            print(f"screenshot: {summary['screenshot_path']}")
        print(f"manifest: {summary['manifest_path']}")
    _print_rows(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
