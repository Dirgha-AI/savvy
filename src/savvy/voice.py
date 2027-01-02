"""Pluggable voice backends. No backend is imported by default.

Defaults (all on-device capable, no per-minute toll):
- STT: faster-whisper (MIT) / whisper.cpp (MIT) / sherpa-onnx (Apache-2.0)
- TTS: gradium/phonon-31m-en (Apache-2.0, 31M params — the shipped default)
  alternates: Piper (MIT), CosyVoice (Apache-2.0), sherpa-onnx TTS
- Wake word: openWakeWord (Apache-2.0)

License asymmetry that shapes the defaults: most Gradium Phonon 40M
multilingual checkpoints are CC-BY-NC-4.0. Savvy core therefore ships the
Apache-2.0 31M English Phonon as default and treats NC checkpoints as
user-supplied weights under the user's own licence responsibility.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class BackendInfo:
    backend_id: str
    kind: str  # stt | tts | wake | realtime
    license: str
    on_device: bool
    note: str = ""


PHONON_31M_EN = BackendInfo(
    "gradium/phonon-31m-en", "tts", "Apache-2.0", True,
    "31M flow-matching TTS; 80ms frames via Mimi codec; HF downloads 454k (2026-12-16)",
)
PHONON_40M_NC = BackendInfo(
    "gradium/phonon-40m-*", "tts", "CC-BY-NC-4.0", True,
    "EXCLUDED from Savvy core defaults (non-commercial); user-supplied only",
)
PIPER = BackendInfo("rhasspy/piper", "tts", "MIT", True, "fast local neural TTS")
COSYVOICE = BackendInfo("QwenAudio/CosyVoice", "tts", "Apache-2.0", True, "multilingual voice generation")
FASTER_WHISPER = BackendInfo("SYSTRAN/faster-whisper", "stt", "MIT", True, "CTranslate2 streaming STT")
WHISPER_CPP = BackendInfo("ggml-org/whisper.cpp", "stt", "MIT", True, "C/C++ on-device STT")
SHERPA_ONNX = BackendInfo("k2-fsa/sherpa-onnx", "stt", "Apache-2.0", True, "offline STT+TTS+VAD")
TINYASR = BackendInfo(
    "TelegramMessenger/TinyASR", "stt", "Apache-2.0", True,
    "INT4 Zipformer on-device ASR (75 languages, ~30-38 MiB packs) with native streaming, VAD and end-of-turn",
)
OPENWAKEWORD = BackendInfo("dscripka/openWakeWord", "wake", "Apache-2.0", True, "local wake-word detection")

DEFAULT_TTS = PHONON_31M_EN
REGISTRY: dict[str, BackendInfo] = {
    b.backend_id: b
    for b in (PHONON_31M_EN, PHONON_40M_NC, PIPER, COSYVOICE, FASTER_WHISPER, WHISPER_CPP, SHERPA_ONNX, TINYASR, OPENWAKEWORD)
}


class STTBackend(Protocol):
    def transcribe(self, audio: bytes) -> str: ...


class TTSBackend(Protocol):
    def synthesize(self, text: str) -> bytes: ...


class NullVoice:
    """Fail-closed placeholder: explicitly no microphone, no audio."""

    def transcribe(self, audio: bytes) -> str:
        raise RuntimeError("no STT backend configured (install dirgha-savvy[voice-local] or inject a backend)")

    def synthesize(self, text: str) -> bytes:
        raise RuntimeError("no TTS backend configured (default: gradium/phonon-31m-en)")
