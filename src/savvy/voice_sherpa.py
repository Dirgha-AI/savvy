"""sherpa-onnx offline STT: whisper tiny.en int8, no torch.

sherpa-onnx (Apache-2.0) runs ONNX Runtime on the CPU. Nothing heavy is
imported at module import: ``sherpa_onnx`` is imported inside
:class:`SherpaSTT.__init__` and the recognizer session is created on first
transcription. The model files are the whisper tiny.en int8 export from the
sherpa-onnx release archive (``asr-models`` tag).
"""
from __future__ import annotations

import array
import os
import sys
import tempfile
import wave
from pathlib import Path

from .voice import SHERPA_ONNX, WHISPER_CPP, BackendInfo
from .voice_backends import VoiceBackendError

SAMPLE_RATE = 16000
INSTALL_HINT = "pip install sherpa-onnx"

ENCODER = "tiny.en-encoder.int8.onnx"
DECODER = "tiny.en-decoder.int8.onnx"
TOKENS = "tiny.en-tokens.txt"
MODEL_FILES = (ENCODER, DECODER, TOKENS)
MODEL_DIR_NAME = "sherpa-onnx-whisper-tiny.en"

# Shared model cache on this host; other machines fall back to the temp dir.
_OPENCODE_CACHE = Path(r"D:\Programs\Cache\temp\opencode")


def default_model_dir() -> Path:
    """``SAVVY_SHERPA_MODEL`` when set, else the shared sherpa model cache."""
    override = os.environ.get("SAVVY_SHERPA_MODEL")
    if override:
        return Path(override)
    if _OPENCODE_CACHE.is_dir():
        return _OPENCODE_CACHE / "models" / "sherpa" / MODEL_DIR_NAME
    return Path(tempfile.gettempdir()) / "savvy-models" / "sherpa" / MODEL_DIR_NAME


def _read_pcm16_16k(path: str) -> list[float]:
    """Read a 16 kHz mono 16-bit PCM WAV as floats in [-1, 1].

    No resampling: any other rate, channel count or sample width is refused
    with a message saying what was expected.
    """
    with wave.open(path, "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        frames = wav.readframes(wav.getnframes())
    if (channels, width, rate) != (1, 2, SAMPLE_RATE):
        raise VoiceBackendError(
            f"expected a 16 kHz mono 16-bit PCM WAV at {path!r}; "
            f"got {rate} Hz, {channels} channel(s), {width * 8}-bit"
        )
    pcm = array.array("h")
    pcm.frombytes(frames)
    if sys.byteorder != "little":
        pcm.byteswap()
    return [sample / 32768.0 for sample in pcm]


class SherpaSTT:
    """On-device STT through sherpa-onnx (Apache-2.0), whisper tiny.en int8.

    ``sherpa_onnx`` is imported in ``__init__`` and the ONNX recognizer is
    built on first transcription, so importing this module stays cheap.
    """

    info: BackendInfo = WHISPER_CPP

    def __init__(self, model_dir: str | os.PathLike | None = None, num_threads: int = 2) -> None:
        self.model_dir = Path(model_dir) if model_dir is not None else default_model_dir()
        self.num_threads = num_threads
        self._recognizer = None
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise VoiceBackendError(
                f"sherpa-onnx not installed ({SHERPA_ONNX.backend_id}); {INSTALL_HINT} "
                f"(model files expected in {self.model_dir})"
            ) from exc
        self._sherpa_onnx = sherpa_onnx

    def _get_recognizer(self):
        if self._recognizer is None:
            missing = [name for name in MODEL_FILES if not (self.model_dir / name).is_file()]
            if missing:
                raise VoiceBackendError(
                    f"sherpa-onnx model files missing from {self.model_dir}: "
                    f"{', '.join(missing)}; download sherpa-onnx-whisper-tiny.en.tar.bz2 "
                    "from https://github.com/k2-fsa/sherpa-onnx/releases (asr-models) "
                    f"or set SAVVY_SHERPA_MODEL; runtime: {INSTALL_HINT}"
                )
            self._recognizer = self._sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=str(self.model_dir / ENCODER),
                decoder=str(self.model_dir / DECODER),
                tokens=str(self.model_dir / TOKENS),
                language="en",
                task="transcribe",
                num_threads=self.num_threads,
            )
        return self._recognizer

    def transcribe(self, wav_path: str) -> str:
        """Transcribe a 16 kHz mono 16-bit PCM WAV file and return the text."""
        recognizer = self._get_recognizer()
        samples = _read_pcm16_16k(wav_path)
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        recognizer.decode_stream(stream)
        return str(stream.result.text).strip()
