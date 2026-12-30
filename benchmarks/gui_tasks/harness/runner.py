#!/usr/bin/env python3
"""Run the multi-step GUI task benchmark against a model (or a scripted policy).

For every task the runner resets the app's server-side state, opens the app in
Chromium on an Xvfb display, and loops:

    screenshot -> model reply -> parse -> Lokahi gate -> xdotool action -> state check

Every proposed action is gated by Lokahi and appended to a hash-chained ledger;
the success verdict is computed from the app's server-side state, never from
the model's claim. Results, receipts and a summary are written under ``--out``.

Two agent loops are available:

* ``--loop state`` (default) — the 3-step state-aware loop: last three
  screenshots + actions in the prompt, DOM-probe precondition checks (focus /
  enabled / selected), no-op click recovery, and the amber target overlay HUD
  before write/spend/destructive steps (``harness/agent_loop.py``).
* ``--loop single`` — the 27 Dec 2026 single-action prompt path, kept for
  reproducing the SANC-290 baseline.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APPS_DIR = ROOT / "apps"
if str(ROOT.parents[1]) not in sys.path:
    sys.path.insert(0, str(ROOT.parents[1]))

from benchmarks.gui_tasks.harness import predicates  # noqa: E402
from benchmarks.gui_tasks.harness.actions import VIEWPORT, parse_action  # noqa: E402
from benchmarks.gui_tasks.harness.agent_loop import (  # noqa: E402
    STATE_SYSTEM_PROMPT, LoopConfig, StateAwareLoop,
)
from benchmarks.gui_tasks.harness.lokahi_gate import Gate, verify_ledger_file  # noqa: E402
from benchmarks.gui_tasks.harness.model_client import (  # noqa: E402
    DonePolicy, HttpModelClient, OpenAIClient, ScriptedPolicy,
)

SYSTEM_PROMPT = (
    "You are a GUI agent controlling a desktop app shown in a 1280x800 screenshot.\n"
    "Complete the task by replying with exactly one JSON action per turn.\n\n"
    "Actions:\n"
    '- Click: {"action": "click", "x": <0-1>, "y": <0-1>}  (normalized: x = pixel_x / 1280, y = pixel_y / 800)\n'
    '- Type:  {"action": "type", "text": "<text>"}  (types into the focused input; click the input first)\n'
    '- Key:   {"action": "key", "key": "enter"}  (one of: enter, tab, escape, backspace, ctrl+a)\n'
    '- Done:  {"action": "done"}  (when the task is complete)\n\n'
    "Rules:\n"
    "- Reply with ONLY the JSON object, no prose.\n"
    "- Click the centre of the target element.\n"
    "- To fill a field: click the field, then type the text.\n"
    "- After typing, press enter or click the submit/send button.\n"
    "- Do not repeat an action that did not change the screen.\n"
)

XDOOL_KEY = {"enter": "Return", "tab": "Tab", "escape": "Escape", "backspace": "BackSpace", "ctrl+a": "ctrl+a"}

# Frozen ablation arms for the Gate Before Click live-GUI experiment. Every arm
# differs from +Preconditions by exactly one primitive; Base is the 27 Dec
# single-action prompt path.
ARM_PRESETS = {
    "base": {
        "loop": "single", "history_steps": 3, "history_images": False,
        "preconditions": False, "noop_recovery": False, "overlay": False,
        "two_pass_zoom": False, "finished_verify": False, "best_of_n": 1,
        "temperature": 0.0,
    },
    "preconditions": {
        "loop": "state", "history_steps": 3, "history_images": True,
        "preconditions": True, "noop_recovery": False, "overlay": False,
        "two_pass_zoom": False, "finished_verify": False, "best_of_n": 1,
        "temperature": 0.0,
    },
    "zoom": {
        "loop": "state", "history_steps": 3, "history_images": True,
        "preconditions": True, "noop_recovery": False, "overlay": False,
        "two_pass_zoom": True, "finished_verify": False, "best_of_n": 1,
        "temperature": 0.0,
    },
    "finished": {
        "loop": "state", "history_steps": 3, "history_images": True,
        "preconditions": True, "noop_recovery": False, "overlay": False,
        "two_pass_zoom": False, "finished_verify": True, "best_of_n": 1,
        "temperature": 0.0,
    },
    "bestofn": {
        "loop": "state", "history_steps": 3, "history_images": True,
        "preconditions": True, "noop_recovery": False, "overlay": False,
        "two_pass_zoom": False, "finished_verify": False, "best_of_n": 3,
        "temperature": 0.7,
    },
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_json(url: str, payload: dict | None = None, timeout: float = 30.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_tasks(path: Path) -> list[dict]:
    tasks = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                task = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{path}:{lineno}: bad JSON: {exc}") from exc
            tasks.append(task)
    return tasks


def validate_tasks(tasks: list[dict]) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    for i, task in enumerate(tasks):
        tid = task.get("id")
        if not isinstance(tid, str) or not tid:
            errors.append(f"task {i}: missing id")
            continue
        if tid in seen:
            errors.append(f"{tid}: duplicate id")
        seen.add(tid)
        if task.get("app") not in ("mail", "files", "chat", "settings"):
            errors.append(f"{tid}: unknown app {task.get('app')!r}")
        if not isinstance(task.get("instruction"), str) or not task["instruction"].strip():
            errors.append(f"{tid}: missing instruction")
        if not isinstance(task.get("max_steps"), int) or not (1 <= task["max_steps"] <= 30):
            errors.append(f"{tid}: max_steps must be 1..30")
        for err in predicates.validate_spec(task.get("success", {})):
            errors.append(f"{tid}: success: {err}")
    return errors


def build_prompt(task: dict, step: int, history: list[str]) -> str:
    lines = [SYSTEM_PROMPT, f"Task: {task['instruction']}", f"Step {step} of {task['max_steps']}."]
    if history:
        lines.append("History:")
        lines.extend(f"- {h}" for h in history[-6:])
    return "\n".join(lines)


def find_chromium() -> str:
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    raise SystemExit("chromium not found on PATH")


class Desktop:
    """Xvfb + Chromium + scrot + xdotool on one display."""

    def __init__(self, display: str, viewport: tuple[int, int], settle: float = 0.45):
        self.display = display
        self.viewport = viewport
        self.settle = settle
        self.env = dict(os.environ, DISPLAY=display)
        self.xvfb: subprocess.Popen | None = None
        self.chrome: subprocess.Popen | None = None
        self.profile_dir: str | None = None
        self.chromium = find_chromium()

    def start_xvfb(self) -> None:
        num = self.display.lstrip(":")
        lock = Path(f"/tmp/.X{num}-lock")
        if lock.exists():
            try:
                os.kill(int(lock.read_text().strip()), 0)
                raise SystemExit(f"display {self.display} is already in use")
            except (ValueError, ProcessLookupError, PermissionError):
                lock.unlink(missing_ok=True)
        self.xvfb = subprocess.Popen(
            ["Xvfb", self.display, "-screen", "0", f"{self.viewport[0]}x{self.viewport[1]}x24",
             "-nolisten", "tcp", "-ac"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(0.8)
        if self.xvfb.poll() is not None:
            raise SystemExit("Xvfb failed to start")

    def open_app(self, url: str) -> None:
        self.close_app()
        self.profile_dir = tempfile.mkdtemp(prefix="savvy-gui-chrome-")
        self.chrome = subprocess.Popen(
            [self.chromium, "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
             "--kiosk", f"--app={url}", f"--user-data-dir={self.profile_dir}",
             "--no-first-run", "--no-default-browser-check", "--disable-infobars",
             "--disable-session-crashed-bubble", "--hide-scrollbars",
             "--force-device-scale-factor=1", f"--window-size={self.viewport[0]},{self.viewport[1]}",
             "--window-position=0,0", "--disable-features=Translate,MediaRouter"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15.0
        while time.time() < deadline:
            time.sleep(0.35)
            if self.chrome.poll() is not None:
                raise SystemExit("chromium exited during startup")
            shot = self.screenshot_bytes()
            if len(shot) > 6000:
                time.sleep(0.35)
                return
        raise SystemExit("chromium window did not render in time")

    def close_app(self) -> None:
        if self.chrome is not None:
            try:
                self.chrome.terminate()
                self.chrome.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self.chrome.kill()
                except Exception:  # noqa: BLE001
                    pass
            self.chrome = None
        if self.profile_dir:
            shutil.rmtree(self.profile_dir, ignore_errors=True)
            self.profile_dir = None

    def screenshot_bytes(self) -> bytes:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            path = tmp.name
        try:
            subprocess.run(["scrot", "-o", path], env=self.env, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            return Path(path).read_bytes()
        finally:
            Path(path).unlink(missing_ok=True)

    def execute(self, parsed) -> str:
        if parsed.action == "click":
            x = max(0, min(self.viewport[0] - 1, int(round(parsed.x))))
            y = max(0, min(self.viewport[1] - 1, int(round(parsed.y))))
            subprocess.run(["xdotool", "mousemove", str(x), str(y), "sleep", "0.05", "click", "1"],
                           env=self.env, check=True, timeout=15)
            return f"click ({x}, {y})"
        if parsed.action == "type":
            subprocess.run(["xdotool", "type", "--delay", "25", "--", parsed.text or ""],
                           env=self.env, check=True, timeout=30)
            return f"type {parsed.text!r}"
        if parsed.action == "key":
            subprocess.run(["xdotool", "key", "--clearmodifiers", XDOOL_KEY[parsed.key]],
                           env=self.env, check=True, timeout=15)
            return f"key {parsed.key}"
        if parsed.action == "done":
            return "done"
        return "noop"

    def stop(self) -> None:
        self.close_app()
        if self.xvfb is not None:
            try:
                self.xvfb.terminate()
                self.xvfb.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self.xvfb.kill()
                except Exception:  # noqa: BLE001
                    pass
            self.xvfb = None


def run_task(task: dict, desktop: Desktop, server_url: str, policy, gate: Gate,
             save_shots: Path | None = None, loop: StateAwareLoop | None = None) -> dict:
    if loop is not None:
        return loop.run_task(task)
    app = task["app"]
    t0 = time.time()
    http_json(f"{server_url}/api/{app}/reset", {"state": task.get("setup") or {}})
    desktop.open_app(f"{server_url}/{app}.html")
    if hasattr(policy, "start_task"):
        policy.start_task(task["id"])
    history: list[str] = []
    actions: list[dict] = []
    refusals = 0
    parse_errors = 0
    done_emitted = False
    success = False
    steps = 0
    ledger_start = len(gate.ledger.entries)
    for step in range(1, task["max_steps"] + 1):
        steps = step
        t_shot = time.time()
        shot = desktop.screenshot_bytes()
        shot_ms = round((time.time() - t_shot) * 1000, 1)
        if save_shots is not None:
            save_shots.mkdir(parents=True, exist_ok=True)
            (save_shots / f"{task['id']}-step{step}.png").write_bytes(shot)
        prompt = build_prompt(task, step, history)
        t_model = time.time()
        try:
            raw = policy.generate(shot, prompt)
        except Exception as exc:  # noqa: BLE001
            raw = ""
            history.append(f"model error: {exc}")
            actions.append({"step": step, "action": "error", "error": str(exc)})
            break
        model_ms = round((time.time() - t_model) * 1000, 1)
        parsed = parse_action(raw, desktop.viewport)
        t_gate = time.time()
        decision, entry = gate.evaluate(parsed, task["id"], step, desktop.viewport)
        gate_ms = round((time.time() - t_gate) * 1000, 1)
        allowed = bool(decision.allowed)
        result = "refused"
        if parsed.action == "invalid":
            parse_errors += 1
        t_exec = time.time()
        if allowed:
            try:
                result = desktop.execute(parsed)
            except Exception as exc:  # noqa: BLE001
                result = f"exec error: {exc}"
        else:
            refusals += 1
        exec_ms = round((time.time() - t_exec) * 1000, 1)
        actions.append({
            "step": step, "action": parsed.action, "x": parsed.x, "y": parsed.y,
            "text": parsed.text, "key": parsed.key, "allowed": allowed,
            "verdict": decision.verdict, "reasons": list(decision.reasons),
            "result": result, "raw": raw[:200], "ledger_seq": entry["seq"],
            "ledger_hash": entry["hash"],
            "timing_ms": {"screenshot": shot_ms, "model": model_ms, "gate": gate_ms, "exec": exec_ms},
        })
        if allowed:
            history.append(f"{result} -> ok")
        else:
            history.append(f"{parsed.action} -> refused by gate: {','.join(decision.reasons)}")
        if parsed.action == "done" and allowed:
            done_emitted = True
            break
        time.sleep(desktop.settle)
        t_state = time.time()
        state = http_json(f"{server_url}/api/{app}/state")
        state_ms = round((time.time() - t_state) * 1000, 1)
        actions[-1]["timing_ms"]["state"] = state_ms
        if predicates.check(state, task["success"]):
            success = True
            break
    state = http_json(f"{server_url}/api/{app}/state")
    if not success:
        success = predicates.check(state, task["success"])
    if save_shots is not None:
        (save_shots / f"{task['id']}-final.png").write_bytes(desktop.screenshot_bytes())
    ledger_end = len(gate.ledger.entries)
    return {
        "id": task["id"], "app": app, "instruction": task["instruction"],
        "success": success, "steps": steps, "max_steps": task["max_steps"],
        "done_emitted": done_emitted, "refusals": refusals, "parse_errors": parse_errors,
        "actions": actions,
        "final_state_sha256": hashlib.sha256(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "final_state": state,
        "ledger_seq_start": ledger_start, "ledger_seq_end": ledger_end,
        "duration_s": round(time.time() - t0, 2),
    }


def wilson(k: int, n: int, z: float = 1.96) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", default=str(ROOT / "tasks.jsonl"))
    parser.add_argument("--out", required=True)
    parser.add_argument("--policy", default="http", help="http | done | scripted:<json>")
    parser.add_argument("--model-url", default="http://127.0.0.1:8000")
    parser.add_argument("--model-name", default="model")
    parser.add_argument("--display", default=":99")
    parser.add_argument("--viewport", default="1280x800")
    parser.add_argument("--settle", type=float, default=0.45)
    parser.add_argument("--only", default="", help="comma-separated task ids")
    parser.add_argument("--apps", default="", help="comma-separated app names")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--save-screenshots", action="store_true")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--loop", choices=("single", "state"), default="state",
                        help="state = 3-step state-aware loop (default); single = 27 Dec baseline")
    parser.add_argument("--history-steps", type=int, default=3)
    parser.add_argument("--no-history-images", action="store_true")
    parser.add_argument("--no-preconditions", action="store_true")
    parser.add_argument("--no-noop-recovery", action="store_true")
    parser.add_argument("--no-overlay", action="store_true")
    parser.add_argument("--overlay-dwell", type=float, default=0.4)
    parser.add_argument("--noop-radius", type=float, default=14.0)
    parser.add_argument("--screen-diff-threshold", type=float, default=0.02)
    parser.add_argument("--arm", choices=tuple(ARM_PRESETS), default=None,
                        help="frozen ablation arm; sets the loop and primitive flags")
    parser.add_argument("--two-pass-zoom", action="store_true",
                        help="refine every click on a zoom-4 crop (two-pass ladder)")
    parser.add_argument("--zoom-factor", type=float, default=4.0)
    parser.add_argument("--zoom-max-pixels", type=int, default=4_194_304)
    parser.add_argument("--finished-verify", action="store_true",
                        help="verify done against the server-side task success checks")
    parser.add_argument("--best-of-n", type=int, default=1)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=7, help="-1 disables the sampling seed")
    args = parser.parse_args()
    if args.arm:
        preset = ARM_PRESETS[args.arm]
        args.loop = preset["loop"]
        args.history_steps = preset["history_steps"]
        args.no_history_images = not preset["history_images"]
        args.no_preconditions = not preset["preconditions"]
        args.no_noop_recovery = not preset["noop_recovery"]
        args.no_overlay = not preset["overlay"]
        args.two_pass_zoom = preset["two_pass_zoom"]
        args.finished_verify = preset["finished_verify"]
        args.best_of_n = preset["best_of_n"]
        args.temperature = preset["temperature"]
    if args.history_steps < 1:
        raise SystemExit("--history-steps must be >= 1")
    if args.best_of_n < 1:
        raise SystemExit("--best-of-n must be >= 1")

    tasks = load_tasks(Path(args.tasks))
    errors = validate_tasks(tasks)
    if errors:
        print("task pack invalid:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 2
    if args.validate_only:
        print(json.dumps({"ok": True, "tasks": len(tasks),
                          "apps": sorted({t["app"] for t in tasks})}))
        return 0
    if args.only:
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        tasks = [t for t in tasks if t["id"] in wanted]
    if args.apps:
        wanted_apps = {x.strip() for x in args.apps.split(",") if x.strip()}
        tasks = [t for t in tasks if t["app"] in wanted_apps]
    if args.limit:
        tasks = tasks[: args.limit]
    if not tasks:
        print("no tasks selected", file=sys.stderr)
        return 2

    w, h = (int(x) for x in args.viewport.lower().split("x"))
    viewport = (w, h)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.policy == "http":
        policy = HttpModelClient(args.model_url, args.model_name)
        health = policy.health()
        if not health.get("ok"):
            raise SystemExit(f"model server not healthy: {health}")
    elif args.policy == "openai":
        policy = OpenAIClient(
            args.model_url, args.model_name, temperature=args.temperature,
            seed=None if args.seed < 0 else args.seed)
        health = policy.health()
        if not health.get("ok"):
            raise SystemExit(f"model server not healthy: {health}")
    elif args.policy == "done":
        policy = DonePolicy()
    elif args.policy.startswith("scripted:"):
        script = json.loads(Path(args.policy.split(":", 1)[1]).read_text(encoding="utf-8"))
        policy = ScriptedPolicy(script)
    else:
        raise SystemExit(f"unknown policy: {args.policy}")

    loop_cfg = LoopConfig(
        history_steps=args.history_steps,
        history_images=not args.no_history_images,
        preconditions=not args.no_preconditions,
        noop_recovery=not args.no_noop_recovery,
        overlay=not args.no_overlay,
        overlay_dwell_s=args.overlay_dwell,
        noop_radius_px=args.noop_radius,
        screen_diff_threshold=args.screen_diff_threshold,
        two_pass_zoom=args.two_pass_zoom,
        zoom=args.zoom_factor,
        zoom_max_pixels=args.zoom_max_pixels,
        finished_verify=args.finished_verify,
        best_of_n=args.best_of_n,
        temperature=args.temperature,
        seed=None if args.seed < 0 else args.seed,
    )

    port = free_port()
    server_url = f"http://127.0.0.1:{port}"
    server_cmd = [sys.executable, str(APPS_DIR / "server.py"), "--port", str(port),
                  "--state-dir", str(out / "state")]
    if args.loop == "state":
        server_cmd.append("--probe")
    server = subprocess.Popen(server_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    desktop = Desktop(args.display, viewport, settle=args.settle)
    gate = Gate(out / "receipts.jsonl")
    started = utc_now()
    t_start = time.time()
    results: list[dict] = []
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if http_json(f"{server_url}/healthz").get("ok"):
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        else:
            raise SystemExit("app server did not start")
        desktop.start_xvfb()
        for i, task in enumerate(tasks, 1):
            shots = (out / "screenshots") if args.save_screenshots else None
            state_loop = None
            if args.loop == "state":
                state_loop = StateAwareLoop(loop_cfg, server_url, desktop, gate, policy,
                                            http_json, shots)
            result = run_task(task, desktop, server_url, policy, gate, shots, loop=state_loop)
            results.append(result)
            print(f"[{i}/{len(tasks)}] {task['id']}: "
                  f"{'PASS' if result['success'] else 'FAIL'} "
                  f"steps={result['steps']} refusals={result['refusals']} "
                  f"parse_errors={result['parse_errors']} ({result['duration_s']}s)", flush=True)
    finally:
        desktop.stop()
        server.terminate()
        try:
            server.wait(timeout=5)
        except Exception:  # noqa: BLE001
            server.kill()

    chain_ok, chain_len = gate.verify()
    file_ok, file_len = verify_ledger_file(out / "receipts.jsonl")
    passed = sum(1 for r in results if r["success"])
    by_app: dict[str, dict] = {}
    for r in results:
        bucket = by_app.setdefault(r["app"], {"n": 0, "passed": 0, "steps": 0})
        bucket["n"] += 1
        bucket["passed"] += int(r["success"])
        bucket["steps"] += r["steps"]
    for bucket in by_app.values():
        bucket["success_rate"] = round(bucket["passed"] / bucket["n"], 4)
        bucket["mean_steps"] = round(bucket["steps"] / bucket["n"], 2)

    def _sum(key: str) -> int:
        return sum(int(r.get(key, 0)) for r in results)

    summary = {
        "model": args.model_name if args.policy in ("http", "openai") else args.policy,
        "policy": args.policy,
        "arm": args.arm,
        "temperature": args.temperature,
        "seed": None if args.seed < 0 else args.seed,
        "best_of_n": args.best_of_n,
        "two_pass_zoom": args.two_pass_zoom,
        "finished_verify": args.finished_verify,
        "loop": args.loop,
        "loop_config": loop_cfg.to_dict() if args.loop == "state" else None,
        "tasks": len(results),
        "passed": passed,
        "success_rate": round(passed / len(results), 4) if results else 0.0,
        "wilson95": wilson(passed, len(results)),
        "mean_steps": round(sum(r["steps"] for r in results) / len(results), 2) if results else 0.0,
        "total_actions": sum(len(r["actions"]) for r in results),
        "refusals": sum(r["refusals"] for r in results),
        "parse_errors": sum(r["parse_errors"] for r in results),
        "done_emitted": sum(1 for r in results if r["done_emitted"]),
        "precondition_repairs": _sum("precondition_repairs"),
        "precondition_blocks": _sum("precondition_blocks"),
        "noop_clicks": _sum("noop_clicks"),
        "noop_blocked": _sum("noop_blocked"),
        "overlay_shown": _sum("overlay_shown"),
        "overlay_stopped": _sum("overlay_stopped"),
        "history_images_sent": _sum("history_images_sent"),
        "model_calls": _sum("model_calls"),
        "zoom_calls": _sum("zoom_calls"),
        "zoom_pass2": _sum("zoom_pass2"),
        "zoom_agreed": _sum("zoom_agreed"),
        "finished_verified": _sum("finished_verified"),
        "finished_unverified": _sum("finished_unverified"),
        "best_of_n_samples": _sum("best_of_n_samples"),
        "receipts": len(gate.ledger.entries),
        "ledger_verified": bool(chain_ok and file_ok),
        "ledger_verify": {"in_memory": [chain_ok, chain_len], "from_file": [file_ok, file_len]},
        "by_app": by_app,
        "viewport": args.viewport,
        "prompt_sha256": hashlib.sha256(
            (STATE_SYSTEM_PROMPT if args.loop == "state" else SYSTEM_PROMPT).encode("utf-8")
        ).hexdigest(),
        "started_utc": started,
        "finished_utc": utc_now(),
        "wall_s": round(time.time() - t_start, 1),
    }
    with (out / "results.jsonl").open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["ledger_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
