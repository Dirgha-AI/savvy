"""``savvy voice`` CLI: readiness checks, offline selftest and batch transcription.

Verbs:
  savvy voice doctor [--json]        voice stack readiness with install hints
  savvy voice selftest [--json]      offline duplex + spoken-confirmation proof
  savvy voice transcribe WAV [...]   transcribe a 16 kHz mono PCM16 WAV file
  savvy voice run --script F|--stdin drive a real duplex session (dry-run default)

``selftest`` needs no microphone, model or network: it drives the real
:class:`~savvy.voice_duplex.DuplexShell`, :class:`~savvy.voice_confirm.SpokenApprover`
and receipt chain with a scripted duplex session, so an installed package can
prove the gate, barge-in and confirmation logic before any audio hardware is
configured. ``transcribe`` is the batch entry point for the local STT adapters
(TinyASR, faster-whisper, sherpa-onnx, whisper.cpp) and the quickest way to
check a TinyASR build after setting ``SAVVY_TINYASR_LIB`` / ``_MODEL`` / ``_VAD``.

Exit codes: 0 ok, 1 selftest failed / transcription failed / no STT backend.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .onboarding import FAIL, PASS, WARN
from .receipts import ReceiptLog, verify
from .voice_backends import VoiceBackendError
from .voice_confirm import SpokenApprover
from .voice_duplex import DuplexShell
from .voice_realtime import PROVIDERS, FakeDuplexTransport, check_provider
from .voice_session import SessionError, format_session, run_session
from .voice_tinyasr import LIB_HINT as TINYASR_LIB_HINT
from .voice_tinyasr import MODEL_HINT as TINYASR_MODEL_HINT
from .voice_whisper_cpp import INSTALL_HINT as WHISPER_CPP_HINT

EXIT_OK = 0
EXIT_ERROR = 1

STT_BACKENDS = ("tinyasr", "faster-whisper", "sherpa-onnx", "whisper-cpp")
TINYASR_ENV = ("SAVVY_TINYASR_LIB", "SAVVY_TINYASR_MODEL", "SAVVY_TINYASR_VAD")


def _check(name: str, status: str, detail: str, hint: str = "") -> dict:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _tinyasr_values(env: dict[str, str]) -> dict[str, str]:
    return {name: (env.get(name) or "").strip() for name in TINYASR_ENV}


def _tinyasr_ready(env: dict[str, str]) -> bool:
    values = _tinyasr_values(env)
    return all(value and Path(value).is_file() for value in values.values())


def _tinyasr_check(env: dict[str, str]) -> dict:
    values = _tinyasr_values(env)
    unset = [name for name, value in values.items() if not value]
    if unset:
        return _check("tinyasr", WARN, f"not configured (unset: {', '.join(unset)})",
                      f"{TINYASR_LIB_HINT}; {TINYASR_MODEL_HINT}")
    missing = [name for name, value in values.items() if not Path(value).is_file()]
    if missing:
        return _check("tinyasr", WARN,
                      f"configured but file not found: {', '.join(missing)}",
                      f"{TINYASR_LIB_HINT}; {TINYASR_MODEL_HINT}")
    return _check("tinyasr", PASS,
                  f"library and models present ({Path(values['SAVVY_TINYASR_MODEL']).name})")


def _whisper_cpp_ready(env: dict[str, str]) -> bool:
    binary = (env.get("SAVVY_WHISPER_CPP_BIN") or "").strip()
    model = (env.get("SAVVY_WHISPER_CPP_MODEL") or "").strip()
    resolved = (binary if os.path.sep in binary else shutil.which(binary)) if binary else None
    return bool(resolved and Path(resolved).is_file() and model and Path(model).is_file())


def _whisper_cpp_check(env: dict[str, str]) -> dict:
    if _whisper_cpp_ready(env):
        return _check("whisper-cpp", PASS,
                      f"{Path(env['SAVVY_WHISPER_CPP_BIN']).name} + "
                      f"{Path(env['SAVVY_WHISPER_CPP_MODEL']).name}")
    return _check("whisper-cpp", WARN,
                  "not ready (set SAVVY_WHISPER_CPP_BIN and SAVVY_WHISPER_CPP_MODEL)",
                  WHISPER_CPP_HINT)


def _faster_whisper_check() -> dict:
    if _module_available("faster_whisper"):
        return _check("faster-whisper", PASS, "faster_whisper importable")
    return _check("faster-whisper", WARN, "faster_whisper not installed",
                  'install with: pip install "dirgha-savvy[voice-local]"')


def _sherpa_check() -> dict:
    if _module_available("sherpa_onnx"):
        return _check("sherpa-onnx", PASS, "sherpa_onnx importable")
    return _check("sherpa-onnx", WARN, "sherpa_onnx not installed",
                  "install with: pip install sherpa-onnx")


def _tts_check() -> dict:
    if _module_available("piper") or _module_available("transformers"):
        return _check("tts", PASS, "a local TTS runtime is importable (piper or transformers)")
    return _check("tts", WARN, "no local TTS runtime installed (piper, transformers)",
                  'install with: pip install "dirgha-savvy[voice-local]" or '
                  '"dirgha-savvy[voice-phonon]"')


def _realtime_check(env: dict[str, str]) -> dict:
    ready: list[str] = []
    need_key: list[str] = []
    for provider in PROVIDERS.values():
        ok, detail = check_provider(provider, env)
        if ok:
            ready.append(provider.provider_id)
        else:
            need_key.append(f"{provider.provider_id} ({detail})")
    if ready:
        detail = f"ready: {', '.join(ready)}"
        if need_key:
            detail += f"; need a key: {', '.join(need_key)}"
        return _check("realtime", PASS, detail)
    return _check("realtime", WARN, f"no provider ready: {', '.join(need_key)}",
                  "set the provider's API-key variable, or use the local hf-s2s server")


def run_voice_doctor(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Voice readiness: STT backends, TTS runtime and realtime providers."""
    values = dict(os.environ if env is None else env)
    checks = [
        _tinyasr_check(values),
        _whisper_cpp_check(values),
        _faster_whisper_check(),
        _sherpa_check(),
        _tts_check(),
        _realtime_check(values),
    ]
    summary = {PASS: 0, WARN: 0, FAIL: 0}
    for check in checks:
        summary[check["status"]] += 1
    stt = [check["name"] for check in checks
           if check["name"] in STT_BACKENDS and check["status"] == PASS]
    return {"ok": True, "stt": stt, "ready": bool(stt), "checks": checks,
            "summary": summary}


def format_voice_doctor(result: dict[str, Any]) -> str:
    marks = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL"}
    lines = ["Savvy voice doctor"]
    for check in result["checks"]:
        lines.append(f"[{marks[check['status']]:4}] {check['name']:<15} {check['detail']}")
        if check.get("hint"):
            lines.append(f"       {check['name']:<15} hint: {check['hint']}")
    counts = result["summary"]
    ready = ("STT ready: " + ", ".join(result["stt"])) if result["stt"] else \
        "no STT backend ready yet (savvy voice selftest still works offline)"
    lines.append(f"Summary: {counts[PASS]} pass, {counts[WARN]} warn, "
                 f"{counts[FAIL]} fail — {ready}")
    return "\n".join(lines)


# -- offline selftest -------------------------------------------------------


def _interpret_transcript(text: str):
    """Tiny deterministic transcript -> Action mapper for the selftest."""
    from .gate import Action

    words = str(text or "").strip().split(None, 1)
    if len(words) == 2 and words[0] in ("type", "click", "script"):
        return Action(kind=words[0], text=words[1])
    return None


def run_voice_selftest(receipts_path: str | Path | None = None) -> dict[str, Any]:
    """Drive the real duplex shell, spoken approver and receipts offline."""
    cleanup: tempfile.TemporaryDirectory | None = None
    if receipts_path is None:
        cleanup = tempfile.TemporaryDirectory(prefix="savvy-voice-selftest-")
        receipts_path = Path(cleanup.name) / "receipts.jsonl"
    receipts = ReceiptLog(receipts_path)
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    def run_confirm(reply: str) -> tuple[list, list[str], dict]:
        dispatched: list = []
        spoken: list[str] = []
        session = FakeDuplexTransport([
            {"type": "final", "text": "type send email to the team"},
        ])
        approver = SpokenApprover(speak=lambda prompt: spoken.append(prompt),
                                  listen=lambda: reply, receipts=receipts)
        shell = DuplexShell(
            session,
            interpret=_interpret_transcript,
            act=lambda action: dispatched.append(action) or {"ok": True},
            approval=approver,
            receipts=receipts,
        )
        return dispatched, spoken, shell.pump()

    try:
        dispatched, spoken, result = run_confirm("no")
        record("spoken_no_denies", not dispatched
               and result["actions"] == [{"kind": "type", "status": "denied"}]
               and len(spoken) == 1 and "Confirm" in spoken[0],
               f"dispatched={len(dispatched)} actions={result['actions']}")

        dispatched, spoken, result = run_confirm("yes")
        record("spoken_yes_executes_once", len(dispatched) == 1
               and result["actions"] == [{"kind": "type", "status": "executed"}],
               f"dispatched={len(dispatched)} actions={result['actions']}")

        dispatched, spoken, result = run_confirm("yes wait")
        record("hesitation_fails_closed", not dispatched
               and result["actions"] == [{"kind": "type", "status": "unclear"}],
               f"dispatched={len(dispatched)} actions={result['actions']}")

        blocked_dispatched: list = []
        blocked_session = FakeDuplexTransport([
            {"type": "final", "text": "type password hunter2"},
        ])
        prompts: list[str] = []
        shell = DuplexShell(
            blocked_session,
            interpret=_interpret_transcript,
            act=lambda action: blocked_dispatched.append(action) or {"ok": True},
            approval=SpokenApprover(speak=lambda prompt: prompts.append(prompt),
                                    listen=lambda: "yes", receipts=receipts),
            receipts=receipts,
        )
        blocked = shell.pump()
        record("blocked_never_prompts", not blocked_dispatched and prompts == []
               and blocked["actions"] == [{"kind": "type", "status": "blocked"}],
               f"dispatched={len(blocked_dispatched)} prompts={len(prompts)} "
               f"actions={blocked['actions']}")

        stop_calls: list[int] = []
        played: list[bytes] = []
        barge_session = FakeDuplexTransport([
            {"type": "audio", "data": b"\x01\x02", "turn": 1},
            {"type": "partial", "text": "stop now"},
            {"type": "audio", "data": b"\x03\x04", "turn": 1},
            {"type": "final", "text": "stop now"},
            {"type": "audio", "data": b"\x05", "turn": 2},
        ])
        shell = DuplexShell(
            barge_session,
            interpret=lambda text: None,
            speak=lambda data: played.append(data),
            stop_speaking=lambda: stop_calls.append(1),
            receipts=receipts,
        )
        barge = shell.pump()
        record("barge_in_stops_playback", barge["barge_ins"] == 1 and len(stop_calls) == 1
               and barge["dropped_audio"] == 1 and barge["audio_bytes"] == 3,
               f"barge_ins={barge['barge_ins']} dropped={barge['dropped_audio']} "
               f"audio_bytes={barge['audio_bytes']}")

        ok, message = verify(receipts_path)
        record("receipts_verify", ok, message)
    finally:
        if cleanup is not None:
            cleanup.cleanup()

    passed = all(check["ok"] for check in checks)
    return {"ok": passed, "checks": checks, "receipts_path": str(receipts_path)}


def format_voice_selftest(result: dict[str, Any]) -> str:
    lines = ["Savvy voice selftest"]
    for check in result["checks"]:
        lines.append(f"[{'PASS' if check['ok'] else 'FAIL'}] {check['name']:<22} {check['detail']}")
    lines.append("PASS: voice gate, confirmation and barge-in logic ok"
                 if result["ok"] else "FAIL: voice selftest failed")
    return "\n".join(lines)


# -- batch transcription ----------------------------------------------------


class VoiceCliError(RuntimeError):
    """User-facing ``savvy voice`` error with a stable machine code."""

    def __init__(self, message: str, code: str = "voice_error") -> None:
        super().__init__(message)
        self.code = code


def _build_stt(name: str, env: dict[str, str], language: str):
    """Build one STT adapter; returns ``(adapter, backend_id, close_callable)``."""
    if name == "tinyasr":
        from .voice_tinyasr import TinyAsrSTT

        stt = TinyAsrSTT(language=language)
        return stt, "tinyasr", stt.close
    if name == "whisper-cpp":
        from .voice_whisper_cpp import WhisperCppSTT

        binary = (env.get("SAVVY_WHISPER_CPP_BIN") or "").strip() or None
        model = (env.get("SAVVY_WHISPER_CPP_MODEL") or "").strip() or None
        return WhisperCppSTT(binary=binary, model=model), "whisper-cpp", None
    if name == "sherpa":
        from .voice_sherpa import SherpaSTT

        return SherpaSTT(), "sherpa-onnx", None
    if name == "faster-whisper":
        from .voice_backends import FasterWhisperSTT

        return FasterWhisperSTT(model_size="tiny"), "faster-whisper", None
    raise VoiceCliError(f"unknown STT backend {name!r}", "invalid_backend")


def _auto_stt(env: dict[str, str]) -> str:
    if _tinyasr_ready(env):
        return "tinyasr"
    if _whisper_cpp_ready(env):
        return "whisper-cpp"
    if _module_available("sherpa_onnx"):
        return "sherpa"
    if _module_available("faster_whisper"):
        return "faster-whisper"
    raise VoiceCliError(
        "no STT backend is ready: set SAVVY_TINYASR_LIB/_MODEL/_VAD, or "
        "SAVVY_WHISPER_CPP_BIN/_MODEL, or install faster-whisper / sherpa-onnx; "
        "run `savvy voice doctor` for details",
        "stt_unavailable",
    )


def run_voice_transcribe(wav_path: str | Path, *, stt: str = "auto",
                         language: str = "en",
                         env: dict[str, str] | None = None) -> dict[str, Any]:
    """Transcribe one 16 kHz mono PCM16 WAV file with a local STT adapter."""
    values = dict(os.environ if env is None else env)
    wav = Path(wav_path)
    if not wav.is_file():
        raise VoiceCliError(f"WAV file not found: {wav}", "not_found")
    choice = (stt or "auto").strip().lower()
    name = _auto_stt(values) if choice == "auto" else choice
    if name not in ("tinyasr", "whisper-cpp", "sherpa", "faster-whisper"):
        raise VoiceCliError(
            f"unknown STT backend {stt!r}; choose auto, tinyasr, whisper-cpp, sherpa or faster-whisper",
            "invalid_backend",
        )
    adapter, backend, close = _build_stt(name, values, language)
    try:
        text = adapter.transcribe(str(wav))
    except VoiceBackendError as exc:
        raise VoiceCliError(str(exc), "transcribe_failed") from None
    finally:
        if close is not None:
            try:
                close()
            except Exception:
                pass
    return {"ok": True, "backend": backend, "text": text, "chars": len(text)}


# -- CLI --------------------------------------------------------------------


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="savvy voice",
        description="Voice readiness, offline selftest and batch transcription.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    doctor = sub.add_parser("doctor", help="show voice backend readiness and install hints")
    doctor.add_argument("--json", action="store_true", dest="json_output")
    doctor.add_argument("--strict", action="store_true",
                        help="exit 1 when no STT backend is ready")

    selftest = sub.add_parser("selftest", help="offline duplex + spoken-confirmation proof")
    selftest.add_argument("--json", action="store_true", dest="json_output")
    selftest.add_argument("--receipts", default=None, help="receipts JSONL path to write")

    transcribe = sub.add_parser("transcribe", help="transcribe a 16 kHz mono PCM16 WAV file")
    transcribe.add_argument("wav", help="path to the WAV file")
    transcribe.add_argument("--stt", default="auto",
                            choices=("auto", "tinyasr", "whisper-cpp", "sherpa",
                                     "faster-whisper"))
    transcribe.add_argument("--language", default="en", help="TinyASR language code")
    transcribe.add_argument("--json", action="store_true", dest="json_output")

    run = sub.add_parser("run", help="run a scripted or live duplex voice session")
    run.add_argument("--script", default=None, help="JSONL/plain-text turn file")
    run.add_argument("--stdin", action="store_true", help="read turns from stdin")
    run.add_argument("--out", default=None, help="directory for receipts.jsonl")
    run.add_argument("--live", action="store_true",
                     help="use microphone, STT and a realtime backend (fails closed)")
    run.add_argument("--provider", default=None, help="realtime provider id for --live")
    run.add_argument("--overlay", action="store_true", help="start the loopback HUD")
    run.add_argument("--overlay-port", type=int, default=0, dest="overlay_port")
    run.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.verb == "doctor":
            result = run_voice_doctor()
            if args.json_output:
                _print_json(result)
            else:
                print(format_voice_doctor(result))
            return EXIT_ERROR if (args.strict and not result["ready"]) else EXIT_OK
        if args.verb == "selftest":
            result = run_voice_selftest(args.receipts)
            if args.json_output:
                _print_json(result)
            else:
                print(format_voice_selftest(result))
            return EXIT_OK if result["ok"] else EXIT_ERROR
        if args.verb == "transcribe":
            result = run_voice_transcribe(args.wav, stt=args.stt, language=args.language)
            if args.json_output:
                _print_json(result)
            else:
                print(result["text"])
            return EXIT_OK
        if args.verb == "run":
            result = run_session(script=args.script, use_stdin=args.stdin, out_dir=args.out,
                                 live=args.live, provider=args.provider,
                                 overlay=args.overlay, overlay_port=args.overlay_port,
                                 json_output=args.json_output)
            if args.json_output:
                _print_json(result)
            else:
                print(format_session(result))
            return EXIT_OK if result["ok"] else EXIT_ERROR
    except (VoiceCliError, SessionError) as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}), file=sys.stderr)
        return EXIT_ERROR
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
