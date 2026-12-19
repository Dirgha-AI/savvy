"""Optional on-device voice backends, imported lazily.

Nothing heavy lives at import time: faster-whisper, openWakeWord,
transformers/torch and piper are imported inside the methods that need them.
A missing runtime raises ``RuntimeError`` with the pip extra to install, so a
Savvy core install stays stdlib-only.

Licence guard: Phonon 40M multilingual checkpoints are CC-BY-NC-4.0, so
``PhononTTS`` refuses them at construction; only permissive checkpoints such
as the Apache-2.0 31M English default are accepted.
"""
from __future__ import annotations

import importlib.util
import io
import wave
from typing import Callable

#: Optional runtimes probed by :func:`available` (never imported).
OPTIONAL_MODULES = ("faster_whisper", "openwakeword", "transformers", "piper")


def available() -> dict[str, bool]:
    """Report which optional local runtimes are importable, without importing them."""
    report: dict[str, bool] = {}
    for name in OPTIONAL_MODULES:
        try:
            report[name] = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):  # broken/partial install or __spec__ = None
            report[name] = False
    return report


def _pcm16_to_wav(samples: bytes, sample_rate: int) -> bytes:
    """Wrap mono 16-bit PCM in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(samples)
    return buffer.getvalue()


def _floats_to_pcm16(audio) -> bytes:
    """Convert a float/int sample sequence to mono 16-bit PCM."""
    import array

    if hasattr(audio, "tolist"):  # numpy array without importing numpy
        audio = audio.tolist()
    if audio and isinstance(audio[0], (list, tuple)):  # (channels, frames) -> first channel
        audio = audio[0]
    pcm = array.array("h")
    for value in audio:
        value = float(value)
        if -1.0 <= value <= 1.0:  # normalised float waveform
            value *= 32767
        pcm.append(max(-32768, min(32767, int(value))))
    return pcm.tobytes()


class FasterWhisperSTT:
    """On-device STT through faster-whisper (CTranslate2, MIT).

    ``model_factory`` is a test/embedding seam: a zero-argument callable that
    returns an object with a faster-whisper compatible ``transcribe`` method.
    """

    def __init__(
        self,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
        model_factory: Callable[[], object] | None = None,
    ) -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._model_factory = model_factory
        self._model = None

    def _get_model(self):
        if self._model is None:
            if self._model_factory is not None:
                self._model = self._model_factory()
            else:
                try:
                    from faster_whisper import WhisperModel
                except ImportError as exc:
                    raise RuntimeError(
                        "faster-whisper is not installed (pip install dirgha-savvy[voice-local])"
                    ) from exc
                self._model = WhisperModel(
                    self.model_size, device=self.device, compute_type=self.compute_type
                )
        return self._model

    def _run(self, audio: bytes, **options) -> str:
        model = self._get_model()
        source = io.BytesIO(audio) if isinstance(audio, bytes) else audio
        result = model.transcribe(source, **options)
        if isinstance(result, tuple):  # faster-whisper: (segments, info)
            segments = result[0]
            text = "".join(getattr(segment, "text", str(segment)) for segment in segments)
        else:  # injected fake may return plain text
            text = str(result)
        return text.strip()

    def transcribe(self, audio: bytes) -> str:
        """Full transcription of an audio buffer."""
        return self._run(audio)

    def transcribe_partial(self, audio: bytes) -> str:
        """Low-latency greedy decode for streaming; same model instance."""
        return self._run(audio, beam_size=1, best_of=1, condition_on_previous_text=False)


class OpenWakeWord:
    """Local wake-word detection through openWakeWord (Apache-2.0)."""

    def __init__(self, model_names: tuple[str, ...] = ("hey_jarvis",), threshold: float = 0.5) -> None:
        self.model_names = tuple(model_names)
        self.threshold = threshold
        self._model = None

    def _load(self):
        try:
            import numpy
            from openwakeword.model import Model
        except ImportError as exc:
            raise RuntimeError(
                "openWakeWord is not installed (pip install dirgha-savvy[voice-local])"
            ) from exc
        if self._model is None:
            self._model = Model(wakeword_models=list(self.model_names))
        return numpy

    def detect(self, pcm16: bytes) -> bool:
        """True when any configured wake word scores above the threshold."""
        numpy = self._load()
        scores = self._model.predict(numpy.frombuffer(pcm16, dtype=numpy.int16))
        return max(scores.values(), default=0.0) >= self.threshold


class PhononTTS:
    """Gradium Phonon TTS through the transformers text-to-speech pipeline.

    Only permissive checkpoints are constructible here: 40M multilingual
    Phonon weights are CC-BY-NC-4.0 and are refused with ``ValueError``.
    """

    #: Non-commercial checkpoint prefixes refused by Savvy core.
    REFUSED_NONCOMMERCIAL = ("gradium/phonon-40m",)

    def __init__(self, model_id: str = "gradium/phonon-31m-en") -> None:
        for refused in self.REFUSED_NONCOMMERCIAL:
            if model_id.startswith(refused):
                raise ValueError(
                    f"{model_id} is CC-BY-NC-4.0 (non-commercial) and refused by Savvy core; "
                    "use gradium/phonon-31m-en or supply NC weights outside core under your own licence"
                )
        self.model_id = model_id
        self._pipe = None

    def _pipeline(self):
        if self._pipe is None:
            try:
                from transformers import pipeline
            except ImportError as exc:
                raise RuntimeError("phonon runtime not installed (see voice-phonon extra)") from exc
            self._pipe = pipeline("text-to-speech", model=self.model_id)
        return self._pipe

    def synthesize(self, text: str) -> bytes:
        output = self._pipeline()(text)
        if isinstance(output, dict):
            audio = output.get("audio")
            sample_rate = int(output.get("sampling_rate", 16000))
        else:
            audio, sample_rate = output, 16000
        return _pcm16_to_wav(_floats_to_pcm16(audio), sample_rate)


class PiperTTS:
    """Fast local neural TTS through Piper (MIT)."""

    def __init__(self, voice_path: str) -> None:
        self.voice_path = voice_path
        self._voice = None

    def _load(self):
        if self._voice is None:
            try:
                from piper.voice import PiperVoice
            except ImportError as exc:
                raise RuntimeError("piper is not installed (pip install piper-tts)") from exc
            self._voice = PiperVoice.load(self.voice_path)
        return self._voice

    def synthesize(self, text: str) -> bytes:
        voice = self._load()
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            voice.synthesize(text, wav)
        return buffer.getvalue()
