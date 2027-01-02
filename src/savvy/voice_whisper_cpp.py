"""whisper.cpp offline STT: argv-only ``whisper-cli``, no shell, no torch.

The whisper.cpp binary (MIT) and its GGML model are user-supplied: set
``SAVVY_WHISPER_CPP_BIN`` and ``SAVVY_WHISPER_CPP_MODEL`` or pass paths
explicitly. A missing binary, missing model, non-zero exit, timeout or empty
transcript raises :class:`~savvy.voice_backends.VoiceBackendError`; the runner is
injectable so tests never spawn a process.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Callable

from .voice import WHISPER_CPP, BackendInfo
from .voice_backends import VoiceBackendError

SAMPLE_RATE = 16000
DEFAULT_BINARY = "whisper-cli"
INSTALL_HINT = ("build whisper.cpp (https://github.com/ggml-org/whisper.cpp) "
                "and set SAVVY_WHISPER_CPP_BIN / SAVVY_WHISPER_CPP_MODEL")

Runner = Callable[[list[str]], "tuple[int, bytes]"]


def default_model_path() -> Path:
    """``SAVVY_WHISPER_CPP_MODEL`` when set, else a cache path."""
    override = os.environ.get("SAVVY_WHISPER_CPP_MODEL")
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / "savvy-models" / "whisper.cpp" / "ggml-base.en.bin"


def _check_wav(path: str) -> None:
    try:
        with wave.open(path, "rb") as wav:
            shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
    except (OSError, wave.Error) as exc:
        raise VoiceBackendError(f"cannot read WAV {path!r}: {exc}") from exc
    if shape != (1, 2, SAMPLE_RATE):
        raise VoiceBackendError(
            f"expected a 16 kHz mono 16-bit PCM WAV at {path!r}; got "
            f"{shape[2]} Hz, {shape[0]} channel(s), {shape[1] * 8}-bit"
        )


def _subprocess_runner(argv: list[str], timeout_s: float = 60.0) -> tuple[int, bytes]:
    completed = subprocess.run(argv, capture_output=True, timeout=timeout_s, check=False)
    return int(completed.returncode), bytes(completed.stdout or b"")


WINDOWS_EXECUTABLE_SUFFIXES = (".exe", ".bat", ".cmd", ".com")


def _host_is_windows() -> bool:
    return os.name == "nt"


def _is_executable(path: str) -> bool:
    """Windows has no execute bit: os.access(X_OK) is true for any file there."""
    if _host_is_windows():
        return Path(path).suffix.lower() in WINDOWS_EXECUTABLE_SUFFIXES
    return os.access(path, os.X_OK)


class WhisperCppSTT:
    """On-device STT through the whisper.cpp CLI (MIT), argv-only."""

    info: BackendInfo = WHISPER_CPP

    def __init__(self, binary: str | os.PathLike | None = None,
                 model: str | os.PathLike | None = None,
                 runner: Runner | None = None, timeout_s: float = 60.0) -> None:
        self.binary = str(binary) if binary is not None else os.environ.get(
            "SAVVY_WHISPER_CPP_BIN", DEFAULT_BINARY)
        self.model = Path(model) if model is not None else default_model_path()
        self.timeout_s = float(timeout_s)
        self.runner = runner if runner is not None else (
            lambda argv: _subprocess_runner(argv, self.timeout_s))

    def _binary(self) -> str:
        resolved = self.binary if os.path.sep in self.binary else shutil.which(self.binary)
        if not resolved or not os.path.isfile(resolved):
            raise VoiceBackendError(
                f"whisper.cpp binary {self.binary!r} not found ({WHISPER_CPP.backend_id}); "
                f"{INSTALL_HINT}")
        if not _is_executable(resolved):
            raise VoiceBackendError(
                f"whisper.cpp binary {self.binary!r} is not executable; {INSTALL_HINT}")
        return resolved

    def transcribe(self, wav_path: str) -> str:
        """Transcribe a 16 kHz mono 16-bit PCM WAV file and return the text."""
        _check_wav(wav_path)
        if not self.model.is_file():
            raise VoiceBackendError(
                f"whisper.cpp model {self.model} not found; set SAVVY_WHISPER_CPP_MODEL "
                f"or pass model=... ({INSTALL_HINT})")
        binary = self._binary()
        with tempfile.TemporaryDirectory(prefix="savvy-whispercpp-") as tmp:
            out_prefix = Path(tmp) / "out"
            argv = [binary, "-m", str(self.model), "-f", str(wav_path),
                    "-nt", "-otxt", "-of", str(out_prefix)]
            try:
                code, _stdout = self.runner(argv)
            except OSError as exc:
                raise VoiceBackendError(
                    f"whisper.cpp binary {binary!r} could not start: {exc}") from exc
            except subprocess.TimeoutExpired as exc:  # pragma: no cover - subprocess only
                raise VoiceBackendError(
                    f"whisper.cpp timed out after {self.timeout_s}s") from exc
            if code != 0:
                raise VoiceBackendError(f"whisper.cpp exited with code {code}")
            text_path = out_prefix.with_suffix(".txt")
            if not text_path.is_file():
                raise VoiceBackendError("whisper.cpp wrote no transcript file")
            text = text_path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            raise VoiceBackendError("whisper.cpp returned an empty transcript")
        return text
