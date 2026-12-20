"""Offline voice loop: wake word -> VAD -> streaming STT -> action -> read-back.

Every stage is an injectable adapter, so the loop runs with deterministic
fakes in tests and with on-device runtimes in a product. No network module is
imported here and no socket is ever opened: optional local runtimes are
imported lazily by :func:`load_local_adapter`, which can only reach the
on-device adapters in :mod:`savvy.voice_local`.

The state machine is ``idle -> listening -> thinking -> speaking``, with
``interrupted`` entered on barge-in. Barge-in stops read-back, drops queued
utterances and calls the injected ``cancel_action`` hook so an in-flight model
call or executor step can be cancelled too. This loop assumes the frames it
sees are what the user said, not speaker echo: acoustic echo cancellation is
the embedder's job.

A missing backend never fakes a feature: the null adapters raise
``VoiceBackendError`` naming the pip extra, the loop records the failure in
``errors`` / ``last_error`` and returns to idle without advancing the turn.
"""
from __future__ import annotations

import array
import importlib
import statistics
import sys
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Protocol

from .voice_backends import VoiceBackendError


class Clock(Protocol):
    """Monotonic millisecond clock; inject a fake for deterministic latency."""

    def now_ms(self) -> int: ...


class WakeWord(Protocol):
    """Wake-word detector: one audio frame in, one boolean out."""

    def detect(self, frame: bytes) -> bool: ...


class VAD(Protocol):
    """Voice-activity detector: one audio frame in, one boolean out."""

    def is_speech(self, frame: bytes) -> bool: ...


class StreamingSTT(Protocol):
    """Streaming recognizer: partials while speaking, one final at the end."""

    def feed(self, frame: bytes) -> str: ...

    def finalize(self) -> str: ...

    def reset(self) -> None: ...


class TTS(Protocol):
    def synthesize(self, text: str) -> bytes: ...


class Player(Protocol):
    """Audio playback; ``play`` may return while the audio is still playing."""

    def play(self, audio: bytes) -> None: ...

    def stop(self) -> None: ...

    def is_playing(self) -> bool: ...


class Planner(Protocol):
    """The action half of a turn: an intent in, a short reply to read back out."""

    def plan(self, intent: str) -> str: ...


class SystemClock:
    """Monotonic wall clock in milliseconds."""

    def now_ms(self) -> int:
        return int(time.monotonic() * 1000)


class EnergyVAD:
    """Stdlib energy gate: mean absolute PCM16 amplitude over ``threshold``.

    Not a model: a cheap, deterministic speech/silence split for mono 16-bit
    frames. An odd trailing byte is ignored and big-endian hosts byteswap, so
    the same frame scores the same on every platform.
    """

    def __init__(self, threshold: float = 500.0) -> None:
        if threshold < 0:
            raise ValueError("threshold must be >= 0")
        self.threshold = threshold

    def is_speech(self, frame: bytes) -> bool:
        usable = len(frame) - (len(frame) % 2)
        if usable <= 0:
            return False
        samples = array.array("h")
        samples.frombytes(bytes(frame[:usable]))
        if sys.byteorder != "little":
            samples.byteswap()
        energy = sum(abs(sample) for sample in samples) / len(samples)
        return energy >= self.threshold


class NullWakeWord:
    """Fail-closed placeholder: no wake-word runtime is installed."""

    def detect(self, frame: bytes) -> bool:
        raise VoiceBackendError(
            "no wake-word backend configured; pip install dirgha-savvy[voice-local] "
            "(openWakeWord) or inject a detector"
        )


class NullVAD:
    """Fail-closed placeholder: no voice-activity detector is configured."""

    def is_speech(self, frame: bytes) -> bool:
        raise VoiceBackendError("no VAD configured; inject one (EnergyVAD is built in)")


class NullStreamingSTT:
    """Fail-closed placeholder: no streaming recognizer is installed."""

    def feed(self, frame: bytes) -> str:
        raise VoiceBackendError(
            "no streaming STT backend configured; pip install dirgha-savvy[voice-local] "
            "(faster-whisper) or inject a recognizer"
        )

    def finalize(self) -> str:
        raise VoiceBackendError(
            "no streaming STT backend configured; pip install dirgha-savvy[voice-local] "
            "(faster-whisper) or inject a recognizer"
        )

    def reset(self) -> None:
        return None


class NullTTS:
    """Fail-closed placeholder: no speech synthesizer is installed."""

    def synthesize(self, text: str) -> bytes:
        raise VoiceBackendError(
            "no TTS backend configured; pip install dirgha-savvy[voice-phonon] "
            "or inject a synthesizer"
        )


class NullPlayer:
    """Fail-closed placeholder: no audio player is configured."""

    def play(self, audio: bytes) -> None:
        raise VoiceBackendError("no audio player configured; inject one")

    def stop(self) -> None:
        return None

    def is_playing(self) -> bool:
        return False


class NullPlanner:
    """Fail-closed placeholder: no action/planner is configured."""

    def plan(self, intent: str) -> str:
        raise VoiceBackendError("no planner configured; inject one")


#: On-device adapters that may be imported lazily:
#: ``kind/name -> (module, class, pip extra)``. Only modules in this package
#: are listed, so the lazy path can never reach a network client.
LOCAL_ADAPTERS: dict[str, tuple[str, str, str]] = {
    "wake/openwakeword": ("savvy.voice_local", "OpenWakeWord", "dirgha-savvy[voice-local]"),
    "stt/faster-whisper": ("savvy.voice_local", "FasterWhisperSTT", "dirgha-savvy[voice-local]"),
    "tts/phonon-31m": ("savvy.voice_local", "PhononTTS", "dirgha-savvy[voice-phonon]"),
    "tts/piper": ("savvy.voice_local", "PiperTTS", "piper-tts"),
}


def local_voice_available() -> dict[str, bool]:
    """Which optional local runtimes are importable, without importing them."""
    from .voice_local import available

    return available()


def load_local_adapter(kind: str, name: str, *args, **kwargs):
    """Create an on-device adapter by ``kind/name``, importing it lazily.

    Only local modules listed in :data:`LOCAL_ADAPTERS` are ever imported.
    A missing runtime surfaces from the adapter's own lazily imported backend
    with the pip extra to install.
    """
    key = f"{kind}/{name}"
    entry = LOCAL_ADAPTERS.get(key)
    if entry is None:
        available = ", ".join(sorted(LOCAL_ADAPTERS)) or "(none)"
        raise VoiceBackendError(f"unknown local adapter {key!r}; available: {available}")
    module_name, class_name, hint = entry
    module = importlib.import_module(module_name)
    factory = getattr(module, class_name)
    try:
        return factory(*args, **kwargs)
    except ImportError as exc:
        raise VoiceBackendError(
            f"local adapter {key} unavailable: {exc}; pip install {hint}"
        ) from exc


@dataclass
class OfflineLoopConfig:
    """Bounds and barge-in tuning for one offline conversation."""

    #: Return to idle after read-back (True) or keep listening (False).
    wake_required: bool = True
    #: Consecutive non-speech frames that end an utterance.
    silence_frames: int = 2
    #: Shortest partial that can interrupt read-back.
    barge_min_chars: int = 2
    #: Ignore barge-in for this long after playback starts.
    barge_grace_ms: int = 150
    #: Abandon a turn that runs longer than this.
    max_turn_ms: int = 30_000


class LoopState(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    INTERRUPTED = "interrupted"


_INTERRUPTIBLE = (LoopState.THINKING, LoopState.SPEAKING)


class OfflineVoiceLoop:
    """Frame-driven offline conversation loop over injected adapters.

    ``feed`` pushes one audio frame (PCM bytes) through the machine. Latency
    is measured with the injected clock from the first speech frame of a turn
    to the first non-empty partial; ``p50_first_partial_ms`` summarizes the
    samples. ``cancel_action`` is the embedder's hook to cancel in-flight
    work on barge-in. ``close`` releases everything and is idempotent.
    """

    def __init__(
        self,
        wake: WakeWord | None = None,
        vad: VAD | None = None,
        stt: StreamingSTT | None = None,
        tts: TTS | None = None,
        player: Player | None = None,
        planner: Planner | None = None,
        clock: Clock | None = None,
        cancel_action: Callable[[], None] | None = None,
        config: OfflineLoopConfig | None = None,
    ) -> None:
        self.wake = wake if wake is not None else NullWakeWord()
        self.vad = vad if vad is not None else NullVAD()
        self.stt = stt if stt is not None else NullStreamingSTT()
        self.tts = tts if tts is not None else NullTTS()
        self.player = player if player is not None else NullPlayer()
        self.planner = planner if planner is not None else NullPlanner()
        self.clock = clock if clock is not None else SystemClock()
        self.cancel_action = cancel_action
        self.config = config if config is not None else OfflineLoopConfig()

        self.state = LoopState.IDLE
        self.errors = 0
        self.last_error: str | None = None

        self._history: list[LoopState] = [LoopState.IDLE]
        self._latencies: list[int] = []
        self._turns = 0
        self._barge_ins = 0
        self._queued: list[str] = []
        self._closed = False

        self._turn_start_ms: int | None = None
        self._speech_start_ms: int | None = None
        self._first_partial_ms: int | None = None
        self._speak_start_ms: int | None = None
        self._partial = ""
        self._silence = 0

    # -- public API -------------------------------------------------------
    def feed(self, frame: bytes) -> LoopState:
        """Run one audio frame through the loop and return the new state.

        A raising backend fails closed: the turn is abandoned, the error is
        counted in ``errors`` and nothing advances.
        """
        if self._closed:
            raise RuntimeError("voice loop is closed")
        try:
            self._step(frame)
        except Exception as exc:  # fail closed: record, never advance the turn
            self._record_error(exc)
            self._abort_turn()
        return self.state

    def interrupt(self, cause: str = "") -> bool:
        """Barge in: stop read-back and cancel in-flight work.

        Safe to call from another thread (for example a microphone callback)
        while an action runs: it only touches the player, the injected cancel
        hook and enum state. Returns False when there is nothing to interrupt.
        """
        state = self.state
        if self._closed or state not in _INTERRUPTIBLE:
            return False
        self._barge_ins += 1
        self._set_state(LoopState.INTERRUPTED)
        self._queued.clear()
        try:
            self.player.stop()
        except Exception as exc:
            self._record_error(exc)
        if self.cancel_action is not None:
            try:
                self.cancel_action()
            except Exception as exc:
                self._record_error(exc)
        if state is LoopState.SPEAKING and cause:
            # The words that interrupted us begin the next utterance.
            self._partial = cause
            self._silence = 0
            self._speech_start_ms = None
            self._first_partial_ms = None
            self._turn_start_ms = None
        else:
            self._partial = ""
            self._silence = 0
        return True

    def enqueue(self, text: str) -> None:
        """Queue an utterance behind the current read-back; barge-in drops it."""
        self._queued.append(text)

    @property
    def queued(self) -> list[str]:
        return list(self._queued)

    @property
    def state_history(self) -> list[LoopState]:
        return list(self._history)

    @property
    def latency_samples_ms(self) -> list[int]:
        return list(self._latencies)

    @property
    def p50_first_partial_ms(self) -> float | None:
        """Median first-partial latency over recorded samples, or None."""
        if not self._latencies:
            return None
        return float(statistics.median(self._latencies))

    @property
    def turns(self) -> int:
        return self._turns

    @property
    def barge_ins(self) -> int:
        return self._barge_ins

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Release injected resources; idempotent and never raises."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.player.is_playing():
                self.player.stop()
        except Exception:
            pass
        try:
            self.stt.reset()
        except Exception:
            pass
        self._queued.clear()
        self._partial = ""
        self._silence = 0
        self._turn_start_ms = None
        self._speech_start_ms = None
        self._first_partial_ms = None
        self._set_state(LoopState.IDLE)

    def __enter__(self) -> "OfflineVoiceLoop":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- state machine ----------------------------------------------------
    def _step(self, frame: bytes) -> None:
        now = self.clock.now_ms()
        if self.state is LoopState.INTERRUPTED:
            self._set_state(LoopState.LISTENING)
        if self.state is LoopState.IDLE:
            self._idle_frame(frame, now)
        elif self.state is LoopState.SPEAKING:
            self._speaking_frame(frame, now)
        elif self.state is LoopState.LISTENING:
            self._listening_frame(frame, now)
        # THINKING is synchronous: frames fed while an action runs are
        # ignored; barge-in from another thread goes through interrupt().

    def _idle_frame(self, frame: bytes, now: int) -> None:
        if not self.config.wake_required:
            self._begin_turn(now)
            self._listening_frame(frame, now)
        elif self.wake.detect(frame):
            self._begin_turn(now)

    def _begin_turn(self, now: int) -> None:
        self._turns += 1
        self._turn_start_ms = now
        self._speech_start_ms = None
        self._first_partial_ms = None
        self._partial = ""
        self._silence = 0
        self.stt.reset()
        self._set_state(LoopState.LISTENING)

    def _listening_frame(self, frame: bytes, now: int) -> None:
        if self._turn_start_ms is None:
            self._turn_start_ms = now
        if now - self._turn_start_ms > self.config.max_turn_ms:
            self._abort_turn()
            return
        if self.vad.is_speech(frame):
            if self._speech_start_ms is None:
                self._speech_start_ms = now
            self._silence = 0
            partial = self.stt.feed(frame)
            if partial:
                self._partial = partial
                if self._first_partial_ms is None:
                    self._first_partial_ms = max(0, now - self._speech_start_ms)
                    self._latencies.append(self._first_partial_ms)
            return
        self._silence += 1
        if self._silence < self.config.silence_frames:
            return
        if self._speech_start_ms is None:
            self._abort_turn()
        else:
            self._finish_turn()

    def _finish_turn(self) -> None:
        final = (self.stt.finalize() or "").strip()
        if not final:
            final = self._partial.strip()
        if not final:
            self._abort_turn()
            return
        self._set_state(LoopState.THINKING)
        reply = self.planner.plan(final)
        if self.state is not LoopState.THINKING:
            return  # interrupted while the action ran: do not read back
        self._speak(reply)

    def _speak(self, text: str) -> None:
        audio = self.tts.synthesize(text)
        self.player.play(audio)
        self._speak_start_ms = self.clock.now_ms()
        self._partial = ""
        self._silence = 0
        self.stt.reset()
        self._set_state(LoopState.SPEAKING)

    def _speaking_frame(self, frame: bytes, now: int) -> None:
        if not self.player.is_playing():
            if self.config.wake_required:
                self._set_state(LoopState.IDLE)
            else:
                self._begin_turn(now)
            return
        if not self.vad.is_speech(frame):
            return
        partial = self.stt.feed(frame)
        if partial and self._bargeable(partial, now):
            self.interrupt(partial)

    def _bargeable(self, text: str, now: int) -> bool:
        if len(text.strip()) < self.config.barge_min_chars:
            return False
        return (
            self._speak_start_ms is None
            or now - self._speak_start_ms >= self.config.barge_grace_ms
        )

    # -- helpers ----------------------------------------------------------
    def _set_state(self, state: LoopState) -> None:
        if state is self.state:
            return
        self.state = state
        self._history.append(state)

    def _record_error(self, exc: BaseException) -> None:
        self.errors += 1
        self.last_error = f"{type(exc).__name__}: {exc}"

    def _abort_turn(self) -> None:
        self._partial = ""
        self._silence = 0
        self._speech_start_ms = None
        self._first_partial_ms = None
        self._turn_start_ms = None
        try:
            if self.player.is_playing():
                self.player.stop()
        except Exception:
            pass
        try:
            self.stt.reset()
        except Exception:
            pass
        self._set_state(LoopState.IDLE if self.config.wake_required else LoopState.LISTENING)
