"""Interactive ``savvy voice run`` session: scripted dry run or live duplex.

Drives the real ``DuplexShell``, ``SpokenApprover``, policy gate ``classify()``
and hash-chained receipt log from the CLI. Dry run is the default: it sends no
audio and executes nothing, but every turn still crosses the real gate,
confirmation prompt and receipt chain. ``--live`` requires a configured,
reachable realtime provider, a local STT backend and microphone capture, else
it fails closed with ``SessionError(code="voice_backend_unavailable")``.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .gate import Action, GateDecision, classify
from .grammar import parse_line
from .overlay import LOOPBACK_HOST, OverlayHud, OverlayServer
from .receipts import ReceiptLog, verify
from .voice_confirm import SpokenApprover
from .voice_duplex import DuplexShell

MAX_SLEEP_S = 10.0
REPLY_WINDOW_S = 2.5
_LIVE_HINT = (
    "install a local STT backend (faster-whisper, sherpa-onnx, or set "
    "SAVVY_TINYASR_LIB/_MODEL/_VAD or SAVVY_WHISPER_CPP_BIN/_MODEL), install "
    "microphone capture (pip install sounddevice), and configure a realtime "
    "backend (OPENAI_API_KEY or a local hf-s2s server on "
    "ws://127.0.0.1:8765/v1/realtime); `savvy voice doctor` shows readiness; "
    "omit --live for the scripted dry-run session"
)
_LIVE_INSTRUCTIONS = (
    "You are Savvy's voice assistant. Reply with one short line that starts with "
    "a planner verb (inspect, click, type, wait, say) when an action is needed."
)
_VERDICT = {GateDecision.ALLOW: "ALLOW", GateDecision.CONFIRM: "REQUIRE_APPROVAL",
            GateDecision.BLOCK: "DENY"}
_RUN_PREFIXES = ("run", "shell", "exec")


class SessionError(RuntimeError):
    """User-facing ``savvy voice run`` error with a stable machine code."""

    def __init__(self, message: str, code: str = "session_error") -> None:
        super().__init__(message)
        self.code = code


def _utterance(entry: Mapping[str, Any]) -> str:
    return " ".join(str(entry.get("text") or entry.get("intent") or "").split())


def _barge_word(entry: Mapping[str, Any]) -> str:
    return str(entry.get("barge") or entry.get("interrupt") or "").strip()


def _label(action: Action) -> str:
    text = (action.text or action.target or "").strip().replace("\n", " ")
    return f"{action.kind} {text}".strip()[:80]


def _action_hash(action: Action) -> str:
    blob = json.dumps([action.kind, action.text, action.target], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_entries(lines: Iterable[str]) -> list[dict[str, Any]]:
    """Parse script/stdin lines: JSON objects or plain spoken lines."""
    entries: list[dict[str, Any]] = []
    for number, raw in enumerate(lines, 1):
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        entry: dict[str, Any] = {"text": line}
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SessionError(
                    f"script line {number}: invalid JSON ({exc.msg})", "invalid_script"
                ) from None
            if not isinstance(parsed, dict):
                raise SessionError(
                    f"script line {number}: expected a JSON object", "invalid_script")
            entry = parsed
        if "sleep" in entry:
            try:
                seconds = float(entry["sleep"])
            except (TypeError, ValueError):
                raise SessionError(
                    f"script line {number}: sleep must be seconds", "invalid_script") from None
            if not 0 <= seconds <= MAX_SLEEP_S:
                raise SessionError(
                    f"script line {number}: sleep must be 0..{MAX_SLEEP_S:g}s",
                    "invalid_script")
            entries.append({"sleep": seconds})
        elif _utterance(entry) or _barge_word(entry) or isinstance(entry.get("action"), dict):
            entries.append(entry)
        else:
            raise SessionError(
                f"script line {number}: entry needs text/intent, barge/interrupt or sleep",
                "invalid_script")
    if not entries:
        raise SessionError("script has no utterances to run", "empty_script")
    return entries


def propose_action(entry: Mapping[str, Any]) -> Action | None:
    """Plan one gate-classifiable Action for a scripted utterance.

    An explicit ``action`` object wins, then an explicit ``kind``; otherwise
    Savvy's grammar parser turns the utterance into an Action and a leading
    ``run``/``shell``/``exec`` verb proposes a ``script`` action.
    """
    explicit = entry.get("action")
    if isinstance(explicit, Mapping) and str(explicit.get("kind") or "").strip():
        return Action(kind=str(explicit["kind"]).strip(),
                      text=str(explicit.get("text") or ""),
                      target=str(explicit.get("target") or ""))
    text = _utterance(entry)
    kind = str(entry.get("kind") or "").strip()
    target = str(entry.get("target") or "")
    if kind:
        return Action(kind=kind, text=text, target=target)
    parsed = parse_line(text)
    if parsed is not None:
        return parsed.to_action()
    first, _, rest = text.partition(" ")
    if first.casefold() in _RUN_PREFIXES and rest.strip():
        return Action(kind="script", text=rest.strip(), target=target)
    return None


class _ScriptedSession:
    """``DuplexSession`` replaying scripted entries and spoken replies."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.pos = 0
        self.entry: dict[str, Any] | None = None
        self.closed = False

    def _next(self) -> dict[str, Any] | None:
        if self.pos >= len(self.entries):
            return None
        self.pos += 1
        return self.entries[self.pos - 1]

    def send_audio(self, frame: bytes) -> None:
        return None

    def send_text(self, text: str) -> None:
        return None

    def listen(self) -> str:
        """Next scripted spoken reply; sleep entries pace the reply first."""
        while True:
            entry = self._next()
            if entry is None:
                raise TimeoutError("no scripted spoken reply")
            if "sleep" in entry:
                time.sleep(entry["sleep"])
                continue
            text = _utterance(entry) or _barge_word(entry)
            if text:
                return text

    def events(self) -> Iterator[dict[str, Any]]:
        while not self.closed:
            entry = self._next()
            if entry is None:
                return
            if "sleep" in entry:
                time.sleep(entry["sleep"])
                continue
            word = _barge_word(entry)
            if word:
                # Playback is underway when the interrupting utterance arrives.
                yield {"type": "audio", "data": b"scripted-playback", "turn": 1}
                yield {"type": "partial", "text": word, "turn": 1}
                yield {"type": "final", "text": word, "turn": 1}
                continue
            self.entry = entry
            yield {"type": "final", "text": _utterance(entry), "turn": 1}

    def close(self) -> None:
        self.closed = True


class _Hooks:
    """Speak/interpret/act/approval callables shared by both run modes."""

    def __init__(self, holder: Any, hud: OverlayHud | None, state: dict[str, Any],
                 listen, dry_run: bool) -> None:
        self.holder, self.hud, self.state, self.listen = holder, hud, state, listen
        self.dry_run = dry_run
        self.dispatches: list[dict[str, Any]] = []
        self.approver = _HudApprover(
            SpokenApprover(speak=self.speak, listen=listen, receipts=state["receipts"]),
            hud, state)

    def speak(self, prompt: str) -> None:
        state, hud = self.state, self.hud
        state["prompts"] = int(state.get("prompts", 0)) + 1
        action = state.get("confirm_action")
        if hud is not None and action is not None:
            risk, _decision, _reason = classify(action)
            pending = hud.request_approval(int(state.get("step", 0)), _label(action),
                                           action_hash=_action_hash(action), risk=risk.value)
            state["approval_id"] = pending.approval_id
        if not state.get("json"):
            print(f"  speak: {prompt}")

    def interpret(self, text: str) -> Action | None:
        state, hud = self.state, self.hud
        entry = getattr(self.holder, "entry", None)
        if entry is None or _utterance(entry) != text:
            entry = {"text": text}
        action = propose_action(entry)
        if action is None:
            return None
        _risk, decision, _reason = classify(action)
        state["step"] = int(state.get("step", 0)) + 1
        state["confirm_action"] = action if decision is GateDecision.CONFIRM else None
        if hud is not None:
            hud.set_step(int(state["step"]), _label(action))
            hud.set_verdict(_VERDICT[decision], _label(action))
        if not state.get("json"):
            print(f"step {state['step']}: {_label(action)} -> {_VERDICT[decision]}")
        return action

    def act(self, action: Action) -> dict[str, Any]:
        self.dispatches.append(
            {"kind": action.kind, "target": action.target, "dry_run": self.dry_run})
        # A dry run executes nothing; live has no executor wired, so never claim it ran.
        return {"ok": self.dry_run, "status": "dry_run" if self.dry_run else "no_executor"}

    def cancel(self) -> None:
        self.state["cancels"] = int(self.state.get("cancels", 0)) + 1


class _HudApprover:
    """``SpokenApprover`` proxy that resolves the HUD prompt with the verdict."""

    def __init__(self, inner: SpokenApprover, hud: OverlayHud | None,
                 state: dict[str, Any]) -> None:
        self.inner, self.hud, self.state = inner, hud, state

    def confirm(self, action: Action) -> dict[str, Any]:
        self.state["confirm_action"] = action
        result = self.inner.confirm(action)
        approval_id = self.state.pop("approval_id", None)
        if self.hud is not None and approval_id:
            resolve = self.hud.approve if result.get("granted") is True else self.hud.deny
            resolve(approval_id, source="human")
        return result


def _reachable(url: str, timeout_s: float = 0.3) -> bool:
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname:
        return False
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    try:
        with socket.create_connection((parts.hostname, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def live_backends(provider_name: str | None,
                  env: dict[str, str]) -> tuple[Any, str, Any]:
    """Configured, reachable realtime provider + STT + capture, else fail closed."""
    from .audio_win import AudioDeviceError, WinMmCapture
    from .voice_cli import VoiceCliError, _auto_stt
    from .voice_realtime import PROVIDERS, check_provider, resolve_provider
    from .voice_realtime_ws import SUPPORTED_PROVIDER_IDS

    if provider_name:
        try:
            provider = resolve_provider(provider_name, env)
        except ValueError as exc:
            raise SessionError(str(exc), "invalid_provider") from None
        if provider.provider_id not in SUPPORTED_PROVIDER_IDS:
            raise SessionError(
                f"realtime provider {provider.provider_id!r} does not speak the realtime "
                f"websocket protocol; supported: {', '.join(SUPPORTED_PROVIDER_IDS)}. "
                f"{_LIVE_HINT}", "voice_backend_unavailable")
        candidates = [provider]
    else:
        candidates = [PROVIDERS[pid] for pid in SUPPORTED_PROVIDER_IDS]
    reasons: list[str] = []
    chosen = None
    for provider in candidates:
        ok, detail = check_provider(provider, env)
        if not ok:
            reasons.append(f"{provider.provider_id}: {detail}")
        elif not _reachable(provider.base_url):
            reasons.append(f"{provider.provider_id}: not reachable at {provider.base_url}")
        else:
            chosen = provider
            break
    if chosen is None:
        raise SessionError(
            "no live voice backend is configured and reachable ("
            + "; ".join(reasons) + f"). {_LIVE_HINT}", "voice_backend_unavailable")
    try:
        stt_name = _auto_stt(env)
    except VoiceCliError as exc:
        raise SessionError(
            f"no local STT backend is ready for spoken confirmations: {exc}. {_LIVE_HINT}",
            "voice_backend_unavailable") from None
    try:
        capture = WinMmCapture()
    except AudioDeviceError as exc:
        raise SessionError(
            f"microphone capture is unavailable: {exc}. {_LIVE_HINT}",
            "voice_backend_unavailable") from None
    return chosen, stt_name, capture


class _LiveEntry:
    """A live utterance is transcribed text only: no scripted fields."""

    entry = None


def _run_scripted(entries, receipts, hud, state):
    session = _ScriptedSession(entries)
    hooks = _Hooks(session, hud, state, session.listen, dry_run=True)
    shell = DuplexShell(session, interpret=hooks.interpret, act=hooks.act,
                        approval=hooks.approver, receipts=receipts,
                        stop_speaking=hooks.cancel)
    try:
        return shell.pump(), hooks.dispatches
    finally:
        session.close()


def _run_live(entries, provider, stt_name, capture, receipts, hud, state, env):
    from .audio_win import frame_bytes, wav_header
    from .voice_cli import run_voice_transcribe
    from .voice_realtime_ws import open_realtime_websocket

    session = open_realtime_websocket(provider, instructions=_LIVE_INSTRUCTIONS, env=env)

    def listen() -> str:
        chunks = bytearray()
        deadline = time.monotonic() + REPLY_WINDOW_S
        while time.monotonic() < deadline:
            chunks += capture.read(frame_bytes(60))
        with tempfile.TemporaryDirectory(prefix="savvy-voice-reply-") as tmp:
            wav = Path(tmp) / "reply.wav"
            wav.write_bytes(wav_header(len(chunks)) + bytes(chunks))
            return str(run_voice_transcribe(wav, stt=stt_name, env=env)["text"])

    hooks = _Hooks(_LiveEntry(), hud, state, listen, dry_run=False)
    shell = DuplexShell(session, interpret=hooks.interpret, act=hooks.act,
                        approval=hooks.approver, receipts=receipts,
                        stop_speaking=getattr(session, "cancel", None))
    result: dict[str, Any] = {"status": "ok", "actions": [], "finals": [], "barge_ins": 0}
    try:
        for entry in entries:
            if "sleep" in entry:
                time.sleep(entry["sleep"])
                continue
            text = _utterance(entry)
            if not text:
                continue
            shell.say(text)
            result = shell.pump()
            if result["status"] not in ("ok", "planned"):
                break
    finally:
        try:
            session.close()
        except Exception:
            pass
    return result, hooks.dispatches


def _map_actions(actions: list[dict[str, Any]], dry_run: bool) -> list[dict[str, Any]]:
    """Report dry-run dispatches as ``dry_run``, never as ``executed``."""
    out = []
    for action in actions:
        item = dict(action)
        if dry_run and item.get("status") == "executed":
            item["status"] = "dry_run"
        out.append(item)
    return out


def run_session(*, script: str | Path | None = None, use_stdin: bool = False,
                out_dir: str | Path | None = None, live: bool = False,
                provider: str | None = None, overlay: bool = False,
                overlay_port: int = 0, json_output: bool = False,
                env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run one ``savvy voice run`` session and return its JSON summary."""
    values = dict(os.environ if env is None else env)
    if script is not None and use_stdin:
        raise SessionError("give either --script FILE or --stdin, not both",
                           "invalid_arguments")
    if script is None and not use_stdin:
        raise SessionError("a voice run needs --script FILE or --stdin",
                           "invalid_arguments")
    # Fail closed before starting the overlay or any session when --live is not
    # backed by real audio/STT/realtime pieces: never pretend to listen.
    live_parts: tuple[Any, str, Any] | None = None
    if live:
        live_parts = live_backends(provider, values)
    if script is not None:
        path = Path(script)
        if not path.is_file():
            raise SessionError(f"script not found: {path}", "not_found")
        lines = path.read_text(encoding="utf-8").splitlines()
    else:
        lines = sys.stdin.read().splitlines()
    entries = load_entries(lines)

    out = Path(out_dir) if out_dir is not None else Path(
        tempfile.mkdtemp(prefix="savvy-voice-run-"))
    out.mkdir(parents=True, exist_ok=True)
    receipt_path = out / "receipts.jsonl"
    receipts = ReceiptLog(receipt_path)
    state: dict[str, Any] = {"step": 0, "prompts": 0, "json": bool(json_output),
                             "receipts": receipts}
    hud: OverlayHud | None = None
    server: OverlayServer | None = None
    if overlay:
        hud = OverlayHud(receipts=receipts)
        hud.set_status("live" if live else "dry-run")
        server = OverlayServer(hud, host=LOOPBACK_HOST, port=int(overlay_port)).start()
        print(f"overlay: {server.url}", file=sys.stderr, flush=True)

    receipts.append("voice.session", {"mode": "live" if live else "dry-run",
                                      "entries": len(entries)})
    try:
        if live_parts is not None:
            live_provider, stt_name, capture = live_parts
            try:
                result, dispatches = _run_live(entries, live_provider, stt_name,
                                               capture, receipts, hud, state, values)
            finally:
                capture.close()
            mode, provider_id = "live", live_provider.provider_id
        else:
            result, dispatches = _run_scripted(entries, receipts, hud, state)
            mode, provider_id = "dry-run", None
        receipts.append("voice.session.end", {
            "status": str(result["status"]), "actions": len(result["actions"]),
            "dispatches": len(dispatches), "barge_ins": int(result["barge_ins"])})
    finally:
        if hud is not None:
            hud.set_status("idle")
        if server is not None:
            server.stop()

    ok, detail = verify(receipt_path)
    return {
        "ok": bool(ok and result["status"] not in ("error", "budget_exceeded")),
        "mode": mode, "provider": provider_id, "status": str(result["status"]),
        "entries": len(entries), "prompts": int(state.get("prompts", 0)),
        "actions": _map_actions(result["actions"], mode == "dry-run"),
        "dispatches": dispatches, "finals": len(result["finals"]),
        "barge_ins": int(result["barge_ins"]), "cancels": int(state.get("cancels", 0)),
        "receipts": {"path": str(receipt_path), "ok": bool(ok), "detail": detail},
        "overlay": ({"url": server.url, "host": server.host, "port": server.port}
                    if server is not None else None),
    }


def format_session(summary: Mapping[str, Any]) -> str:
    lines = [f"Savvy voice run ({summary['mode']})"]
    for action in summary["actions"]:
        lines.append(f"  action   {action.get('kind', '')}: {action.get('status', '')}")
    for dispatch in summary["dispatches"]:
        lines.append(f"  dispatch {dispatch.get('kind', '')} "
                     f"(dry_run={dispatch.get('dry_run')})")
    lines.append(f"  status   {summary['status']}  prompts={summary['prompts']}  "
                 f"barge_ins={summary['barge_ins']}")
    lines.append(f"  receipts {summary['receipts']['detail']}")
    if summary.get("overlay"):
        lines.append(f"  overlay  {summary['overlay']['url']}")
    return "\n".join(lines)


__all__ = ["SessionError", "format_session", "live_backends", "load_entries",
           "propose_action", "run_session"]
