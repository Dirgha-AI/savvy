"""End-to-end voice demo: mic -> STT -> parse -> gate -> actuator -> TTS.

One runnable pipeline, offline by default once the STT model is cached:

1. capture 4 s of 16 kHz mono PCM16 from the default microphone
   (:class:`savvy.audio_win.WinMmCapture`), write ``demo.wav`` with
   :func:`savvy.audio_win.wav_header`;
2. transcribe with the lightest STT available: sherpa-onnx whisper tiny.en
   int8 (no torch, measured faster cold and warm on this laptop) when its
   runtime and model cache are present, else faster-whisper (tiny by default,
   CPU int8); ``--stt`` forces one path;
3. parse every line with :class:`savvy.grammar.LineParser` and classify the
   action with :func:`savvy.gate.classify` -- command, risk and decision;
4. ALLOWed commands go through :class:`savvy.actuator.Actuator` in DRY_RUN
   (nothing is dispatched); CONFIRM/BLOCK commands never reach it;
5. speak the outcome: piper when the runtime is installed *and* a voice file
   is present, else edge-tts (that one needs network). ``tts_out.wav`` is
   saved and played when a player is available.

``--selftest`` skips the microphone, models and network: it writes a tone
WAV, transcribes a canned transcript with a stub and speaks through a stub,
so CI exercises steps 2-5 of the same pipeline.

Exit codes: 0 ok, 3 no microphone, 4 STT model unavailable/download refused.
"""
from __future__ import annotations

import argparse
import array
import asyncio
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:  # installed package, or a plain checkout: add src/ when it is missing
    import savvy  # noqa: F401
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator
from savvy.audio_win import (
    BYTES_PER_SECOND,
    SAMPLE_RATE,
    AudioDeviceError,
    WinMmCapture,
    wav_header,
)
from savvy.gate import ActuationMode, GateDecision, classify
from savvy.grammar import LineParser
from savvy.receipts import ReceiptLog
from savvy.voice_backends import FasterWhisperSTT, PiperTTS, VoiceBackendError
from savvy.voice_sherpa import SherpaSTT

EXIT_OK = 0
EXIT_NO_MIC = 3
EXIT_NO_MODEL = 4

CAPTURE_SECONDS = 4
DEMO_WAV = "demo.wav"
TTS_WAV = "tts_out.wav"
RECEIPTS = "receipts.jsonl"
EDGE_VOICE = "en-US-AriaNeural"

#: Canned transcript for --selftest: read, write, a credential (BLOCK) and a
#: confirm surface, so every gate branch is exercised without a microphone.
CANNED_TRANSCRIPT = (
    "click 10, 20\n"
    "type hello world\n"
    "type password hunter2\n"
    "type send email to the team\n"
    "say done\n"
)


# -- audio helpers ---------------------------------------------------------


def tone_pcm(seconds: float = 1.0, freq: float = 440.0, amplitude: float = 0.15) -> bytes:
    """Mono PCM16 sine tone, for selftest WAVs (no numpy)."""
    samples = array.array("h")
    total = int(SAMPLE_RATE * seconds)
    for i in range(total):
        value = amplitude * 32767.0 * math.sin(2.0 * math.pi * freq * i / SAMPLE_RATE)
        samples.append(int(value))
    return samples.tobytes()


def write_wav(path: str | Path, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> None:
    """Write mono PCM16 with the canonical header from audio_win."""
    Path(path).write_bytes(wav_header(len(pcm), sample_rate) + pcm)


def capture_pcm(capture, seconds: int = CAPTURE_SECONDS) -> bytes:
    """Read about ``seconds`` of PCM from a blocking capture source.

    A short read means the device ran dry; the caller decides whether the
    result is enough audio to bother transcribing.
    """
    want = BYTES_PER_SECOND * seconds
    chunks: list[bytes] = []
    got = 0
    while got < want:
        chunk = capture.read(want - got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


# -- parse -> gate -> actuate ----------------------------------------------


def handle_transcript(transcript: str, actuator, out=print) -> tuple[int, int]:
    """Parse, gate and dry-run each command; returns (executed, held).

    ``held`` counts CONFIRM and BLOCK: neither ever reaches the actuator.
    """
    parser = LineParser()
    commands = parser.feed(transcript.rstrip("\n") + "\n")
    executed = held = 0
    for command in commands:
        action = command.to_action()
        risk, decision, reason = classify(action)
        out(
            f"command: {action.kind} {action.text!r} | risk={risk.value} "
            f"| decision={decision.value} ({reason})"
        )
        if decision is GateDecision.ALLOW:
            outcome = actuator.act(action, element=None, point=None)
            out(f"  result: {outcome.status} -> {outcome.command or '(no command)'}")
            executed += 1
        elif decision is GateDecision.CONFIRM:
            out("  result: needs_approval (not executed)")
            held += 1
        else:
            out("  result: blocked (never reaches the actuator)")
            held += 1
    for line in parser.prose:
        out(f"prose: {line}")
    return executed, held


# -- STT -------------------------------------------------------------------


def load_stt(model_size: str, out=print, prefer: str = "auto"):
    """Build the lightest STT available, eagerly, so a missing model is exit 4.

    ``prefer="auto"`` tries sherpa-onnx first (no torch dependency, faster on
    CPU) and falls back to faster-whisper with the reason printed. ``"sherpa"``,
    ``"faster-whisper"`` or ``"whisper-cpp"`` forces one path. Returns None
    after printing why no STT could be loaded.
    """
    if prefer == "tinyasr":
        from savvy.voice_tinyasr import TinyAsrSTT

        try:
            stt = TinyAsrSTT()
            stt._ensure_loaded()  # noqa: SLF001 - eager check, exit 4 if missing
            out(f"stt: tinyasr ({stt.model_path})")
            return stt
        except Exception as exc:  # missing library, missing model
            out(f"no tinyasr STT: {exc}")
            return None
    if prefer == "whisper-cpp":
        from savvy.voice_whisper_cpp import WhisperCppSTT

        try:
            stt = WhisperCppSTT()
            stt._binary()  # noqa: SLF001 - eager check, exit 4 if missing
            if not stt.model.is_file():
                raise VoiceBackendError(
                    f"whisper.cpp model {stt.model} not found; set "
                    "SAVVY_WHISPER_CPP_MODEL")
            out("stt: whisper.cpp")
            return stt
        except Exception as exc:  # missing binary, missing model
            out(f"no whisper.cpp STT: {exc}")
            return None
    if prefer in ("auto", "sherpa"):
        try:
            sherpa = SherpaSTT()
            sherpa._get_recognizer()  # noqa: SLF001 - eager load is the point
            out(f"stt: sherpa-onnx ({sherpa.model_dir})")
            return sherpa
        except Exception as exc:  # missing runtime, missing files
            if prefer == "sherpa":
                out(f"no sherpa STT model: {exc}")
                return None
            out(f"sherpa-onnx unavailable ({exc}); falling back to faster-whisper")
    stt = FasterWhisperSTT(model_size=model_size)
    try:
        stt._get_model()  # noqa: SLF001 - eager load is the point of this demo
    except Exception as exc:  # ImportError, download refusal, bad model name
        out(f"no STT model ({model_size}): {exc}")
        return None
    out(f"stt: faster-whisper ({model_size})")
    return stt


class CannedSTT:
    """Selftest STT: a fixed transcript, no model and no audio decoding."""

    name = "selftest-stub"

    def __init__(self, text: str = CANNED_TRANSCRIPT) -> None:
        self.text = text

    def transcribe(self, audio_path: str) -> str:
        return self.text


# -- TTS -------------------------------------------------------------------


class ToneTTS:
    """Selftest TTS: writes a short tone instead of speech."""

    name = "selftest-tone"

    def __init__(self, out_path: str | Path) -> None:
        self.out_path = str(out_path)

    def synthesize(self, text: str) -> str:
        write_wav(self.out_path, tone_pcm(0.4, freq=660.0))
        return self.out_path


class PiperSpeaker:
    """Piper TTS writing a WAV; requires the runtime and a real voice file."""

    name = "piper"

    def __init__(self, out_path: str | Path, voice: str) -> None:
        self.out_path = str(out_path)
        self.backend = PiperTTS(voice=voice)

    def synthesize(self, text: str) -> str:
        self.backend.synthesize(text, self.out_path)
        return self.out_path


class EdgeSpeaker:
    """edge-tts (online) writing an MP3, converted to WAV when ffmpeg exists."""

    name = "edge-tts"

    def __init__(self, out_path: str | Path, voice: str = EDGE_VOICE) -> None:
        self.out_path = str(out_path)
        self.voice = voice

    def synthesize(self, text: str) -> str:
        import edge_tts

        mp3_path = str(Path(self.out_path).with_suffix(".mp3"))
        asyncio.run(edge_tts.Communicate(text, self.voice).save(mp3_path))
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            return mp3_path  # honest: MP3, no decoder available
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", mp3_path, self.out_path],
            check=True,
        )
        return self.out_path


def make_tts(out_path: str | Path, piper_voice: str | None = None, out=print):
    """Piper when installed with a voice file, else edge-tts, else None."""
    voice = piper_voice or os.environ.get("SAVVY_PIPER_VOICE")
    if voice and Path(voice).exists():
        try:
            import piper  # noqa: F401 - presence check only

            return PiperSpeaker(out_path, voice)
        except (ImportError, VoiceBackendError) as exc:
            out(f"piper unavailable ({exc}); falling back")
    try:
        import edge_tts  # noqa: F401

        return EdgeSpeaker(out_path)
    except ImportError:
        return None


def play(path: str | None, out=print) -> None:
    """Play a WAV: winsound on Windows, else paplay/aplay/afplay when present."""
    if not path or not Path(path).exists() or Path(path).suffix.lower() != ".wav":
        return
    try:
        import winsound

        winsound.PlaySound(str(path), winsound.SND_FILENAME)
        return
    except ImportError:
        pass
    except Exception as exc:  # no output device must not fail the demo
        out(f"playback skipped: {exc}")
        return
    for player, extra in (("paplay", []), ("aplay", ["-q"]), ("afplay", [])):
        binary = shutil.which(player)
        if binary is None:
            continue
        try:
            subprocess.run([binary, *extra, str(path)], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30)
        except Exception as exc:  # no output device must not fail the demo
            out(f"playback skipped: {exc}")
        return
    out("playback skipped: no audio output on this OS (install paplay or aplay)")


# -- the pipeline ----------------------------------------------------------


def run_demo(
    *,
    selftest: bool = False,
    capture=None,
    stt=None,
    stt_loader=None,
    tts=None,
    actuator=None,
    out_dir: str | Path = ".",
    model_size: str = "tiny",
    stt_prefer: str = "auto",
    piper_voice: str | None = None,
    player=None,
    out=print,
) -> int:
    """Run the demo; returns the exit code (0 ok, 3 no mic, 4 no STT model)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    demo_wav = out_dir / DEMO_WAV
    tts_wav = out_dir / TTS_WAV

    if selftest:
        write_wav(demo_wav, tone_pcm(1.0))
        out(f"selftest: wrote {demo_wav} ({demo_wav.stat().st_size} bytes of tone)")
        stt = stt if stt is not None else CannedSTT()
        tts = tts if tts is not None else ToneTTS(tts_wav)
    else:
        if capture is None:
            try:
                capture = WinMmCapture()
            except AudioDeviceError as exc:
                out("no mic device")
                out(f"  {exc}")
                return EXIT_NO_MIC
        try:
            pcm = capture_pcm(capture)
        except AudioDeviceError as exc:
            out("no mic device")
            out(f"  {exc}")
            return EXIT_NO_MIC
        finally:
            close = getattr(capture, "close", None)
            if close is not None:
                close()
        if len(pcm) < BYTES_PER_SECOND:
            out(f"no mic device: only {len(pcm)} bytes captured")
            return EXIT_NO_MIC
        write_wav(demo_wav, pcm)
        out(f"captured {len(pcm)} bytes / {CAPTURE_SECONDS} s -> {demo_wav}")
        if stt is None:
            if stt_loader is not None:
                stt = stt_loader(model_size, out=out)
            else:
                stt = load_stt(model_size, out=out, prefer=stt_prefer)
            if stt is None:
                return EXIT_NO_MODEL

    started = time.perf_counter()
    transcript = stt.transcribe(str(demo_wav))
    out(f"transcript: {transcript!r} ({time.perf_counter() - started:.1f} s)")

    receipts = ReceiptLog(out_dir / RECEIPTS)
    act = actuator if actuator is not None else Actuator(receipts, mode=ActuationMode.DRY_RUN)
    executed, held = handle_transcript(transcript, act, out=out)

    summary = f"Done. {executed} command(s) ran in dry-run, {held} held by the gate."
    out(summary)
    if tts is None:
        tts = make_tts(tts_wav, piper_voice, out=out)
    if tts is None:
        out("no TTS backend: install piper-tts with a voice, or edge-tts")
        return EXIT_OK
    out(f"speaking with {getattr(tts, 'name', type(tts).__name__)}")
    try:
        spoken_path = tts.synthesize(summary)
    except Exception as exc:  # TTS is the last step: never fail the demo on it
        out(f"TTS failed: {exc}")
        return EXIT_OK
    out(f"tts -> {spoken_path}")
    (player if player is not None else play)(spoken_path, out=out)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Savvy end-to-end voice demo")
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="no mic, models or network: tone WAV + canned transcript",
    )
    parser.add_argument("--model", default="tiny", help="faster-whisper size (tiny|base)")
    parser.add_argument(
        "--stt",
        choices=("auto", "sherpa", "faster-whisper", "whisper-cpp", "tinyasr"),
        default="auto",
        help="STT backend: auto tries sherpa-onnx then faster-whisper (default); "
             "whisper-cpp uses the whisper.cpp CLI; tinyasr uses TinyASR C API",
    )
    parser.add_argument("--out-dir", default=".",
                        help="directory for demo.wav, tts_out.wav and receipts.jsonl")
    parser.add_argument("--piper-voice", default=None, help="path to a piper .onnx voice")
    args = parser.parse_args(argv)
    return run_demo(
        selftest=args.selftest,
        model_size=args.model,
        stt_prefer=args.stt,
        piper_voice=args.piper_voice,
        out_dir=args.out_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
