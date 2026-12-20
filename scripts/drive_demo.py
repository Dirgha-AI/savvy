#!/usr/bin/env python
"""Real-input drive demo: type a marker into Notepad through the Actuator.

    python scripts/drive_demo.py [--dry-run]

One end-to-end pass on this Windows host:

    launch notepad.exe -> wait for its window in the UIA tree -> type the
    marker through Actuator(DRIVE) -> read the document text back through UIA
    -> verify the marker -> close Notepad without saving.

Every real action is classified by the gate first: the launch and the close
are checked with ``gate.classify``, and the typing goes through the Actuator,
which classifies internally and refuses a BLOCK. The UIA executor understands
exactly one rendered command -- the Actuator's ``input text '...'`` -- and
types that text into the pid-scoped document control with SendKeys, after
proving the focused element belongs to our Notepad process. Nothing is spliced
into a PowerShell script: the pid and the text travel as environment
variables, and the script only reads them.

The run fails honestly: a missing window/editor or a text that does not read
back prints exactly what was observed and exits 1. ``--dry-run`` touches
nothing (no Notepad, no PowerShell, no input): it prints the plan and the
Actuator's planned command in DRY_RUN mode.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.actuator import ActOutcome, Actuator  # noqa: E402
from savvy.drivers.uia import dump_tree  # noqa: E402
from savvy.gate import Action, ActuationMode, GateDecision, classify  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402

NOTEPAD = "notepad.exe"
# pwsh (PowerShell 7) first: on this host Windows PowerShell 5.1's UIA client
# cannot see Notepad's document control, while pwsh can. Fall back for hosts
# that only ship 5.1.
POWERSHELL = shutil.which("pwsh") or "powershell.exe"
MARKER_PREFIX = "savvy drive test "
WINDOW_TIMEOUT_S = 20.0
PS_TIMEOUT_S = 30

_TYPE_PREFIX = "input text '"

# Shared UIA prelude: find this pid's top-level window, then its document/edit
# control (classic Notepad: Document "Text Editor"; some builds: Edit). The raw
# view is walked because the control view can flatten the editor to a Pane.
# Everything user-supplied arrives through the environment, never the script.
_PS_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$procId = [int]$env:SAVVY_DRIVE_PID
$root = [System.Windows.Automation.AutomationElement]::RootElement
$cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ProcessIdProperty, $procId)
# A process owns several top-level windows (Notepad: the frame plus hidden IME
# windows), and FindFirst is z-order dependent -- pick the named Window.
$candidates = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)
$win = $null
foreach ($candidate in $candidates) {
    try {
        $candidateRole = ([string]$candidate.Current.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
        if ($candidateRole -eq 'Window' -and [string]$candidate.Current.Name) {
            $win = $candidate
            break
        }
    } catch { }
}
if ($null -eq $win) { 'ERROR no top-level Notepad window for pid ' + $procId; exit 1 }

$walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
$doc = $null
$queue = New-Object System.Collections.Queue
$queue.Enqueue($win)
while ($queue.Count -gt 0 -and $null -eq $doc) {
    $el = $queue.Dequeue()
    try {
        $role = ([string]$el.Current.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
        $name = [string]$el.Current.Name
        if ($role -eq 'Document' -or ($role -eq 'Edit' -and $name -eq 'Text Editor')) {
            $doc = $el
            break
        }
        $child = $walker.GetFirstChild($el)
        while ($null -ne $child) {
            $queue.Enqueue($child)
            $child = $walker.GetNextSibling($child)
        }
    } catch { }
}
if ($null -eq $doc) { 'ERROR no document/edit control under the Notepad window'; exit 1 }
"""

# Read the document text: TextPattern (classic Notepad), then ValuePattern,
# then the control's Name -- and fail closed when none of them yields a value.
_PS_READ = _PS_PRELUDE + r"""
$value = $null
try {
    $tp = $doc.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern)
    $value = $tp.DocumentRange.GetText(-1)
} catch {
    try {
        $vp = $doc.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
        $value = $vp.Current.Value
    } catch {
        try { $value = [string]$doc.Current.Name } catch { }
    }
}
if ($null -eq $value) { 'ERROR document exposes no readable text'; exit 1 }
[pscustomobject]@{
    window = [string]$win.Current.Name
    role   = ([string]$doc.Current.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
    name   = [string]$doc.Current.Name
    text   = [string]$value
} | ConvertTo-Json -Compress
"""

# Type the marker: focus the window and the document, prove the focused
# element belongs to our process (otherwise send nothing at all), then
# SendKeys the escaped text.
_PS_TYPE = _PS_PRELUDE + r"""
Add-Type -AssemblyName System.Windows.Forms
$text = [string]$env:SAVVY_DRIVE_TEXT
$role = ([string]$doc.Current.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
$docName = [string]$doc.Current.Name

$win.SetFocus()
Start-Sleep -Milliseconds 200
$doc.SetFocus()
Start-Sleep -Milliseconds 200

$focused = [System.Windows.Automation.AutomationElement]::FocusedElement
if ($null -eq $focused) { 'ERROR no focused element after SetFocus'; exit 1 }
$focusedPid = [int]$focused.Current.ProcessId
if ($focusedPid -ne $procId) {
    'ERROR focus is on pid ' + $focusedPid + ', refusing to type'; exit 1
}
$escaped = [regex]::Replace($text, '([+^%~()\[\]{}])', '{$1}')
[System.Windows.Forms.SendKeys]::SendWait($escaped)
Start-Sleep -Milliseconds 400
'OK typed ' + $text.Length + ' chars into ' + $role + ' ''' + $docName + ''''
"""


# -- pure helpers -----------------------------------------------------------

def build_marker(now: datetime | None = None) -> str:
    """Short, SendKeys-safe marker: prefix + compact local timestamp."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{MARKER_PREFIX}{stamp}"


def typed_text_from_command(command: str) -> str:
    """Recover the text from the Actuator's rendered typing command.

    The Actuator renders ``type`` as the phone layer's ADB line
    ``input text '<text>'`` (single quotes escaped as ``'\\''``). The UIA
    executor accepts exactly that shape and refuses anything else.
    """
    if not (isinstance(command, str) and command.startswith(_TYPE_PREFIX)
            and command.endswith("'")):
        raise ValueError(f"UIA executor only handles type commands, got {command!r}")
    return command[len(_TYPE_PREFIX):-1].replace("'\\''", "'")


def verify_marker(observed: str, marker: str) -> tuple[bool, str]:
    """Read-back check: the marker must appear verbatim in the observed text."""
    if not marker.strip():
        return False, "empty marker: nothing to verify"
    text = observed or ""
    if marker in text:
        return True, f"marker present in {len(text)} observed chars"
    return False, f"marker not found in {len(text)} observed chars"


def notepad_elements(tree: list[dict]) -> list[dict]:
    """Dump rows that belong to a Notepad window or its editor (evidence only)."""
    out = []
    for el in tree:
        if not isinstance(el, dict):
            continue
        name = str(el.get("name", ""))
        if "notepad" in name.lower() or name.strip().lower() == "text editor":
            out.append(el)
    return out


def _last_json_line(text: str) -> str | None:
    """Last complete JSON object line in PowerShell output (banner-tolerant)."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return line
    return None


# -- PowerShell runners -----------------------------------------------------

def _run_ps(script: str, env_extra: dict[str, str],
            timeout_s: int = PS_TIMEOUT_S) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout_s, env=env,
    )


def _ps_error(proc: subprocess.CompletedProcess) -> str:
    return ((proc.stdout or "").strip() or (proc.stderr or "").strip()
            or f"powershell exit {proc.returncode}")


def read_document(pid: int, timeout_s: int = PS_TIMEOUT_S) -> dict:
    """Read window/role/name/text from the UIA tree; raises RuntimeError on failure."""
    proc = _run_ps(_PS_READ, {"SAVVY_DRIVE_PID": str(pid)}, timeout_s=timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(_ps_error(proc))
    line = _last_json_line(proc.stdout)
    if line is None:
        raise RuntimeError(f"no JSON in UIA output: {(proc.stdout or '').strip()!r}")
    try:
        data = json.loads(line)
    except ValueError as exc:
        raise RuntimeError(f"malformed UIA JSON ({exc}): {line!r}") from exc
    if not isinstance(data, dict) or "text" not in data:
        raise RuntimeError(f"unexpected UIA JSON: {line!r}")
    return data


def type_into_window(pid: int, text: str, timeout_s: int = PS_TIMEOUT_S) -> str:
    """Send ``text`` to the pid's Notepad editor via UIA + SendKeys."""
    proc = _run_ps(_PS_TYPE, {"SAVVY_DRIVE_PID": str(pid), "SAVVY_DRIVE_TEXT": text},
                   timeout_s=timeout_s)
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out.startswith("OK"):
        raise RuntimeError(_ps_error(proc))
    return out


def wait_for_notepad(pid: int, timeout_s: float = WINDOW_TIMEOUT_S) -> dict:
    """Poll the UIA tree until this pid's window and editor exist, then describe them."""
    deadline = time.monotonic() + timeout_s
    last = "window not seen yet"
    while time.monotonic() < deadline:
        try:
            return read_document(pid)
        except RuntimeError as exc:
            last = str(exc)
            time.sleep(0.4)
    raise TimeoutError(
        f"notepad window/editor not found within {timeout_s:.0f}s (last: {last})")


class UiaExecutor:
    """DeviceExecutor bound to one Notepad pid; types only rendered type commands."""

    def __init__(self, pid: int, type_fn=type_into_window):
        self.pid = pid
        self.type_fn = type_fn
        self.commands: list[str] = []

    def run(self, command: str) -> str:
        text = typed_text_from_command(command)
        self.commands.append(command)
        return self.type_fn(self.pid, text)


def send_marker(actuator: Actuator, marker: str, *, planned_context=None,
                readback_spec=None) -> ActOutcome:
    """One gated Actuator step: type the marker at the element target."""
    return actuator.act(Action(kind="type", text=marker, target="element"),
                        element=None, point=None,
                        planned_context=planned_context,
                        readback_spec=readback_spec)


# -- real run ---------------------------------------------------------------

def _gated(action: Action) -> bool:
    """Classify a real action; only an ALLOW may proceed."""
    risk, decision, reason = classify(action)
    print(f"    gate {action.kind} {action.text!r}: "
          f"{risk.value}/{decision.value} ({reason})")
    return decision is GateDecision.ALLOW


def close_notepad(proc: subprocess.Popen) -> str:
    """Close without saving: gated WM_CLOSE first, then terminate.

    ``taskkill`` without ``/F`` posts WM_CLOSE; Notepad answers with a save
    prompt this demo deliberately never clicks, so after the wait the process
    is terminated (the prompt belongs to it and dies with it).
    """
    action = Action(kind="script", text=f"taskkill /PID {proc.pid}")
    if not _gated(action):
        return "refused by gate; Notepad left open"
    subprocess.run(["taskkill", "/PID", str(proc.pid)], capture_output=True,
                   text=True, timeout=PS_TIMEOUT_S)
    try:
        proc.wait(timeout=5)
        return "closed via WM_CLOSE (no save prompt)"
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        return "save prompt appeared; process terminated without saving"


def run_demo(marker: str | None = None, receipts_dir: str | Path | None = None) -> int:
    """The real end-to-end pass; returns the exit code."""
    if platform.system() != "Windows":
        print(f"drive_demo: real run needs Windows UIA, this is {platform.system()}",
              file=sys.stderr)
        return 1
    marker = marker or build_marker()
    print(f"[1] marker: {marker!r}")

    if not _gated(Action(kind="script", text=NOTEPAD)):
        print("[2] launch refused by gate")
        return 1
    proc = subprocess.Popen([NOTEPAD])
    print(f"[2] launch: {NOTEPAD} pid={proc.pid}")

    code = 1
    try:
        info = wait_for_notepad(proc.pid)
        print(f"[3] window: {info['window']!r} | "
              f"{info['role']} {info['name']!r} (pid {proc.pid})")

        tree = dump_tree()
        rows = notepad_elements(tree)
        print(f"[4] uia tree: {len(tree)} elements; notepad rows:")
        for el in rows:
            print(f"      #{el['ref']} {el['role']} {el['name']!r}")

        before = info["text"]
        print(f"[5] before: {before!r} ({len(before)} chars)")

        if receipts_dir is not None:
            out_dir = Path(receipts_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            receipts = out_dir / "receipts.jsonl"
            if receipts.exists():
                receipts.unlink()  # demo run: start a fresh chain
        else:
            receipts_dir = Path(tempfile.mkdtemp(prefix="savvy-drive-"))
            receipts = receipts_dir / "receipts.jsonl"
        executor = UiaExecutor(proc.pid)
        actuator = Actuator(ReceiptLog(receipts), mode=ActuationMode.DRIVE,
                            executor=executor)
        outcome = send_marker(actuator, marker)
        print(f"[6] drive: status={outcome.status} command={outcome.command!r} "
              f"receipt={outcome.receipt_hash[:16]}... reason={outcome.reason!r}")
        print(f"    receipts: {receipts}")
        if outcome.status != "executed":
            print(f"[6] FAIL: actuator did not execute ({outcome.status}: {outcome.reason})")
            return 1

        after_info = read_document(proc.pid)
        after = after_info["text"]
        print(f"[7] after: {after!r} ({len(after)} chars)")

        ok, why = verify_marker(after, marker)
        print(f"[8] verify: {'PASS' if ok else 'FAIL'} - {why}")
        if not ok:
            print(f"[8] FAIL: observed {after_info['role']} {after_info['name']!r} "
                  f"text {after!r} does not contain {marker!r}")
            return 1
        code = 0
    except (RuntimeError, TimeoutError, OSError, subprocess.SubprocessError) as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}")
    finally:
        print(f"[9] close: {close_notepad(proc)}")

    if code == 0:
        print("[10] PASS: marker typed through the Actuator and read back from UIA")
    return code


def dry_run(marker: str) -> int:
    """Plan only: no Notepad, no PowerShell, no input -- just the rendered plan."""
    print(f"[dry-run] marker: {marker!r}")
    print("[dry-run] would launch notepad.exe and wait for its window in the UIA tree")
    print("[dry-run] would type the marker through Actuator(DRIVE) into the document control")
    print("[dry-run] would read the document text back through UIA and verify the marker")
    print("[dry-run] would close Notepad without saving (WM_CLOSE, then terminate)")
    with tempfile.TemporaryDirectory(prefix="savvy-drive-dry-") as tmp:
        actuator = Actuator(ReceiptLog(Path(tmp) / "receipts.jsonl"),
                            mode=ActuationMode.DRY_RUN)
        outcome = send_marker(actuator, marker)
    print(f"[dry-run] actuator: status={outcome.status} command={outcome.command!r} "
          f"reason={outcome.reason!r}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Type a marker into Notepad through the Actuator in DRIVE mode, "
                    "read it back from UIA and verify it.")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan; touch nothing")
    parser.add_argument("--text", default=None,
                        help="exact text to type (default: generated 'savvy drive test ...' marker)")
    parser.add_argument("--receipts-dir", default=None,
                        help="write receipts.jsonl into this directory (default: a temp dir)")
    args = parser.parse_args(argv)
    marker = args.text if args.text is not None else build_marker()
    if not marker.strip():
        parser.error("--text must not be empty")
    if args.dry_run:
        return dry_run(marker)
    return run_demo(marker, receipts_dir=args.receipts_dir)


if __name__ == "__main__":
    raise SystemExit(main())
