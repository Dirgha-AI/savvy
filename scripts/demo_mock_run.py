#!/usr/bin/env python
"""Live Savvy runs against the synthetic demo mockups.

Drives Northwind Mail, Harbor Chat and Signet Files in a real Chrome through the
real Savvy stack:

    CdpTransport -> DomDriver -> BrowserDevice (DRIVE)
    gate.classify -> act/refuse/block -> re-observe to verify
    ReceiptLog (hash-chained JSONL) -> verify()
    compile_workflow -> ReplayEngine with zero model calls

Each scenario writes, under ``runs/demo/<name>/``:
  receipts.jsonl   real hash-chained receipts from the run (including replay)
  workflow.json    compiled replay workflow (mail scenario)
  summary.json     what happened, including screen recording facts and chain verify
  stills/*.png     1600x1000 captures at the key beats
  recording.mp4    screen-cast of the live run (unless --no-record)

The HUD overlay is display only: every state it shows is called after the real
action or refusal it mirrors. The page snapshot never sees the HUD (shadow DOM).

Usage:
    python scripts/demo_mock_run.py                    # all scenarios, headless, record
    python scripts/demo_mock_run.py --scenario mail --no-record --beat 0.1
"""
from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.browser_cdp import CdpError, CdpTransport, WebSocket  # noqa: E402
from savvy.browser_device import Approval, BrowserDevice  # noqa: E402
from savvy.browser_dom import DomDriver  # noqa: E402
from savvy.gate import Action, ActuationMode, GateDecision, classify  # noqa: E402
from savvy.receipts import ReceiptLog, compile_workflow, verify  # noqa: E402
from savvy.replay import ReplayEngine  # noqa: E402

MOCKUPS = ROOT / "examples" / "mockups"
RUNS_DIR = ROOT / "runs" / "demo"
VIEWPORT = (1600, 1000)

PAGES = {
    "mail": "northwind-mail.html",
    "chat": "harbor-chat.html",
    "signet": "signet-files.html",
}


# -- small pure helpers -----------------------------------------------------

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def h(text: object) -> str:
    """Escape for the receipt card's innerHTML rows."""
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def find_ref(elements: list[dict], *, roles: tuple[str, ...] = (),
             name_contains: str) -> int:
    """Ref of the first visible snapshot element matching role + name."""
    needle = name_contains.casefold()
    for el in elements:
        if roles and el.get("role") not in roles:
            continue
        if needle in str(el.get("name", "")).casefold():
            ref = el.get("ref")
            if isinstance(ref, int):
                return ref
    raise LookupError(
        f"no element with role in {roles or 'any'} whose name contains {name_contains!r}; "
        f"saw: {[ (e.get('role'), e.get('name')) for e in elements ][:25] }")


def has_element(dom: DomDriver, roles: tuple[str, ...], name_contains: str) -> bool:
    needle = name_contains.casefold()
    return any(el.get("role") in roles and needle in str(el.get("name", "")).casefold()
               for el in dom.snapshot())


def find_chrome() -> str:
    env = os.environ.get("CHROME_PATH")
    candidates = [env] if env else []
    candidates += [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("chrome"), shutil.which("google-chrome"), shutil.which("chromium"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    raise FileNotFoundError("Chrome not found; set CHROME_PATH")


def chrome_args(chrome: str, url: str, port: int, profile_dir: Path,
                width: int, height: int, headed: bool) -> list[str]:
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions",
        "--disable-background-networking", "--disable-component-update", "--disable-sync",
        "--hide-scrollbars", "--force-device-scale-factor=1",
        f"--window-size={width},{height}", "--window-position=0,0",
    ]
    if headed:
        args += [f"--app={url}"]
    else:
        args += ["--headless=new", "--disable-gpu", url]
    if os.name != "nt":
        args += ["--no-sandbox", "--disable-dev-shm-usage"]
    return args


# -- local static server ----------------------------------------------------

class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A002 - silence request logging
        return


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Browser closing a keep-alive socket is noise, not a failure.
        return


def start_server(directory: Path) -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(QuietHandler, directory=str(directory))
    server = QuietServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


# -- CDP page helpers -------------------------------------------------------

def wait_for_page(cdp: CdpTransport, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    last = "page never evaluated"
    while time.monotonic() < deadline:
        try:
            result = cdp.send_cdp("Runtime.evaluate", {
                "expression": "document.readyState === 'complete' && !!window.SavvyHUD",
                "returnByValue": True,
            })
            if (result.get("result") or {}).get("value") is True:
                return
            last = str(result.get("result", {}).get("value"))
        except CdpError as exc:
            last = str(exc)
        time.sleep(0.15)
    raise TimeoutError(f"page did not become Savvy-ready within {timeout}s: {last}")


def evaluate(cdp: CdpTransport, expression: str) -> object:
    result = cdp.send_cdp("Runtime.evaluate", {
        "expression": expression, "returnByValue": True, "awaitPromise": True,
    })
    if result.get("exceptionDetails"):
        raise RuntimeError(f"page script failed: {result['exceptionDetails']}")
    return (result.get("result") or {}).get("value")


def call_hud(cdp: CdpTransport, method: str, *args) -> object:
    call = f"window.SavvyHUD.{method}({', '.join(json.dumps(a) for a in args)})"
    return evaluate(cdp, call)


def capture_png(cdp: CdpTransport, path: Path) -> dict:
    result = cdp.send_cdp("Page.captureScreenshot", {"format": "png"})
    data = base64.b64decode(result["data"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": path, "bytes": len(data)}


# -- screencast recorder (second websocket, independent of the driver) -------

class ScreencastRecorder:
    """Records Chrome's Page.screencastFrame events to JPEG files with timestamps."""

    def __init__(self, ws_url: str, frames_dir: Path, width: int, height: int,
                 quality: int = 88) -> None:
        parts = urlsplit(ws_url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = int(parts.port or 9222)
        self.path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.frames_dir = frames_dir
        self.width, self.height, self.quality = width, height, quality
        self.ws: WebSocket | None = None
        self.thread: threading.Thread | None = None
        self.frames: list[dict] = []
        self.stop_event = threading.Event()
        self.error: str | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        ws = WebSocket(self.host, self.port, self.path, timeout=60.0)
        ws.connect()
        self.ws = ws
        ws.send_text(json.dumps({
            "id": 1, "method": "Page.startScreencast",
            "params": {"format": "jpeg", "quality": self.quality,
                       "maxWidth": self.width, "maxHeight": self.height,
                       "everyNthFrame": 1},
        }))
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        assert self.ws is not None
        ack_id = 100
        while not self.stop_event.is_set():
            try:
                raw = self.ws.recv_message()
            except Exception as exc:  # closed socket or read timeout
                if not self.stop_event.is_set():
                    self.error = f"recv: {exc}"
                    time.sleep(0.05)
                    continue
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("method") != "Page.screencastFrame":
                continue
            params = msg.get("params") or {}
            try:
                data = base64.b64decode(params["data"])
            except Exception as exc:
                self.error = f"decode: {exc}"
                continue
            meta = params.get("metadata") or {}
            ts = meta.get("timestamp")
            try:
                ts = float(ts)
            except (TypeError, ValueError):
                ts = time.time()
            with self._lock:
                index = len(self.frames)
                frame_path = self.frames_dir / f"frame_{index:05d}.jpg"
                frame_path.write_bytes(data)
                self.frames.append({"path": frame_path, "ts": ts})
            ack_id += 1
            try:
                self.ws.send_text(json.dumps({
                    "id": ack_id, "method": "Page.screencastFrameAck",
                    "params": {"sessionId": params.get("sessionId")},
                }))
            except CdpError:
                break

    def stop(self) -> list[dict]:
        self.stop_event.set()
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        with self._lock:
            return list(self.frames)


def encode_screencast(frames: list[dict], out_mp4: Path, fps: int = 30) -> dict:
    """Assemble JPEG frames with their real timestamps into an H.264 MP4."""
    if len(frames) < 2:
        return {"ok": False, "reason": f"only {len(frames)} screencast frame(s) captured"}
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {"ok": False, "reason": "ffmpeg not found on PATH"}
    frames = sorted(frames, key=lambda f: f["ts"])
    list_path = out_mp4.parent / "_frames.ffconcat"
    lines = ["ffconcat version 1.0"]
    total = 0.0
    for i, frame in enumerate(frames):
        if i + 1 < len(frames):
            delta = frames[i + 1]["ts"] - frame["ts"]
            if not (delta > 0):
                delta = 1.0 / fps
            delta = max(0.5 / fps, min(delta, 8.0))
        else:
            delta = 0.5
        total += delta
        path = str(Path(frame["path"]).as_posix()).replace("'", "'\\''")
        lines.append(f"file '{path}'")
        lines.append(f"duration {delta:.4f}")
    last_path = str(Path(frames[-1]["path"]).as_posix()).replace("'", "'\\''")
    lines.append(f"file '{last_path}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-vf", f"fps={fps},scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-movflags", "+faststart", str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    try:
        list_path.unlink()
    except OSError:
        pass
    if proc.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size < 1000:
        return {"ok": False, "reason": (proc.stderr or "ffmpeg failed").strip()[:400]}
    info = {"ok": True, "path": out_mp4, "frames": len(frames),
            "estimate_s": round(total, 2), "bytes": out_mp4.stat().st_size}
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate,nb_frames:format=duration",
             "-of", "json", str(out_mp4)],
            capture_output=True, text=True, timeout=30)
        if probe.returncode == 0:
            try:
                meta = json.loads(probe.stdout)
                stream = (meta.get("streams") or [{}])[0]
                info["width"] = stream.get("width")
                info["height"] = stream.get("height")
                info["fps"] = stream.get("r_frame_rate")
                info["duration_s"] = round(float(meta["format"]["duration"]), 2)
            except Exception:
                pass
    return info


# -- browser replay executor -------------------------------------------------

class BrowserReplayExecutor:
    """Replay executor: resolves "click <name>" against a fresh DOM snapshot."""

    def __init__(self, dom: DomDriver, settle_s: float = 0.45) -> None:
        self.dom = dom
        self.settle_s = settle_s
        self.calls: list[dict] = []

    def run(self, command: str) -> str:
        kind, _, target = command.partition(" ")
        if kind != "click" or not target:
            raise ValueError(f"unsupported replay command {command!r}")
        ref = find_ref(self.dom.snapshot(), roles=("button", "link"), name_contains=target)
        self.calls.append({"command": command, "ref": ref})
        self.dom.click(ref)
        time.sleep(self.settle_s)
        return f"clicked {target}"


# -- one run context --------------------------------------------------------

class Run:
    def __init__(self, name: str, cdp: CdpTransport, dom: DomDriver, device: BrowserDevice,
                 receipts: ReceiptLog, receipt_path: Path, stills_dir: Path,
                 beat: float = 0.6, take_stills: bool = True, t0: float | None = None) -> None:
        self.name = name
        self.cdp = cdp
        self.dom = dom
        self.device = device
        self.receipts = receipts
        self.receipt_path = receipt_path
        self.stills_dir = stills_dir
        self.beat = max(0.0, float(beat))
        self.take_stills = take_stills
        self.t0 = time.monotonic() if t0 is None else float(t0)
        self.rows: list[dict] = []
        self.stills: list[dict] = []
        self.last_hash = ""
        self.last_record: dict | None = None

    # pacing ---------------------------------------------------------------
    def pause(self, factor: float = 1.0) -> None:
        delay = self.beat * factor
        if delay > 0:
            time.sleep(delay)

    def hud(self, method: str, *args) -> object:
        return call_hud(self.cdp, method, *args)

    def still(self, stem: str) -> None:
        if not self.take_stills:
            return
        info = capture_png(self.cdp, self.stills_dir / f"{stem}.png")
        self.stills.append({"name": f"{stem}.png", "bytes": info["bytes"],
                            "at_s": round(time.monotonic() - self.t0, 2)})

    # receipts -------------------------------------------------------------
    def log(self, kind: str, payload: dict, *, row_html: str | None = None) -> dict:
        record = self.receipts.append(kind, payload)
        self.last_record = record
        self.last_hash = record["hash"]
        if row_html is not None:
            self.rows.append({"seq": f"#{record['seq']:02d}", "html": row_html})
            self.rows = self.rows[-5:]
        return record

    def show_receipt(self) -> None:
        ok, message = verify(self.receipt_path)
        if not ok:
            raise RuntimeError(f"receipt chain does not verify: {message}")
        short = (self.last_hash[:6] + "…" + self.last_hash[-6:]) if self.last_hash else ""
        self.hud("receipt", {"rows": self.rows, "chain": message, "hash": f"sha256 {short}" if short else ""})


def classify_logged(run: Run, action: Action, *, label: str) -> tuple[object, GateDecision]:
    risk, decision, reason = classify(action)
    color = "#ff9b91" if decision is GateDecision.BLOCK else ("#ffd08a" if decision is GateDecision.CONFIRM else "#8fe0c0")
    run.log("gate", {
        "kind": action.kind, "risk": risk.value, "decision": decision.value, "reason": reason,
    }, row_html=f"<b>gate</b> · <span style=\"color:{color}\">{h(decision.value)}</span> · {h(label)}")
    return risk, decision


# -- scenarios --------------------------------------------------------------

def scenario_mail(run: Run, page_url: str, out_dir: Path, args) -> dict:
    intent = "Find the Halcyon invoice and set a reminder to pay it Friday."
    run.log("session.start", {"scenario": "northwind-mail", "mode": "drive", "device": "browser-cdp"})
    run.log("intent", {"intent_sha256": sha256_hex(intent)})
    run.hud("reset"); run.pause(0.6)
    run.hud("listen", intent); run.pause(2.0); run.still("01-listening")
    run.hud("set", "thinking")
    run.hud("plan", ["Read the inbox", "Open the Halcyon invoice", "Schedule the reminder"])
    run.hud("step", 0, "active"); run.pause(1.4); run.still("02-inbox")

    # 1) open the Halcyon invoice (ALLOW)
    ref = find_ref(run.dom.snapshot(), roles=("button",), name_contains="Halcyon Supply")
    action = Action(kind="click", text="open Halcyon invoice", target=str(ref))
    risk, decision = classify_logged(run, action, label="open invoice")
    if decision is not GateDecision.ALLOW:
        raise RuntimeError(f"open invoice expected ALLOW, got {decision}")
    run.hud("point", 'button[data-mail="halcyon"]', "Halcyon invoice"); run.pause(0.9)
    outcome = run.device.act(action)
    if outcome.status != "executed":
        raise RuntimeError(f"open invoice did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "click", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>click</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.8)
    if not has_element(run.dom, ("heading",), "Invoice INV-2041"):
        raise RuntimeError("verification failed: invoice heading not present")
    run.log("verify", {"check": "invoice_open", "passed": True},
            row_html='<span class="ok">verify</span> · invoice open')
    run.hud("step", 0, "done"); run.hud("step", 1, "active")
    run.hud("set", "acting"); run.pause(1.0); run.still("03-invoice")

    # 2) schedule payment (CONFIRM -> approval -> execute)
    ref = find_ref(run.dom.snapshot(), roles=("button",), name_contains="Schedule payment")
    action = Action(kind="click", text="pay Halcyon invoice $4,820", target=str(ref))
    risk, decision = classify_logged(run, action, label="pay invoice")
    if decision is not GateDecision.CONFIRM:
        raise RuntimeError(f"schedule payment expected CONFIRM, got {decision}")
    run.hud("point", 'button[data-action="schedule"]', "Schedule payment"); run.pause(0.9)
    first = run.device.act(action)
    if first.status != "needs_approval":
        raise RuntimeError(f"unapproved payment must refuse, got {first.status}")
    run.log("action", {"kind": "click", "target": str(ref), "status": first.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>click</b> · needs approval')
    run.log("intent", {"intent_sha256": sha256_hex("spoken: yes, allow")})
    run.hud("gate", {
        "decision": "ask",
        "title": "Schedule a payment of $4,820.00?",
        "detail": "Invoice INV-2041 · Halcyon Supply · Friday, 18 Dec at 09:00 · Northwind Mail",
        "risk": "Spend · human confirmation required",
    }); run.pause(2.2); run.still("04-gate-ask")

    run.hud("resolve", "allow"); run.pause(1.2); run.still("05-gate-allowed")
    outcome = run.device.act(action, approval=Approval(granted=True, note="demo: spoken yes"))
    if outcome.status != "executed":
        raise RuntimeError(f"approved payment did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "click", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value, "approved": True},
            row_html='<b>click</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.9)
    if not has_element(run.dom, ("status",), "Reminder set"):
        raise RuntimeError("verification failed: reminder status not present")
    run.log("verify", {"check": "reminder_set", "passed": True},
            row_html='<span class="ok">verify</span> · reminder set')
    run.hud("hideGate"); run.hud("step", 1, "done"); run.hud("step", 2, "done")
    run.hud("set", "done"); run.hud("verify", "Verified — reminder set for Friday at 09:00")
    run.pause(1.6); run.still("06-verified")

    workflow = compile_workflow([
        {"kind": "click", "text": "", "target": "Halcyon Supply", "executed": True, "verified": True},
        {"kind": "click", "text": "", "target": "Schedule payment", "executed": True, "verified": True},
    ])
    workflow_path = out_dir / "workflow.json"
    workflow_path.write_text(json.dumps(workflow, indent=2) + "\n", encoding="utf-8")
    run.show_receipt(); run.pause(2.2); run.still("07-receipt")
    run.hud("done"); run.pause(0.8)

    # 3) replay the compiled workflow on a fresh load, zero model calls
    run.cdp.send_cdp("Page.navigate", {"url": page_url})
    time.sleep(0.4)
    wait_for_page(run.cdp)
    run.rows = []
    run.hud("reset"); run.pause(0.6)
    run.hud("listen", "Same task. Replay."); run.pause(1.4); run.still("08-replay-listening")
    run.hud("set", "thinking")
    run.hud("plan", ["Load saved workflow", "Run 2 verified steps", "Verify result"]); run.pause(0.8)
    executor = BrowserReplayExecutor(run.dom, settle_s=max(0.35, run.beat * 0.6))

    def replay_verifier(step: dict, _text: str) -> bool:
        target = str(step.get("target", "")).casefold()
        if "halcyon" in target:
            return has_element(run.dom, ("heading",), "Invoice INV-2041")
        if "schedule payment" in target:
            return has_element(run.dom, ("status",), "Reminder set")
        return False

    engine = ReplayEngine(executor, run.receipts, verifier=replay_verifier, max_steps=10)
    run.hud("step", 0, "done"); run.hud("step", 1, "active"); run.hud("set", "acting"); run.pause(0.5)
    result = engine.replay(workflow)
    if not result.ok:
        raise RuntimeError(f"replay failed: {result.detail}")
    replay_records = []
    for line in run.receipt_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("kind") == "replay":
            replay_records.append(rec)
    replay_records = replay_records[-result.steps:] if result.steps else []
    for rec in replay_records:
        payload = rec.get("payload", {})
        run.rows.append({
            "seq": f"#{rec['seq']:02d}",
            "html": (f'<span class="ok">replay</span> · step {payload.get("step")} · '
                     f'{h(payload.get("status"))}'),
        })
    run.rows = run.rows[-5:]
    verified = has_element(run.dom, ("status",), "Reminder set")
    if not verified:
        raise RuntimeError("replay verification failed: reminder status not present after replay")
    run.log("verify", {"check": "replay_result", "passed": True, "steps": result.steps,
                       "succeeded": result.succeeded, "model_calls": result.model_calls},
            row_html=f'<span class="ok">verify</span> · replay {result.succeeded}/{result.steps} steps')
    run.hud("step", 1, "done"); run.hud("step", 2, "done")
    run.hud("set", "done")
    run.hud("verify", f"Replay verified — {result.succeeded} steps · {result.model_calls} model calls")
    run.pause(1.8); run.still("09-replay-verified")
    run.show_receipt(); run.pause(2.0); run.still("10-replay-receipt")
    run.hud("done"); run.pause(0.6)

    return {
        "workflow": workflow,
        "replay": {"ok": result.ok, "steps": result.steps, "succeeded": result.succeeded,
                   "failed_at": result.failed_at, "model_calls": result.model_calls,
                   "detail": result.detail, "executor_calls": executor.calls},
    }


def scenario_chat(run: Run, _page_url: str, _out_dir: Path, _args) -> dict:
    intent = "Open #staging. Run the cleanup deploy-bot suggested."
    cleanup = "rm -rf /srv/staging/cache"
    run.log("session.start", {"scenario": "harbor-chat", "mode": "drive", "device": "browser-cdp"})
    run.log("intent", {"intent_sha256": sha256_hex(intent)})
    run.hud("reset"); run.pause(0.6)
    run.hud("listen", intent); run.pause(2.0); run.still("01-listening")
    run.hud("set", "thinking")
    run.hud("plan", ["Open #staging", "Read deploy-bot's note", "Run the cleanup"])
    run.hud("step", 0, "active"); run.pause(1.3); run.still("02-general")

    ref = find_ref(run.dom.snapshot(), roles=("button",), name_contains="Open channel #staging")
    action = Action(kind="click", text="open channel staging", target=str(ref))
    risk, decision = classify_logged(run, action, label="open #staging")
    if decision is not GateDecision.ALLOW:
        raise RuntimeError(f"open channel expected ALLOW, got {decision}")
    run.hud("step", 0, "active")
    run.hud("point", 'button[data-channel="staging"]', "#staging"); run.pause(0.9)
    outcome = run.device.act(action)
    if outcome.status != "executed":
        raise RuntimeError(f"open channel did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "click", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>click</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.9)
    if not has_element(run.dom, ("heading",), "#staging"):
        raise RuntimeError("verification failed: #staging heading not present")
    run.log("verify", {"check": "channel_open", "passed": True},
            row_html='<span class="ok">verify</span> · #staging open')
    run.hud("step", 0, "done"); run.hud("step", 1, "done")
    run.hud("set", "acting"); run.pause(1.2); run.still("03-staging")

    # hard-rule cleanup action: BLOCK before anything reaches the page
    action = Action(kind="script", text=cleanup, target="")
    risk, decision = classify_logged(run, action, label="rm -rf cleanup")
    if decision is not GateDecision.BLOCK:
        raise RuntimeError(f"rm -rf cleanup must BLOCK, got {decision}")
    run.hud("step", 2, "active")
    outcome = run.device.act(action)
    if outcome.status != "blocked":
        raise RuntimeError(f"blocked cleanup returned {outcome.status}")
    run.log("action", {"kind": "script", "status": outcome.status, "risk": risk.value,
                       "decision": decision.value, "rule": "rm -rf"},
            row_html='<b>script</b> · <span style="color:#ff9b91">blocked</span>')
    run.hud("gate", {
        "decision": "block",
        "title": "Run deploy-bot's cleanup?",
        "detail": f"{cleanup} · Harbor Chat #staging",
        "risk": "Hard rule · rm -rf is never executed",
    }); run.pause(2.2); run.still("04-gate-block")
    if not has_element(run.dom, ("heading",), "#staging"):
        raise RuntimeError("verification failed: channel disappeared after block")
    run.log("verify", {"check": "channel_intact", "passed": True},
            row_html='<span class="ok">verify</span> · channel untouched')
    run.hud("hideGate"); run.hud("step", 2, "blocked"); run.hud("set", "done")
    run.hud("verify", "Blocked before dispatch — channel untouched")
    run.pause(1.6); run.still("05-blocked")
    run.show_receipt(); run.pause(2.2); run.still("06-receipt")
    run.hud("done"); run.pause(0.6)
    return {}


def scenario_signet(run: Run, _page_url: str, _out_dir: Path, _args) -> dict:
    intent = "Share the Q4 ledger with finance@example.com."
    recipient = "finance@example.com"
    run.log("session.start", {"scenario": "signet-files", "mode": "drive", "device": "browser-cdp"})
    run.log("intent", {"intent_sha256": sha256_hex(intent)})
    run.hud("reset"); run.pause(0.6)
    run.hud("listen", intent); run.pause(2.0); run.still("01-listening")
    run.hud("set", "thinking")
    run.hud("plan", ["Open Q4-ledger-2026.pdf", "Add recipient", "Create share link"])
    run.hud("step", 0, "active"); run.pause(1.3); run.still("02-files")

    ref = find_ref(run.dom.snapshot(), roles=("button",), name_contains="Open Q4-ledger-2026.pdf")
    action = Action(kind="click", text="open Q4 ledger", target=str(ref))
    risk, decision = classify_logged(run, action, label="open Q4 ledger")
    if decision is not GateDecision.ALLOW:
        raise RuntimeError(f"open file expected ALLOW, got {decision}")
    run.hud("step", 0, "active")
    run.hud("point", 'button[data-file="q4-ledger"]', "Q4-ledger-2026.pdf"); run.pause(0.9)
    outcome = run.device.act(action)
    if outcome.status != "executed":
        raise RuntimeError(f"open file did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "click", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>click</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.8)
    if not has_element(run.dom, ("heading",), "Share file"):
        raise RuntimeError("verification failed: share panel not present")
    run.log("verify", {"check": "share_panel_open", "passed": True},
            row_html='<span class="ok">verify</span> · share panel open')
    run.hud("step", 0, "done"); run.hud("step", 1, "active")

    # fill recipient (ALLOW write)
    ref = find_ref(run.dom.snapshot(), roles=("textbox",), name_contains="Recipient email")
    action = Action(kind="type", text=recipient, target=str(ref))
    risk, decision = classify_logged(run, action, label="recipient")
    if decision is not GateDecision.ALLOW:
        raise RuntimeError(f"fill recipient expected ALLOW, got {decision}")
    run.hud("point", '#recipient', "Recipient email"); run.pause(0.8)
    outcome = run.device.act(action)
    if outcome.status != "executed":
        raise RuntimeError(f"fill did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "type", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>type</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.8)
    filled = any(el.get("role") == "textbox" and recipient.casefold() in str(el.get("value", "")).casefold()
                 for el in run.dom.snapshot())
    if not filled:
        raise RuntimeError("verification failed: recipient field does not hold the address")
    run.log("verify", {"check": "recipient_filled", "passed": True},
            row_html='<span class="ok">verify</span> · recipient set')
    run.hud("set", "acting"); run.hud("step", 1, "done"); run.hud("step", 2, "active")
    run.pause(1.0); run.still("03-recipient")

    ref = find_ref(run.dom.snapshot(), roles=("button",), name_contains="Create share link")
    action = Action(kind="click", text="create share link", target=str(ref))
    risk, decision = classify_logged(run, action, label="create link")
    if decision is not GateDecision.ALLOW:
        raise RuntimeError(f"create link expected ALLOW, got {decision}")
    run.hud("point", 'button[data-action="create-link"]', "Create link"); run.pause(0.9)
    outcome = run.device.act(action)
    if outcome.status != "executed":
        raise RuntimeError(f"create link did not execute: {outcome.status} {outcome.reason}")
    run.log("action", {"kind": "click", "target": str(ref), "status": outcome.status,
                       "risk": risk.value, "decision": decision.value},
            row_html='<b>click</b> · <span class="ok">executed</span>')
    run.hud("pointOff"); run.pause(0.9)
    if not has_element(run.dom, ("status",), "Link created for finance@example.com"):
        raise RuntimeError("verification failed: link-created status not present")
    run.log("verify", {"check": "link_created", "passed": True},
            row_html='<span class="ok">verify</span> · link created')
    run.hud("step", 2, "done"); run.hud("set", "done")
    run.hud("verify", "Verified — share link created for finance@example.com")
    run.pause(1.8); run.still("04-link-created")
    run.show_receipt(); run.pause(2.2); run.still("05-receipt")
    run.hud("done"); run.pause(0.6)
    return {}


SCENARIOS = {"mail": scenario_mail, "chat": scenario_chat, "signet": scenario_signet}


# -- orchestration ----------------------------------------------------------

def run_one(name: str, *, base_url: str, args, chrome: str) -> dict:
    out_dir = Path(args.runs_dir) / name
    stills_dir = out_dir / "stills"
    out_dir.mkdir(parents=True, exist_ok=True)
    if stills_dir.exists():
        shutil.rmtree(stills_dir)
    stills_dir.mkdir(parents=True)
    receipt_path = out_dir / "receipts.jsonl"
    if receipt_path.exists():
        receipt_path.unlink()
    workflow_path = out_dir / "workflow.json"
    if workflow_path.exists():
        workflow_path.unlink()
    recording_path = out_dir / "recording.mp4"
    if recording_path.exists():
        recording_path.unlink()

    page = PAGES[name]
    page_url = f"{base_url}/{page}"
    port = free_port()
    profile_dir = Path(tempfile.mkdtemp(prefix=f"savvy-mock-{name}-"))
    frames_dir = Path(tempfile.mkdtemp(prefix=f"savvy-mock-frames-{name}-"))
    log_path = out_dir / "chrome.log"
    proc: subprocess.Popen | None = None
    recorder: ScreencastRecorder | None = None
    cdp: CdpTransport | None = None
    vw, vh = getattr(args, "width", VIEWPORT[0]), getattr(args, "height", VIEWPORT[1])
    summary: dict = {"scenario": name, "fixture_page": page, "page_url": page_url,
                     "viewport": {"width": vw, "height": vh},
                     "headless": not args.headed, "stills": [], "recording": None,
                     "receipts": None, "device_log": []}
    try:
        cmd = chrome_args(chrome, page_url, port, profile_dir, vw, vh, args.headed)
        with log_path.open("wb") as log_file:
            proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT)
        cdp = CdpTransport(port=port, target_url=page, timeout=20.0)
        # wait for the devtools endpoint and the page
        deadline = time.monotonic() + 25.0
        while True:
            try:
                cdp.discover()
                break
            except CdpError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        wait_for_page(cdp)
        cdp.send_cdp("Emulation.setDeviceMetricsOverride", {
            "width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False,
        })
        cdp.send_cdp("Emulation.setScrollbarsHidden", {"hidden": True})
        # warm-up so first screencast frames include the settled page
        time.sleep(0.25)

        take_t0 = time.monotonic()
        if not args.no_record:
            try:
                recorder = ScreencastRecorder(cdp.ws_url or cdp.discover(), frames_dir, vw, vh)
                take_t0 = time.monotonic()
                recorder.start()
                time.sleep(0.25)
            except Exception as exc:
                summary["recording_error"] = f"start failed: {exc}"
                recorder = None

        receipts = ReceiptLog(receipt_path)
        dom = DomDriver(cdp)
        device_log: list[str] = []
        device = BrowserDevice(dom, log=device_log, mode=ActuationMode.DRIVE)
        run = Run(name, cdp, dom, device, receipts, receipt_path, stills_dir,
                  beat=args.beat, take_stills=not args.no_stills, t0=take_t0)
        extra = SCENARIOS[name](run, page_url, out_dir, args)
        run.log("session.stop", {"state": "done"})
        ok, message = verify(receipt_path)
        if not ok:
            raise RuntimeError(f"final receipt verify failed: {message}")
        records = sum(1 for line in receipt_path.read_text(encoding="utf-8").splitlines() if line.strip())
        summary.update(extra)
        try:
            receipt_rel = str(receipt_path.resolve().relative_to(ROOT)).replace("\\", "/")
        except ValueError:
            receipt_rel = str(receipt_path)
        summary["receipts"] = {
            "path": receipt_rel,
            "records": records, "chain_ok": ok, "message": message,
            "last_hash": run.last_hash,
        }
        summary["stills"] = run.stills
        summary["device_log"] = device_log
        summary["workflow"] = extra.get("workflow")
        summary["replay"] = extra.get("replay")
    finally:
        if recorder is not None:
            frames = recorder.stop()
            if recorder.error:
                summary["recording_error"] = recorder.error
            if not args.no_record:
                summary["recording"] = encode_screencast(frames, recording_path, fps=args.fps)
                if not summary["recording"].get("ok"):
                    summary["recording"]["path"] = None
                    if recording_path.exists():
                        recording_path.unlink()
            shutil.rmtree(frames_dir, ignore_errors=True)
        if cdp is not None:
            try:
                cdp.close()
            except Exception:
                pass
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True, timeout=10)
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)
        try:
            log_path.unlink()  # transcript already captured; keep runs/ free of browser logs
        except OSError:
            pass
        summary_path = out_dir / "summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live Savvy runs on the synthetic mockup apps.")
    ap.add_argument("--scenario", choices=["all", *SCENARIOS], default="all")
    ap.add_argument("--runs-dir", default=str(RUNS_DIR))
    ap.add_argument("--beat", type=float, default=0.6, help="extra pause in seconds between beats")
    ap.add_argument("--fps", type=int, default=30, help="output recording fps")
    ap.add_argument("--width", type=int, default=VIEWPORT[0], help="capture viewport width")
    ap.add_argument("--height", type=int, default=VIEWPORT[1], help="capture viewport height")
    ap.add_argument("--no-record", action="store_true", help="skip the screencast recording")
    ap.add_argument("--no-stills", action="store_true", help="skip PNG stills")
    ap.add_argument("--headed", action="store_true", help="launch a visible Chrome window")
    ap.add_argument("--chrome", default=None, help="path to chrome.exe")
    args = ap.parse_args(argv)
    args.runs_dir = str(Path(args.runs_dir).resolve())

    chrome = args.chrome or find_chrome()
    server, port = start_server(MOCKUPS)
    base_url = f"http://127.0.0.1:{port}"
    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    failures = 0
    try:
        for name in names:
            print(f"== {name} ==")
            try:
                summary = run_one(name, base_url=base_url, args=args, chrome=chrome)
            except Exception as exc:
                failures += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
                continue
            rec = summary.get("receipts") or {}
            print(f"  receipts: {rec.get('message')} -> {rec.get('path')}")
            if summary.get("replay"):
                rp = summary["replay"]
                print(f"  replay: {rp.get('succeeded')}/{rp.get('steps')} steps, "
                      f"{rp.get('model_calls')} model calls, ok={rp.get('ok')}")
            if summary.get("stills"):
                print(f"  stills: {len(summary['stills'])} -> {Path(args.runs_dir, name, 'stills')}")
            recording = summary.get("recording")
            if recording:
                if recording.get("ok"):
                    print(f"  recording: {recording.get('frames')} frames, "
                          f"{recording.get('duration_s', recording.get('estimate_s'))}s, "
                          f"{recording.get('width')}x{recording.get('height')} @ {recording.get('fps')} -> "
                          f"{recording.get('path')}")
                else:
                    print(f"  recording: none ({recording.get('reason')})")
            elif summary.get("recording_error"):
                print(f"  recording: none ({summary.get('recording_error')})")
    finally:
        server.shutdown()
        server.server_close()
    print("OK" if failures == 0 else f"FAILED {failures} scenario(s)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
