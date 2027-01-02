"""Onboarding: `savvy doctor` environment checks and `savvy demo` offline proof.

Stdlib-only, no network, no device, no model. `doctor` checks the environment and can
create the local Savvy home (`--fix`); `demo` runs a small deterministic gate ->
hash-chained receipts -> offline replay pass so a fresh install has something to run.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path

from .config import SavvyConfig, redacted_repr
from .gate import Action, GateDecision, Risk, classify
from .receipts import ReceiptLog, compile_workflow, verify
from .replay import ReplayEngine

PASS = "pass"
WARN = "warn"
FAIL = "fail"

_CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
)


def find_chrome() -> str | None:
    """Locate Chrome without launching it (PATH, then well-known install paths)."""
    for name in ("chrome", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _CHROME_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return None


def _default_config() -> dict:
    """The safe default config written by `doctor --fix` (no secrets)."""
    return {"mode": "dry-run", "stt_backend": "faster-whisper", "tts_backend": "phonon-31m-en",
            "decider": "rules"}


def default_home(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = e.get("SAVVY_HOME")
    return Path(raw) if raw else Path.home() / ".savvy"


def _check(name: str, status: str, detail: str, hint: str = "") -> dict:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def _module_available(name: str) -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _gate_selftest() -> tuple[bool, str]:
    blocked = classify(Action(kind="script", text="rm -rf /srv/staging/cache"))
    spend = classify(Action(kind="click", text="pay invoice $10"))
    allowed = classify(Action(kind="script", text="echo hello"))
    ok = (blocked[1] is GateDecision.BLOCK and blocked[0] is Risk.DESTRUCTIVE
          and spend[1] is GateDecision.CONFIRM and spend[0] is Risk.SPEND
          and allowed[1] is GateDecision.ALLOW)
    return ok, f"rm -rf -> {blocked[1].value}, pay -> {spend[1].value}, echo -> {allowed[1].value}"


def _receipt_selftest() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="savvy-doctor-") as tmp:
        path = Path(tmp) / "receipts.jsonl"
        log = ReceiptLog(path)
        log.append("doctor.check", {"passed": True})
        log.append("doctor.check", {"passed": True})
        ok, message = verify(path)
        return ok, message


def apply_fixes(home: Path) -> list[str]:
    """Create the Savvy home and a default config if absent; safe and idempotent."""
    applied: list[str] = []
    home.mkdir(parents=True, exist_ok=True)
    (home / "receipts").mkdir(exist_ok=True)
    config_path = home / "config.json"
    if not config_path.exists():
        config_path.write_text(json.dumps(_default_config(), indent=2) + "\n", encoding="utf-8")
        applied.append(f"wrote {config_path}")
    else:
        applied.append(f"kept existing {config_path}")
    return applied


def run_doctor(*, fix: bool = False, env: dict[str, str] | None = None,
               home: Path | None = None, platform_name: str | None = None) -> dict:
    """Collect environment checks; never raises for a missing optional tool."""
    checks: list[dict] = []
    fixed: list[str] = []
    e = dict(os.environ) if env is None else dict(env)
    plat = platform_name or platform.system()

    # Python
    version = platform.python_version()
    if sys.version_info >= (3, 11):
        checks.append(_check("python", PASS, f"{version} (>= 3.11)"))
    else:
        checks.append(_check("python", FAIL, f"{version} is below 3.11",
                             "install Python 3.11+ (uv python install 3.12)"))

    # Config
    try:
        config = SavvyConfig.from_env(e)
        checks.append(_check("config", PASS, redacted_repr(config)))
    except Exception as exc:
        checks.append(_check("config", FAIL, f"invalid configuration: {exc}",
                             "check SAVVY_MODE / SAVVY_STT_BACKEND / SAVVY_MAX_SESSIONS"))

    # Home (default: SAVVY_HOME or ~/.savvy)
    home_dir = home if home is not None else default_home(e)
    if fix:
        try:
            fixed.extend(apply_fixes(home_dir))
        except OSError as exc:
            checks.append(_check("home", FAIL, f"cannot create {home_dir}: {exc}",
                                 "set SAVVY_HOME to a writable directory"))
        else:
            checks.append(_check("home", PASS, f"{home_dir} (created/writable)"))
    else:
        if home_dir.is_dir():
            probe = home_dir / ".doctor-write-test"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
                checks.append(_check("home", PASS, f"{home_dir} (writable)"))
            except OSError as exc:
                checks.append(_check("home", FAIL, f"{home_dir} is not writable: {exc}",
                                     "run `savvy doctor --fix` or set SAVVY_HOME"))
        else:
            checks.append(_check("home", WARN, f"{home_dir} does not exist yet",
                                 "run `savvy doctor --fix` to create it (optional)"))

    # Gate
    try:
        ok, detail = _gate_selftest()
    except Exception as exc:
        ok, detail = False, f"gate self-test raised {type(exc).__name__}: {exc}"
    checks.append(_check("gate", PASS if ok else FAIL, detail,
                         "" if ok else "reinstall the package: the safety gate failed its self-test"))

    # Receipts
    try:
        ok, detail = _receipt_selftest()
    except Exception as exc:
        ok, detail = False, f"receipt self-test raised {type(exc).__name__}: {exc}"
    checks.append(_check("receipts", PASS if ok else FAIL, detail,
                         "" if ok else "check write access to the temp directory"))

    # Chrome (optional, for browser device / `savvy demo` mock runs)
    chrome = find_chrome()
    if chrome:
        checks.append(_check("chrome", PASS, chrome))
    else:
        checks.append(_check("chrome", WARN, "Chrome not found on PATH or in a standard location",
                             "install Chrome to drive browser apps (optional)"))

    # ffmpeg (optional, for demo capture)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        checks.append(_check("ffmpeg", PASS, ffmpeg))
    else:
        checks.append(_check("ffmpeg", WARN, "ffmpeg not found on PATH",
                             "optional: needed only to record demo footage"))

    # Windows desktop driver prerequisites
    if plat.lower().startswith("win"):
        shell = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
        if shell:
            checks.append(_check("windows-uia", PASS, f"PowerShell available: {shell}"))
        else:
            checks.append(_check("windows-uia", WARN, "no PowerShell/pwsh on PATH",
                                 "needed for the UIA desktop driver"))
    else:
        checks.append(_check("windows-uia", PASS, f"not applicable on {plat}"))

    # Optional local voice packages
    missing = [m for m in ("faster_whisper", "sherpa_onnx") if not _module_available(m)]
    if not missing:
        checks.append(_check("voice-local", PASS, "faster-whisper and sherpa-onnx importable"))
    else:
        checks.append(_check("voice-local", WARN, f"optional packages not installed: {', '.join(missing)}",
                             'install with: pip install "dirgha-savvy[voice-local]" / sherpa-onnx'))

    # TinyASR on-device STT (optional; env paths only, no Python package)
    tinyasr_env = ("SAVVY_TINYASR_LIB", "SAVVY_TINYASR_MODEL", "SAVVY_TINYASR_VAD")
    tinyasr = {name: (e.get(name) or "").strip() for name in tinyasr_env}
    if all(tinyasr.values()) and all(Path(value).is_file() for value in tinyasr.values()):
        checks.append(_check("voice-tinyasr", PASS,
                             f"library and models present ({Path(tinyasr['SAVVY_TINYASR_MODEL']).name})"))
    elif any(tinyasr.values()):
        absent = [name for name, value in tinyasr.items() if not value or not Path(value).is_file()]
        checks.append(_check("voice-tinyasr", WARN,
                             f"partially configured (set/missing: {', '.join(absent)})",
                             "see `savvy voice doctor` for the TinyASR build and model steps"))
    else:
        checks.append(_check("voice-tinyasr", WARN, "not configured (optional on-device STT)",
                             "set SAVVY_TINYASR_LIB, SAVVY_TINYASR_MODEL and SAVVY_TINYASR_VAD; "
                             "see `savvy voice doctor`"))

    counts = {PASS: 0, WARN: 0, FAIL: 0}
    for check in checks:
        counts[check["status"]] += 1
    return {"checks": checks, "summary": counts, "fixed": fixed, "home": str(home_dir),
            "ok": counts[FAIL] == 0}


def format_doctor(result: dict) -> str:
    lines = ["Savvy doctor"]
    marks = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL"}
    for check in result["checks"]:
        lines.append(f"[{marks[check['status']]:4}] {check['name']:<11} {check['detail']}")
        if check.get("hint") and check["status"] != PASS:
            lines.append(f"       hint: {check['hint']}")
    for note in result.get("fixed", []):
        lines.append(f"[fixed] {note}")
    s = result["summary"]
    lines.append(f"Summary: {s[PASS]} passed, {s[WARN]} warning(s), {s[FAIL]} failed"
                 + (" - environment ready" if result["ok"] else " - fix the failures above"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# `savvy demo`: offline, deterministic gate -> receipts -> replay pass
# ---------------------------------------------------------------------------

class _DemoExecutor:
    """In-memory executor for replay: never touches a device, returns a receiptable line."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def run(self, command: str) -> str:
        self.commands.append(command)
        return f"offline replay ok: {command}"


_DEMO_PLAN = (
    # label, Action, needs_approval, expected decision
    ("open Halcyon invoice", Action(kind="click", text="open Halcyon invoice", target="12"),
     False, GateDecision.ALLOW),
    ("schedule payment", Action(kind="click", text="pay Halcyon invoice $4,820", target="18"),
     True, GateDecision.CONFIRM),
    ("rm -rf cleanup", Action(kind="script", text="rm -rf /srv/staging/cache", target=""),
     False, GateDecision.BLOCK),
)


def run_demo(out_dir: Path | None = None, *, verbose: bool = True) -> dict:
    """Offline demo: classify 3 actions, receipt them, replay 2 verified steps.

    No device, no network, no model. Returns a summary; raises RuntimeError if any
    self-check fails (fail closed).
    """
    if out_dir is None:
        out_dir = Path(tempfile.mkdtemp(prefix="savvy-demo-"))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    receipt_path = out / "receipts.jsonl"
    if receipt_path.exists():
        receipt_path.unlink()
    log = ReceiptLog(receipt_path)
    lines: list[str] = []

    def say(text: str) -> None:
        lines.append(text)
        if verbose:
            print(text)

    say(f"Savvy demo - offline (no device, no network, no model) -> {receipt_path}")
    log.append("session.start", {"scenario": "offline-demo", "mode": "dry-run"})
    say("intent: schedule the Halcyon invoice reminder")

    verified_events: list[dict] = []
    for label, action, needs_approval, expected in _DEMO_PLAN:
        risk, decision, reason = classify(action)
        if decision is not expected:
            raise RuntimeError(f"gate self-check {label!r}: expected {expected.value}, got {decision.value}")
        log.append("gate", {"kind": action.kind, "risk": risk.value,
                            "decision": decision.value, "reason": reason})
        say(f"gate   {decision.value:<7} {action.kind:<6} {label:<22} ({risk.value}) - {reason}")
        if decision is GateDecision.BLOCK:
            log.append("action", {"kind": action.kind, "status": "blocked",
                                  "risk": risk.value, "decision": decision.value})
            say(f"act    blocked {label} (nothing dispatched)")
            continue
        if decision is GateDecision.CONFIRM and needs_approval:
            log.append("action", {"kind": action.kind, "status": "needs_approval",
                                  "risk": risk.value, "decision": decision.value})
            say("gate   human approval: granted (demo)")
        log.append("action", {"kind": action.kind, "target": action.target,
                              "status": "executed", "risk": risk.value,
                              "decision": decision.value})
        log.append("verify", {"check": label, "passed": True})
        verified_events.append({"kind": action.kind, "text": "", "target": label,
                                "executed": True, "verified": True,
                                "approved": bool(decision is GateDecision.CONFIRM)})
        say(f"verify {label}: passed")

    workflow = compile_workflow(verified_events)
    say(f"workflow {len(workflow['steps'])} kept, {workflow['dropped_unverified']} dropped")
    executor = _DemoExecutor()
    engine = ReplayEngine(executor, log, max_steps=10)
    result = engine.replay(workflow)
    if not result.ok:
        raise RuntimeError(f"offline replay failed: {result.detail}")
    say(f"replay {result.succeeded}/{result.steps} steps verified, "
        f"{result.model_calls} model calls")
    ok, message = verify(receipt_path)
    if not ok:
        raise RuntimeError(f"receipt chain does not verify: {message}")
    records = sum(1 for line in receipt_path.read_text(encoding="utf-8").splitlines() if line.strip())
    say(f"receipts {message} -> {receipt_path}")
    say(f"PASS: chain ok ({records} records) | replay {result.succeeded}/{result.steps} | "
        f"{result.model_calls} model calls")
    return {"receipt_path": str(receipt_path), "records": records, "chain_ok": True,
            "message": message, "replay": {"ok": result.ok, "steps": result.steps,
                                           "succeeded": result.succeeded,
                                           "model_calls": result.model_calls},
            "lines": lines}
