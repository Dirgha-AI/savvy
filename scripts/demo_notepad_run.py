#!/usr/bin/env python
"""Clean real Windows capture: Actuator -> Notepad -> UIA read-back, on video.

Launches Notepad, maximizes it, records the desktop only while the gated type
runs, reads the document back through UIA, verifies the text, closes Notepad
without saving and stops the recorder. Outputs under runs/demo/notepad/:

  receipts.jsonl    hash-chained receipts from the Actuator (DRIVE) run
  recording.mp4     full-desktop gdigrab capture (Notepad maximized)
  stills/01-typed.png
  summary.json

Usage:
    python scripts/demo_notepad_run.py [--text "..."] [--beat 0.8]
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "src", ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import drive_demo as dd  # noqa: E402
from savvy.actuator import Actuator  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

DEFAULT_TEXT = "Handoff note: staging cache untouched. Release notes with Priya."
RUN_DIR = ROOT / "marketing" / "demo" / "runs" / "notepad"


def _title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def maximize_pid_window(pid: int, timeout_s: float = 8.0) -> str:
    """Maximize the visible top-level window owned by pid; returns its title."""
    user32 = ctypes.windll.user32
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        found: list[int] = []

        def callback(hwnd, _lparam):
            owner = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(hwnd):
                title = _title(hwnd)
                if "notepad" in title.lower():
                    found.append(hwnd)
            return True

        user32.EnumWindows(proc_type(callback), 0)
        if found:
            hwnd = found[0]
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            try:
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            time.sleep(0.5)
            return _title(hwnd)
        time.sleep(0.2)
    raise TimeoutError(f"no visible Notepad window for pid {pid}")


def ffprobe_facts(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not path.exists():
        return {}
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        return {}
    try:
        meta = json.loads(proc.stdout)
        stream = (meta.get("streams") or [{}])[0]
        return {"width": stream.get("width"), "height": stream.get("height"),
                "fps": stream.get("r_frame_rate"),
                "duration_s": round(float(meta["format"]["duration"]), 2)}
    except Exception:
        return {}


def extract_still(recording: Path, at_s: float, still: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not recording.exists():
        return False
    still.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{at_s:.2f}",
         "-i", str(recording), "-frames:v", "1", str(still)],
        capture_output=True, text=True, timeout=60)
    return proc.returncode == 0 and still.exists() and still.stat().st_size > 1000


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Captured real Notepad run through the Actuator.")
    ap.add_argument("--text", default=DEFAULT_TEXT)
    ap.add_argument("--beat", type=float, default=0.9,
                    help="seconds to settle before/after typing")
    ap.add_argument("--out-dir", default=str(RUN_DIR))
    ap.add_argument("--no-record", action="store_true", help="skip the screen recording (debug)")
    args = ap.parse_args(argv)
    if platform.system() != "Windows":
        print("demo_notepad_run needs Windows")
        return 1
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg not found on PATH")
        return 2
    text = args.text.strip()
    if not text:
        ap.error("--text must not be empty")

    out_dir = Path(args.out_dir)
    stills_dir = out_dir / "stills"
    out_dir.mkdir(parents=True, exist_ok=True)
    stills_dir.mkdir(parents=True, exist_ok=True)
    receipts_path = out_dir / "receipts.jsonl"
    recording = out_dir / "recording.mp4"
    for stale in (receipts_path, recording):
        if stale.exists():
            stale.unlink()
    summary: dict = {"text": text, "receipts": None, "recording": None,
                     "verify": None, "stills": []}

    proc = None
    ff = None
    try:
        if not dd._gated(dd.Action(kind="script", text=dd.NOTEPAD)):
            print("launch refused by gate")
            return 1
        proc = subprocess.Popen([dd.NOTEPAD])
        print(f"[1] launch notepad.exe pid={proc.pid}")
        info = dd.wait_for_notepad(proc.pid)
        print(f"[2] window {info['window']!r} | {info['role']} {info['name']!r}")
        title = maximize_pid_window(proc.pid)
        print(f"[3] maximized: {title!r}")

        started = time.monotonic()
        if not args.no_record:
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            ff = subprocess.Popen(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "gdigrab", "-framerate", "24", "-i", "desktop",
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                 "-threads", "2", "-pix_fmt", "yuv420p", str(recording)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=creation)
            time.sleep(max(0.4, args.beat))

        receipts = ReceiptLog(receipts_path)
        executor = dd.UiaExecutor(proc.pid)
        actuator = Actuator(receipts, mode=ActuationMode.DRIVE, executor=executor)
        outcome = dd.send_marker(actuator, text)
        typed_at = time.monotonic() - started
        print(f"[4] actuator: status={outcome.status} command={outcome.command!r} "
              f"receipt={(outcome.receipt_hash or '')[:16]}...")
        if outcome.status != "executed":
            raise RuntimeError(f"actuator did not execute: {outcome.status} {outcome.reason}")

        after_info = dd.read_document(proc.pid)
        after = after_info["text"]
        ok, why = dd.verify_marker(after, text)
        print(f"[5] read-back: {after!r} ({len(after)} chars)")
        print(f"[6] verify: {'PASS' if ok else 'FAIL'} - {why}")
        summary["verify"] = {"passed": bool(ok), "detail": why, "observed": after,
                             "observed_chars": len(after)}
        if not ok:
            raise RuntimeError(f"read-back did not contain the text: {why}")
        time.sleep(max(0.8, args.beat + 0.6))
        print(f"[7] close: {dd.close_notepad(proc)}")
        proc = None
        time.sleep(0.4)
    finally:
        if ff is not None:
            try:
                if ff.stdin:
                    ff.stdin.write(b"q\n")
                    ff.stdin.flush()
                ff.wait(timeout=12)
            except Exception:
                try:
                    ff.terminate()
                    ff.wait(timeout=5)
                except Exception:
                    ff.kill()
        if proc is not None:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            except Exception:
                pass

    ok_chain, message = verify(receipts_path)
    records = sum(1 for line in receipts_path.read_text(encoding="utf-8").splitlines() if line.strip())
    summary["receipts"] = {"chain_ok": ok_chain, "message": message, "records": records}
    facts = ffprobe_facts(recording)
    still = stills_dir / "01-typed.png"
    still_at = round(min(max(typed_at + 0.7, 1.0), max(1.0, facts.get("duration_s", 6.0) - 0.6)), 2)
    still_ok = extract_still(recording, still_at, still)
    if still_ok:
        summary["stills"].append({"name": still.name, "at_s": still_at,
                                  "bytes": still.stat().st_size})
    try:
        rec_rel = str(recording.resolve().relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        rec_rel = str(recording)
    summary["recording"] = {"path": rec_rel,
                            "bytes": recording.stat().st_size if recording.exists() else 0,
                            "typed_at_s": round(typed_at, 2), **facts}
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"[8] receipts: {message} -> {receipts_path}")
    if facts:
        print(f"[9] recording: {facts.get('duration_s')}s {facts.get('width')}x{facts.get('height')} "
              f"@ {facts.get('fps')} -> {recording}")
    print(f"[10] still: {still} at {still_at}s" if still_ok else "[10] still: none")
    return 0 if (ok_chain and summary["verify"]["passed"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
