"""Lazy voice backends: nothing heavy is imported at module import.

faster-whisper, openWakeWord, piper and the Phonon runtime (transformers)
are imported inside the methods that need them. A missing runtime raises
VoiceBackendError naming the backend and the pip extra that installs it.

Licence policy: default is the Apache-2.0 Phonon 31M English model;
gradium/phonon-40m-* checkpoints are CC-BY-NC-4.0 and are refused unless
allow_nc=True (user-supplied weights under the user's own licence).
"""
from __future__ import annotations

import array
import wave

from .voice import (
    COSYVOICE,
    FASTER_WHISPER,
    OPENWAKEWORD,
    PHONON_31M_EN,
    PHONON_40M_NC,
    PIPER,
    REGISTRY,
    BackendInfo,
)


class VoiceBackendError(RuntimeError):
    """A voice backend cannot run: missing runtime or refused licence.

    Messages name the backend and the pip extra that installs it, or the
    licence that blocks it.
    """


def _missing_dependency(runtime: str, backend_id: str, install: str) -> VoiceBackendError:
    return VoiceBackendError(f"{runtime} not installed ({backend_id}); pip install {install}")


def _flatten_audio(samples) -> list[float]:
    """Flatten a tensor/array/nested sequence waveform into one list of floats."""
    if hasattr(samples, "reshape"):
        try:
            samples = samples.reshape(-1)
        except Exception:  # pragma: no cover - exotic array types
            pass
    if hasattr(samples, "tolist"):
        samples = samples.tolist()
    if not isinstance(samples, (list, tuple)):
        return [float(samples)]
    flat: list[float] = []
    for item in samples:
        if isinstance(item, (list, tuple)) or hasattr(item, "tolist"):
            flat.extend(_flatten_audio(item))
        else:
            flat.append(float(item))
    return flat


def _write_wav(path: str, samples, sample_rate: int) -> None:
    """Write mono 16-bit PCM to ``path`` (no numpy/soundfile needed)."""
    if hasattr(samples, "tolist"):  # numpy array without importing numpy
        samples = samples.tolist()
    pcm = array.array("h")
    for value in samples:
        value = float(value)
        if -1.0 <= value <= 1.0:  # normalised float waveform
            value *= 32767
        pcm.append(max(-32768, min(32767, int(value))))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())


class FasterWhisperSTT:
    """On-device STT through faster-whisper (MIT, CTranslate2).

    The runtime and the model are created on first transcription, never at
    import time.
    """

    info: BackendInfo = FASTER_WHISPER

    def __init__(
        self,
        model_size: str = "small",
        device: str = "cpu",
        compute_type: str = "int8",
    ) -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._model = None

    def _get_model(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise _missing_dependency(
                    "faster-whisper", FASTER_WHISPER.backend_id, "dirgha-savvy[voice-local]"
                ) from exc
            self._model = WhisperModel(
                self.model_size, device=self.device, compute_type=self.compute_type
            )
        return self._model

    def transcribe(self, audio_path: str) -> str:
        """Transcribe an audio file and return the stripped text."""
        result = self._get_model().transcribe(audio_path)
        segments = result[0] if isinstance(result, tuple) else result
        return "".join(getattr(segment, "text", str(segment)) for segment in segments).strip()


class OpenWakeWord:
    """Local wake-word detection through openWakeWord (Apache-2.0)."""

    info: BackendInfo = OPENWAKEWORD

    def __init__(self, threshold: float = 0.5) -> None:
        self.threshold = threshold
        self._model = None

    def _get_model(self):
        if self._model is None:
            try:
                from openwakeword.model import Model
            except ImportError as exc:
                raise _missing_dependency(
                    "openWakeWord", OPENWAKEWORD.backend_id, "dirgha-savvy[voice-local]"
                ) from exc
            self._model = Model()
        return self._model

    def detect(self, frame: bytes) -> bool:
        """True when any wake-word score in ``frame`` reaches the threshold."""
        scores = self._get_model().predict(frame)
        return max(scores.values(), default=0.0) >= self.threshold


class PiperTTS:
    """Fast local neural TTS through Piper (MIT)."""

    info: BackendInfo = PIPER

    def __init__(self, voice: str = "en_US-lessac-medium") -> None:
        self.voice = voice
        self._voice = None

    def _get_voice(self):
        if self._voice is None:
            try:
                from piper.voice import PiperVoice
            except ImportError as exc:
                raise _missing_dependency("piper", PIPER.backend_id, "piper-tts") from exc
            self._voice = PiperVoice.load(self.voice)
        return self._voice

    def synthesize(self, text: str, out_path: str) -> None:
        """Synthesize ``text`` into a WAV file at ``out_path``."""
        voice = self._get_voice()
        with wave.open(out_path, "wb") as wav:
            voice.synthesize(text, wav)


class PhononTTS:
    """Gradium Phonon TTS through the transformers auto classes.

    Only permissive checkpoints are accepted by default: 40M multilingual
    Phonon weights are CC-BY-NC-4.0 and are refused unless the caller passes
    ``allow_nc=True``, which asserts the weights are user-supplied and the
    user takes the licence on.
    """

    #: Non-commercial checkpoint prefix.
    NC_PREFIX = "gradium/phonon-40m"

    def __init__(self, model_id: str = "gradium/phonon-31m-en", allow_nc: bool = False) -> None:
        if model_id.startswith(self.NC_PREFIX) and not allow_nc:
            raise VoiceBackendError(
                f"{model_id} is CC-BY-NC-4.0 (non-commercial) and refused by Savvy core; "
                "use gradium/phonon-31m-en, or pass allow_nc=True for user-supplied "
                "weights under your own licence (runtime: dirgha-savvy[voice-phonon])"
            )
        self.model_id = model_id
        self.allow_nc = allow_nc
        self._pipe = None

    @property
    def info(self) -> BackendInfo:
        return PHONON_40M_NC if self.model_id.startswith(self.NC_PREFIX) else PHONON_31M_EN

    def _get_pipeline(self):
        """Load ``(processor, model)`` once, through the transformers auto classes."""
        if self._pipe is None:
            try:
                from transformers import AutoModelForTextToWaveform, AutoProcessor
            except ImportError as exc:
                raise _missing_dependency(
                    "phonon runtime", self.model_id, "dirgha-savvy[voice-phonon]"
                ) from exc
            try:
                processor = AutoProcessor.from_pretrained(self.model_id)
                model = AutoModelForTextToWaveform.from_pretrained(self.model_id)
            except Exception as exc:
                raise VoiceBackendError(
                    f"cannot load Phonon processor or model {self.model_id!r} "
                    f"({self.info.backend_id}); check the checkpoint is available locally, "
                    "or pip install dirgha-savvy[voice-phonon]"
                ) from exc
            self._pipe = (processor, model)
        return self._pipe

    def _sample_rate(self, processor, output=None) -> int:
        if isinstance(output, dict) and output.get("sampling_rate"):
            return int(output["sampling_rate"])
        extractor = getattr(processor, "feature_extractor", None)
        rate = getattr(extractor, "sampling_rate", None)
        return int(rate) if rate else 24000

    def synthesize(self, text: str, out_path: str) -> None:
        """Synthesize ``text`` into a WAV file at ``out_path``."""
        processor, model = self._get_pipeline()
        # The processor demands a chat-rendered prompt holding the audio BOS position.
        messages = [{"role": "user", "content": text}]
        inputs = processor.apply_chat_template(
            messages,
            tokenize=True,
            return_dict=True,
            add_generation_prompt=True,
            return_tensors="pt",
        )
        output = model.generate(**inputs)
        if isinstance(output, dict) and "audio" in output:
            audio = output["audio"]
            sample_rate = self._sample_rate(processor, output)
        else:
            latents = getattr(output, "audio_latents", None)
            latents_mask = getattr(output, "audio_latents_mask", None)
            if latents is None and isinstance(output, (list, tuple)) and output:
                latents = output[0]
            if latents is None:
                raise VoiceBackendError(
                    f"Phonon model {self.model_id!r} returned no audio latents "
                    f"({type(output).__name__})"
                )
            audio = processor.decode(latents, latents_mask)
            sample_rate = self._sample_rate(processor)
        _write_wav(out_path, _flatten_audio(audio), sample_rate)


def resolve_tts(requested_id: str | None, allow_nc: bool = False) -> BackendInfo:
    """Resolve a TTS id under the licence policy.

    ``None`` selects the Apache-2.0 Phonon 31M English default. A 40M
    Phonon id is refused unless ``allow_nc`` is set (CC-BY-NC-4.0 weights
    are user-supplied under the user's own licence).
    """
    if requested_id is None:
        return PHONON_31M_EN
    key = requested_id.strip().lower()
    if key.startswith("gradium/phonon-40m") or key.startswith("phonon-40m"):
        if not allow_nc:
            raise VoiceBackendError(
                f"{requested_id} is CC-BY-NC-4.0 (non-commercial) and refused by Savvy core; "
                "pass allow_nc=True with user-supplied weights under your own licence "
                "(runtime: dirgha-savvy[voice-phonon])"
            )
        return PHONON_40M_NC
    if key.startswith("gradium/phonon-31m") or key.startswith("phonon-31m"):
        return PHONON_31M_EN
    if key.startswith("rhasspy/piper") or key == "piper":
        return PIPER
    if key.startswith("qwenaudio/cosyvoice") or key == "cosyvoice":
        return COSYVOICE
    for info in REGISTRY.values():
        if info.kind == "tts" and info.backend_id.lower() == key:
            return info
    raise VoiceBackendError(
        f"unknown TTS backend {requested_id!r}; install one with dirgha-savvy[voice-local] "
        "(STT/wake) or dirgha-savvy[voice-phonon] (Phonon TTS)"
    )
