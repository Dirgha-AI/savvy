"""Dependency-injected voice loop: STT -> decider -> planner -> TTS.

No audio device, model or network import lives here. The loop is assembled
from small protocols, so it is testable with fakes and embeddable in a product
that injects its own backends. Everything fails closed: a raising backend never
advances the session, the error is counted in ``self.errors`` and the call
returns ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from .decider import RulesDecider
from .session import SessionMachine, SessionState


class STT(Protocol):
    def transcribe_partial(self, audio: bytes) -> str: ...


class Capture(Protocol):
    """Raw microphone capture: a blocking read of PCM bytes."""

    def read(self, nbytes: int) -> bytes: ...


class TTS(Protocol):
    def synthesize(self, text: str) -> bytes: ...


class Planner(Protocol):
    def plan(self, intent: str) -> str: ...


class NullSTT:
    """Fail-closed placeholder: explicitly no microphone, no audio."""

    def transcribe_partial(self, audio: bytes) -> str:
        raise RuntimeError("no STT backend configured (install dirgha-savvy[voice-local] or inject a backend)")


class NullTTS:
    def synthesize(self, text: str) -> bytes:
        raise RuntimeError("no TTS backend configured (default: gradium/phonon-31m-en)")


class NullPlanner:
    def plan(self, intent: str) -> str:
        raise RuntimeError("no planner configured (inject a planner)")


@dataclass
class BargeInConfig:
    """Tuning for spoken interruption of TTS playback."""

    enabled: bool = True
    min_partial_chars: int = 3
    energy_threshold: float = 0.0
    grace_ms: int = 200


IGNORE = "ignore"
WAIT = "wait"
BARGE = "barge"


class BargeInMonitor:
    """Decide whether a partial transcript interrupts TTS playback.

    Pure state machine: no audio, no clock, no session. The caller passes
    ``now_ms`` and acts on the returned verdict. A barge-in can only ever
    interrupt playback; it has no path into the listening/consent machine.
    """

    def __init__(self, config: BargeInConfig | None = None) -> None:
        self.config = config if config is not None else BargeInConfig()
        self.playing = False
        self.started_ms: int | None = None
        self.barge_count = 0
        self.last_cause: str | None = None
        self._cancel_queued = False

    def on_tts_start(self, now_ms: int) -> None:
        self.playing = True
        self.started_ms = now_ms
        self._cancel_queued = False

    def on_tts_stop(self) -> None:
        self.playing = False
        self.started_ms = None

    def feed_partial(self, text: str, now_ms: int, energy: float = 1.0) -> str:
        """Return "ignore" | "wait" | "barge" for one live partial transcript."""
        if not self.config.enabled or not self.playing:
            return IGNORE
        if self.started_ms is not None and now_ms - self.started_ms < self.config.grace_ms:
            return IGNORE
        if len(text.strip()) < self.config.min_partial_chars:
            return WAIT
        if energy <= self.config.energy_threshold:
            return WAIT
        self.last_cause = text
        return BARGE

    def on_barge(self) -> None:
        """Record the interrupt that stopped playback. No-op when silent."""
        if not self.config.enabled or not self.playing:
            return
        self.barge_count += 1
        self._cancel_queued = True
        self.on_tts_stop()

    def cancel_pending(self) -> bool:
        """Whether queued TTS should be dropped: true until playback restarts."""
        return self._cancel_queued


_INTERRUPTIBLE = (SessionState.PLANNING, SessionState.ACTING, SessionState.APPROVAL_PENDING)


def _noop() -> None:
    """Default TTS stop hook: nothing to stop."""


class VoiceLoop:
    """One turn of a voice conversation, wired from injected parts.

    ``on_speak(text, audio)`` is called after synthesis (e.g. to play the
    audio); it is optional. ``stop`` is the TTS player's stop hook, invoked on
    a barge-in; it defaults to doing nothing.
    """

    def __init__(
        self,
        stt: STT | None = None,
        tts: TTS | None = None,
        planner: Planner | None = None,
        decider: RulesDecider | None = None,
        session: SessionMachine | None = None,
        on_speak: Callable[[str, bytes], None] | None = None,
        stop: Callable[[], None] | None = None,
        barge_config: BargeInConfig | None = None,
    ) -> None:
        self.stt = stt if stt is not None else NullSTT()
        self.tts = tts if tts is not None else NullTTS()
        self.planner = planner if planner is not None else NullPlanner()
        self.decider = decider if decider is not None else RulesDecider()
        self.session = session if session is not None else SessionMachine()
        self.on_speak = on_speak
        self.stop = stop if stop is not None else _noop
        self.barge = BargeInMonitor(barge_config)
        self._queued: list[str] = []
        self.errors = 0

    def feed_partial(self, audio: bytes) -> str | None:
        """Transcribe, decide, plan and speak. Returns the spoken reply or None.

        The session advances only on the full path; any failure rolls it back
        to where it was and increments ``self.errors``.
        """
        before = self.session.state
        try:
            text = self.stt.transcribe_partial(audio)
            if not self.decider.speech_for_me(text).value:
                return None
            if self.session.state is not SessionState.LISTENING:
                return None
            self.session.transition("speech.heard")
            reply = self.planner.plan(text)
            self.session.transition("plan.ready")
            self.speak(reply)
            return reply
        except Exception:
            self.errors += 1
            self.session.state = before
            return None

    def speak(self, text: str) -> bytes:
        audio = self.tts.synthesize(text)
        if self.on_speak is not None:
            self.on_speak(text, audio)
        return audio

    def enqueue(self, text: str) -> None:
        """Queue an utterance for playback behind the current one."""
        self._queued.append(text)

    @property
    def queued(self) -> list[str]:
        return list(self._queued)

    def tts_started(self, now_ms: int) -> None:
        self.barge.on_tts_start(now_ms)

    def tts_stopped(self) -> None:
        self.barge.on_tts_stop()

    def on_partial(self, text: str, now_ms: int, energy: float = 1.0) -> str:
        """Feed a live partial transcript; on "barge" stop TTS and drop the queue.

        Returns the monitor's verdict ("ignore" | "wait" | "barge"). The
        session state machine is never touched here: a barge-in can only
        interrupt playback, never listening or consent.
        """
        verdict = self.barge.feed_partial(text, now_ms, energy)
        if verdict != BARGE:
            return verdict
        self.barge.on_barge()
        if self.barge.cancel_pending():
            self._queued.clear()
        try:
            self.stop()
        except Exception:
            self.errors += 1
        return verdict

    def barge_in(self) -> bool:
        """Spoken correction: supersede an in-flight plan/act. Never raises."""
        try:
            if self.session.state in _INTERRUPTIBLE:
                return bool(self.session.supersede())
            return False
        except Exception:
            return False
