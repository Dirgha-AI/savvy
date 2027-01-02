"""On-device streaming STT via Telegram TinyASR (Apache-2.0) through its C API.

TinyASR ships INT4 Zipformer models (~30-38 MiB per language pack, 75 languages)
with native streaming partials, committed words, Silero VAD and an end-of-turn
head. ``TinyAsrSTT`` runs the accurate full-context pass over WAV files or PCM16
buffers (and plugs into ``SpokenApprover`` as a ``listen`` helper); ``TinyAsrStream``
wraps a live session and emits ``partial``/``final``/``eou`` dicts shaped for
``DuplexShell`` and spoken turn loops. Only committed words ever become ``final``.

The shared library is loaded lazily with ctypes (set ``SAVVY_TINYASR_LIB``) and
the unpacked ``.tzf`` model and ``silero_vad.onnx`` paths come from constructor
arguments or ``SAVVY_TINYASR_MODEL`` / ``SAVVY_TINYASR_VAD``. An ``api`` object
may be injected in tests so unit tests never load native code or model files.
"""
from __future__ import annotations

import array
import ctypes
import ctypes.util
import json
import os
import sys
import threading
import wave
from pathlib import Path
from typing import Any

from .voice import TINYASR, BackendInfo
from .voice_backends import VoiceBackendError

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 8000  # 0.5 s of 16 kHz audio per file push
LIB_HINT = (
    "build dkaraush/tinyasr as a shared library (`cargo rustc --release "
    "--features c-api --lib -- --crate-type cdylib` in a tinyasr checkout, then "
    "copy target/release/deps/libtinyasr-*.so) and set SAVVY_TINYASR_LIB"
)
MODEL_HINT = (
    "download an INT4 pack and Silero VAD from huggingface.co/TelegramMessenger/TinyASR, "
    "gunzip them (gzip -dk models/en-ru-uk.tzf.gz models/silero_vad.onnx.gz) and set "
    "SAVVY_TINYASR_MODEL and SAVVY_TINYASR_VAD to the unpacked files"
)


def pcm16_to_floats(pcm16: bytes) -> array.array:
    """Convert little-endian mono 16-bit PCM bytes to float32 samples in [-1, 1]."""
    raw = bytes(pcm16)
    if len(raw) % 2:
        raise ValueError("PCM16 audio must contain an even number of bytes")
    ints = array.array("h")
    ints.frombytes(raw)
    if sys.byteorder != "little":
        ints.byteswap()
    return array.array("f", (value / 32768.0 for value in ints))


def join_words(words: list | tuple) -> str:
    """Join TinyASR word objects (or strings), honouring each word's ``join`` flag."""
    out = ""
    for word in words or ():
        if isinstance(word, dict):
            text = str(word.get("text") or "")
            join = bool(word.get("join"))
        else:
            text, join = str(word or ""), False
        if not text:
            continue
        if out and not join:
            out += " "
        out += text
    return out.strip()


def _clean_final(text: str) -> str:
    while text.endswith("..."):
        text = text[:-3].rstrip()
    return text


def _as_float_array(floats) -> array.array:
    if isinstance(floats, array.array) and floats.typecode == "f":
        return floats
    return array.array("f", floats)


class _TinyAsrCApi:
    """ctypes binding to ``include/tinyasr.h`` (version 10)."""

    def __init__(self, lib_path: str | None = None) -> None:
        explicit = lib_path or os.environ.get("SAVVY_TINYASR_LIB")
        candidates = [explicit] if explicit else []
        found = ctypes.util.find_library("tinyasr")
        if found:
            candidates.append(found)
        candidates.extend(("libtinyasr.so", "libtinyasr.dylib", "tinyasr.dll"))
        cdll = None
        for candidate in candidates:
            if not candidate:
                continue
            try:
                cdll = ctypes.CDLL(candidate)
                break
            except OSError:
                continue
        if cdll is None:
            raise VoiceBackendError(f"tinyasr shared library not found ({explicit or 'SAVVY_TINYASR_LIB'}); {LIB_HINT}")
        self._cdll = cdll
        self._bind()

    def _bind(self) -> None:
        vp, cp, sz = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t
        signatures = (
            ("tinyasr_version", [], ctypes.c_uint32),
            ("tinyasr_load_file", [cp, cp, cp, sz], vp),
            ("tinyasr_free", [vp], None),
            ("tinyasr_set_threads", [vp, ctypes.c_uint32], None),
            ("tinyasr_lang_count", [vp], ctypes.c_uint32),
            ("tinyasr_lang", [vp, ctypes.c_uint32], cp),
            ("tinyasr_session_new", [vp, cp, vp, ctypes.c_uint32, ctypes.c_int, cp, sz], vp),
            ("tinyasr_session_push", [vp, vp, sz], cp),
            ("tinyasr_session_finish", [vp], cp),
            ("tinyasr_session_set_context", [vp, cp, cp, cp, ctypes.c_float], None),
            ("tinyasr_session_free", [vp], None),
            ("tinyasr_file_new", [vp, cp, ctypes.c_uint32, cp, sz], vp),
            ("tinyasr_file_set_context", [vp, cp, cp, cp, ctypes.c_float], None),
            ("tinyasr_file_push", [vp, vp, sz], None),
            ("tinyasr_file_finish", [vp], None),
            ("tinyasr_file_next", [vp], cp),
            ("tinyasr_file_free", [vp], None),
        )
        for name, argtypes, restype in signatures:
            fn = getattr(self._cdll, name, None)
            if fn is None:
                raise VoiceBackendError(f"tinyasr library is missing symbol {name}; {LIB_HINT}")
            fn.argtypes = list(argtypes)
            fn.restype = restype

    @staticmethod
    def _err(buf) -> str:
        return (buf.value or b"").decode("utf-8", "replace") or "unknown tinyasr error"

    @staticmethod
    def _decode(raw: bytes | None) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise VoiceBackendError("tinyasr returned malformed JSON") from exc

    @staticmethod
    def _events(raw: bytes | None) -> list[dict]:
        data = _TinyAsrCApi._decode(raw) or []
        if not isinstance(data, list):
            raise VoiceBackendError("tinyasr returned a non-array event payload")
        return [item for item in data if isinstance(item, dict)]

    @staticmethod
    def _context_args(context: tuple | None) -> tuple:
        if not context:
            return (None, None, None, 0.0)
        title, description, caption, score = context
        enc = lambda value: str(value).encode("utf-8") if value else None  # noqa: E731
        return (enc(title), enc(description), enc(caption), float(score))

    def load_model(self, model_path: str, vad_path: str, threads: int) -> int:
        err = ctypes.create_string_buffer(512)
        handle = self._cdll.tinyasr_load_file(
            model_path.encode("utf-8"), vad_path.encode("utf-8"), err, 512)
        if not handle:
            raise VoiceBackendError(f"tinyasr could not load model {model_path!r}: {self._err(err)}")
        self._cdll.tinyasr_set_threads(handle, max(0, int(threads)))
        return handle

    def free_model(self, model: int) -> None:
        self._cdll.tinyasr_free(model)

    def languages(self, model: int) -> list[str]:
        return [self._cdll.tinyasr_lang(model, i).decode("utf-8", "replace")
                for i in range(self._cdll.tinyasr_lang_count(model))
                if self._cdll.tinyasr_lang(model, i)]

    def session_new(self, model: int, language: str) -> int:
        err = ctypes.create_string_buffer(512)
        session = self._cdll.tinyasr_session_new(
            model, language.encode("utf-8"), None, 0, 0, err, 512)
        if not session:
            raise VoiceBackendError(f"tinyasr could not start a {language!r} session: {self._err(err)}")
        return session

    def session_push(self, session: int, floats) -> list[dict]:
        arr = _as_float_array(floats)
        if not len(arr):
            return []
        buf = (ctypes.c_float * len(arr)).from_buffer(arr)
        return self._events(self._cdll.tinyasr_session_push(session, buf, len(arr)))

    def session_finish(self, session: int) -> list[dict]:
        return self._events(self._cdll.tinyasr_session_finish(session))

    def session_set_context(self, session: int, context: tuple | None) -> None:
        self._cdll.tinyasr_session_set_context(session, *self._context_args(context))

    def session_free(self, session: int) -> None:
        self._cdll.tinyasr_session_free(session)

    def file_new(self, model: int, language: str, beam: int, context: tuple | None) -> int:
        err = ctypes.create_string_buffer(512)
        handle = self._cdll.tinyasr_file_new(model, language.encode("utf-8"), int(beam), err, 512)
        if not handle:
            raise VoiceBackendError(f"tinyasr could not start file pass ({language!r}): {self._err(err)}")
        if context:
            self._cdll.tinyasr_file_set_context(handle, *self._context_args(context))
        return handle

    def file_push(self, handle: int, floats) -> None:
        arr = _as_float_array(floats)
        if len(arr):
            buf = (ctypes.c_float * len(arr)).from_buffer(arr)
            self._cdll.tinyasr_file_push(handle, buf, len(arr))

    def file_next(self, handle: int) -> list[dict] | None:
        return self._decode(self._cdll.tinyasr_file_next(handle))

    def file_finish(self, handle: int) -> None:
        self._cdll.tinyasr_file_finish(handle)

    def file_free(self, handle: int) -> None:
        self._cdll.tinyasr_file_free(handle)


def _read_wav_pcm16(wav_path: str) -> bytes:
    try:
        with wave.open(str(wav_path), "rb") as wav:
            shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
            if shape != (1, 2, SAMPLE_RATE):
                raise VoiceBackendError(
                    f"expected a 16 kHz mono 16-bit PCM WAV at {wav_path!r}; got "
                    f"{shape[2]} Hz, {shape[0]} channel(s), {shape[1] * 8}-bit")
            return wav.readframes(wav.getnframes())
    except (OSError, wave.Error) as exc:
        raise VoiceBackendError(f"cannot read WAV {wav_path!r}: {exc}") from exc


class TinyAsrSTT:
    """On-device full-context TinyASR transcription (batch, second-pass quality)."""

    info: BackendInfo = TINYASR

    def __init__(self, model_path: str | None = None, vad_path: str | None = None,
                 language: str = "en", *, lib_path: str | None = None, threads: int = 2,
                 beam: int = 0, context: tuple | None = None,
                 api: Any | None = None) -> None:
        lang = str(language or "").strip()
        if not lang or "," in lang:
            raise ValueError(f"tinyasr takes one language code (e.g. 'en'), got {language!r}")
        self.language = lang
        self.model_path = str(model_path or os.environ.get("SAVVY_TINYASR_MODEL", ""))
        self.vad_path = str(vad_path or os.environ.get("SAVVY_TINYASR_VAD", ""))
        self.lib_path = lib_path
        self.threads = int(threads)
        self.beam = int(beam)
        self.context = context
        self._api = api
        self._model = None
        self._open_sessions: set[int] = set()
        self._lock = threading.RLock()

    def _ensure_loaded(self):
        with self._lock:
            if self._model is not None:
                return self._model
            if self._api is None:
                self._api = _TinyAsrCApi(self.lib_path)
            for label, path in (("model", self.model_path), ("VAD", self.vad_path)):
                if not path or not Path(path).is_file():
                    raise VoiceBackendError(f"tinyasr {label} file not found: {path!r}; {MODEL_HINT}")
            self._model = self._api.load_model(self.model_path, self.vad_path, self.threads)
            return self._model

    def _open_session(self) -> int:
        model = self._ensure_loaded()
        session = self._api.session_new(model, self.language)
        self._open_sessions.add(session)
        return session

    def _free_session(self, session: int) -> None:
        self._open_sessions.discard(session)
        self._api.session_free(session)

    def close(self) -> None:
        """Free the loaded model and its worker threads; idempotent.

        Any live ``TinyAsrStream`` must be finished or closed first: freeing the
        model under an open native session would leave the handle dangling.
        """
        with self._lock:
            if self._open_sessions:
                raise VoiceBackendError(
                    f"cannot close tinyasr model while {len(self._open_sessions)} "
                    "stream session(s) are open; finish or close the stream first")
            model, self._model = self._model, None
            if model is not None and self._api is not None:
                self._api.free_model(model)

    def __enter__(self) -> "TinyAsrSTT":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @property
    def languages(self) -> list[str]:
        with self._lock:
            model = self._ensure_loaded()
            return self._api.languages(model)

    def transcribe(self, wav_path: str) -> str:
        """Transcribe a 16 kHz mono 16-bit PCM WAV path and return plain text."""
        return self.transcribe_pcm16(_read_wav_pcm16(wav_path))

    def transcribe_pcm16(self, pcm16: bytes) -> str:
        """Transcribe mono 16 kHz PCM16 bytes in memory (higher-accuracy file pass)."""
        floats = pcm16_to_floats(pcm16)
        with self._lock:
            model = self._ensure_loaded()
            handle = self._api.file_new(model, self.language, self.beam, self.context)
            words: list = []
            try:
                for offset in range(0, len(floats), CHUNK_SAMPLES):
                    self._api.file_push(handle, floats[offset:offset + CHUNK_SAMPLES])
                    while True:
                        batch = self._api.file_next(handle)
                        if not batch:
                            break
                        if isinstance(batch, list):
                            words.extend(batch)
                self._api.file_finish(handle)
                while True:
                    batch = self._api.file_next(handle)
                    if not batch:
                        break
                    if isinstance(batch, list):
                        words.extend(batch)
            finally:
                self._api.file_free(handle)
            return join_words(words)


class TinyAsrStream:
    """Live TinyASR session emitting ``partial``, ``final`` and ``eou`` event dicts.

    Committed words are only emitted as ``final`` after a high-confidence end-of-turn
    (`eou.p >= eou_threshold`) commit or on ``finish()``. ``partial`` events combine
    committed words with the current open tail and are never emitted as final.
    """

    def __init__(self, stt: TinyAsrSTT, *, eou_threshold: float = 0.5) -> None:
        if not 0.0 < float(eou_threshold) < 1.0:
            raise ValueError("eou_threshold must be between 0 and 1")
        self.stt = stt
        self.eou_threshold = float(eou_threshold)
        self._session = None
        self._closed = False
        self._committed: list = []
        self._tail: list = []
        self._eou_pending = False
        self._last_partial = ""

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("tinyasr stream is closed")
        if self._session is None:
            self._session = self.stt._open_session()
            if self.stt.context:
                self.stt._api.session_set_context(self._session, self.stt.context)

    def push(self, pcm16: bytes) -> list[dict]:
        floats = pcm16_to_floats(pcm16)
        with self.stt._lock:
            self._ensure_open()
            events = self.stt._api.session_push(self._session, floats) if len(floats) else []
            return self._process(events, finishing=False)

    def _process(self, events: list[dict], *, finishing: bool) -> list[dict]:
        out: list[dict] = []
        commits: list = []
        tail = None
        eou_high = False
        for ev in events:
            kind = ev.get("type")
            if kind == "commit":
                words = ev.get("words")
                if isinstance(words, list):
                    commits.extend(words)
            elif kind == "partial":
                tail = list(ev.get("open") or []) + list(ev.get("tail") or [])
            elif kind == "eou":
                p = float(ev.get("p") or 0.0)
                out.append({"type": "eou", "p": p})
                if p >= self.eou_threshold:
                    eou_high = True
            elif kind == "replace":
                commits = list(ev.get("words") or [])
                tail = []
        if finishing or (eou_high or self._eou_pending) and commits:
            text = _clean_final(join_words(self._committed + commits or (tail or [])))
            self._committed, self._tail, self._eou_pending, self._last_partial = [], [], False, ""
            if text:
                out.append({"type": "final", "text": text})
            return out
        self._committed.extend(commits)
        if tail is not None:
            self._tail = tail
        self._eou_pending = self._eou_pending or eou_high
        partial = _clean_final(join_words(self._committed + self._tail)) if (self._committed or self._tail) else ""
        if partial and partial != self._last_partial:
            self._last_partial = partial
            out.append({"type": "partial", "text": partial})
        return out

    def finish(self) -> list[dict]:
        with self.stt._lock:
            if self._closed or self._session is None:
                self._closed = True
                return []
            try:
                return self._process(self.stt._api.session_finish(self._session), finishing=True)
            finally:
                self.stt._free_session(self._session)
                self._session = None
                self._closed = True

    def close(self) -> None:
        with self.stt._lock:
            if self._session is not None:
                self.stt._free_session(self._session)
                self._session = None
            self._closed = True


__all__ = ["SAMPLE_RATE", "TinyAsrSTT", "TinyAsrStream", "join_words", "pcm16_to_floats"]
