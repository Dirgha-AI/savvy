"""Runnable duplex voice shell: streaming partials, barge-in and a bounded turn loop.

``DuplexShell`` drives any :class:`savvy.voice_realtime.DuplexSession`:

* ``feed(frame)`` sends a bounded audio frame; ``say(text)`` sends text.
* ``pump()`` consumes the session's event iterator (bounded by ``max_events``
  per call, so repeated pumps keep working on a long-lived session):
  ``partial`` and ``final`` transcripts trigger barge-in on a whole-word barge
  phrase while audio is playing; ``audio`` events are played through an
  injected ``speak`` callable (counted as planned when absent) and audio that
  belongs to the interrupted turn (by ``turn``/``response_id``) is dropped;
  ``final`` transcripts are interpreted by an injected ``interpret`` callable
  into a gate-classified :class:`~savvy.gate.Action` and dispatched only when
  allowed (``BLOCK`` stops, ``CONFIRM`` needs an approval, no dispatcher plans).
* Receipts are hash-only ``voice.duplex`` records (event kind, text SHA-256,
  byte count) and never carry transcripts or audio.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Mapping

from .approval_gate import confirm_action
from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog
from .voice_backends import VoiceBackendError
from .voice_confirm import _decision as _confirmation_decision
from .voice_realtime import DuplexSession, RealtimeProvider, open_session

MAX_EVENTS = 200
MAX_PARTIALS = 32
MAX_TEXT_CHARS = 4000
MAX_FRAME_BYTES = 256 * 1024
MAX_AUDIO_BYTES = 4 * 1024 * 1024
DEFAULT_BARGE_WORDS = ("stop", "cancel", "wait", "hold on", "hold", "pause", "no",
                       "quiet", "hush", "enough")
_BARGE_FILLERS = ("oh", "hey", "um", "uh", "ah", "er", "well", "okay", "ok")
_TURN_ACK_EVENTS = ("audio_stop", "response_done", "response_cancelled", "cancelled",
                    "turn_end", "interrupted")


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def _matches_barge(text: str, words: tuple[str, ...]) -> bool:
    """Whole-word prefix match: 'stopwatch' is not 'stop', 'stop now' is."""
    tokens = re.findall(r"[a-z0-9']+", str(text or "").casefold())
    while tokens and tokens[0] in _BARGE_FILLERS:
        tokens = tokens[1:]
    for word in words:
        wanted = re.findall(r"[a-z0-9']+", str(word or "").casefold())
        if wanted and tokens[:len(wanted)] == wanted:
            return True
    return False


def _turn_of(event: Mapping) -> Any:
    for key in ("response_id", "turn_id", "turn"):
        value = event.get(key)
        if value is not None:
            return value
    return None


class DuplexShell:
    """One bounded full-duplex voice session over an injected ``DuplexSession``."""

    def __init__(self, session: DuplexSession, *,
                 interpret: Callable[[str], Action | None] | None = None,
                 act: Callable[[Action], Any] | None = None,
                 speak: Callable[[bytes], Any] | None = None,
                 stop_speaking: Callable[[], Any] | None = None,
                 approval: Any | None = None,
                 barge_words: tuple[str, ...] = DEFAULT_BARGE_WORDS,
                 max_events: int = MAX_EVENTS,
                 max_partials: int = MAX_PARTIALS,
                 receipts: ReceiptLog | None = None) -> None:
        if session is None:
            raise VoiceBackendError("duplex shell needs a live DuplexSession")
        for name, value in (("interpret", interpret), ("act", act), ("speak", speak),
                            ("stop_speaking", stop_speaking)):
            if value is not None and not callable(value):
                raise ValueError(f"{name} must be callable")
        self.session = session
        self.interpret = interpret
        self.act = act
        self.speak = speak
        self.stop_speaking = stop_speaking
        self.approval = approval
        self.barge_words = tuple(str(w).casefold() for w in barge_words)
        self.max_events = int(max_events)
        self.max_partials = int(max_partials)
        self.receipts = receipts
        self.partials: list[str] = []
        self.finals: list[str] = []
        self.actions: list[dict] = []
        self.audio_bytes = 0
        self.events = 0
        self.barge_ins = 0
        self.dropped = 0
        self._speaking = False
        self._interrupted = False
        self._current_turn: Any = None
        self._interrupted_turn: Any = None
        self._barged_utterance = False
        self._pending_action: Action | None = None

    @property
    def pending_action(self) -> Action | None:
        """The CONFIRM action waiting for an explicit approval, if any."""
        return self._pending_action

    def _receipt(self, event: str, *, text: str = "", nbytes: int = 0) -> None:
        if self.receipts is not None:
            self.receipts.append("voice.duplex", {
                "event": event, "text_sha256": _sha_text(text), "bytes": int(nbytes),
            })

    def feed(self, frame: bytes) -> None:
        """Send one bounded audio frame to the duplex session."""
        if not isinstance(frame, (bytes, bytearray)):
            raise ValueError("audio frame must be bytes")
        if len(frame) > MAX_FRAME_BYTES:
            raise ValueError(f"audio frame exceeds {MAX_FRAME_BYTES} bytes")
        self.session.send_audio(bytes(frame))
        self._receipt("audio_in", nbytes=len(frame))

    def say(self, text: str) -> None:
        """Send a text turn to the duplex session."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("say needs non-empty text")
        self.session.send_text(text[:MAX_TEXT_CHARS])
        self._receipt("text_out", text=text[:MAX_TEXT_CHARS])

    def barge_in(self) -> bool:
        """Interrupt playback: stop speaking, drop pending speech, receipt it."""
        if not self._speaking:
            return False
        if self.stop_speaking is not None:
            self.stop_speaking()
        self._speaking = False
        self._interrupted = True
        self._interrupted_turn = self._current_turn
        self.barge_ins += 1
        self._receipt("barge_in")
        return True

    def pump(self) -> dict:
        """Consume the session's events until it closes or a bound/block trips."""
        status = "ok"
        seen = 0
        pumped_audio = 0
        for event in self.session.events():
            seen += 1
            self.events += 1
            if seen > self.max_events:
                status = "budget_exceeded"
                break
            if not isinstance(event, Mapping):
                status = "error"
                break
            kind = str(event.get("type", ""))
            turn = _turn_of(event)
            if turn is not None:
                self._current_turn = turn
                if (self._interrupted and self._interrupted_turn is not None
                        and turn != self._interrupted_turn):
                    self._interrupted = False
                    self._interrupted_turn = None
            if kind == "speech_started":
                if self._speaking:
                    self.barge_in()
            elif kind == "partial":
                text = str(event.get("text", ""))
                if len(self.partials) < self.max_partials:
                    self.partials.append(text[:MAX_TEXT_CHARS])
                self._receipt("partial", text=text)
                if self._speaking and _matches_barge(text, self.barge_words):
                    if self.barge_in():
                        self._barged_utterance = True
            elif kind == "final":
                text = str(event.get("text", ""))[:MAX_TEXT_CHARS]
                self.finals.append(text)
                if (self._speaking and not self._barged_utterance
                        and _matches_barge(text, self.barge_words)):
                    self.barge_in()
                self._barged_utterance = False
                self._interrupted = False
                self._interrupted_turn = None
                self._speaking = False
                self._receipt("final", text=text)
                if self._pending_action is not None:
                    status = self._handle_pending_reply(text)
                else:
                    status = self._handle_final(text)
                if status not in ("ok", "planned"):
                    break
            elif kind == "audio":
                data = event.get("data", b"")
                if not isinstance(data, (bytes, bytearray)):
                    status = "error"
                    break
                if pumped_audio + len(data) > MAX_AUDIO_BYTES:
                    status = "budget_exceeded"
                    break
                if (self._interrupted and self._interrupted_turn is not None
                        and turn == self._interrupted_turn):
                    self.dropped += 1
                    self._receipt("audio_dropped", nbytes=len(data))
                    continue
                self.audio_bytes += len(data)
                pumped_audio += len(data)
                self._speaking = True
                if self.speak is not None:
                    self.speak(bytes(data))
                self._receipt("audio_out", nbytes=len(data))
            elif kind in _TURN_ACK_EVENTS:
                self._speaking = False
                self._interrupted = False
                self._interrupted_turn = None
                self._receipt("turn_ack")
            elif kind == "error":
                self._receipt("error")
                status = "error"
                break
            elif kind in ("closed", "done"):
                self._speaking = False
                self._interrupted = False
                self._interrupted_turn = None
                break
            else:
                self._receipt("ignored")
        return {"status": status, "events": self.events, "partials": list(self.partials),
                "finals": list(self.finals), "actions": list(self.actions),
                "audio_bytes": self.audio_bytes, "barge_ins": self.barge_ins,
                "dropped_audio": self.dropped}

    def approve(self) -> dict:
        """Explicitly approve the pending CONFIRM action (typed approval)."""
        action = self._pending_action
        if action is None:
            return {"status": "no_pending_action"}
        self._pending_action = None
        status = self._dispatch(action)
        return {"status": status, "action": self.actions[-1] if self.actions else {}}

    def deny(self) -> dict:
        """Explicitly refuse the pending CONFIRM action."""
        action = self._pending_action
        if action is None:
            return {"status": "no_pending_action"}
        self._pending_action = None
        self.actions.append({"kind": action.kind, "status": "denied"})
        self._receipt("action_denied", text=action.text)
        return {"status": "denied", "action": self.actions[-1]}

    def _handle_pending_reply(self, text: str) -> str:
        """Resolve the pending CONFIRM action with a typed/spoken yes or no.

        The confirmation reply is never interpreted as a fresh command.
        """
        action = self._pending_action
        if action is None:
            return "ok"
        if _confirmation_decision(text) == "granted":
            self._pending_action = None
            return self._dispatch(action)
        self._pending_action = None
        self.actions.append({"kind": action.kind, "status": "denied"})
        self._receipt("action_denied", text=action.text)
        return "denied"

    def _dispatch(self, action: Action) -> str:
        if self.act is None:
            self.actions.append({"kind": action.kind, "status": "planned"})
            self._receipt("action_planned", text=action.text)
            return "planned"
        try:
            result = self.act(action)
        except Exception:  # fail closed: a raising dispatcher is an error
            self.actions.append({"kind": action.kind, "status": "error"})
            self._receipt("action_error", text=action.text)
            return "error"
        ok = not isinstance(result, Mapping) or result.get(
            "ok", result.get("status") in ("executed", "ok", "done"))
        self.actions.append({"kind": action.kind, "status": "executed" if ok else "error"})
        self._receipt("action_executed" if ok else "action_error", text=action.text)
        return "ok" if ok else "error"

    def _handle_final(self, text: str) -> str:
        if self.interpret is None:
            return "ok"
        try:
            action = self.interpret(text)
        except Exception:  # fail closed: a raising interpreter is an error
            self.actions.append({"kind": "", "status": "error"})
            self._receipt("interpret_error", text=text)
            return "error"
        if action is None:
            return "ok"
        if not isinstance(action, Action):
            self.actions.append({"kind": "", "status": "error"})
            return "error"
        _risk, decision, _reason = classify(action)
        if decision is GateDecision.BLOCK:
            self.actions.append({"kind": action.kind, "status": "blocked"})
            self._receipt("action_blocked", text=action.text)
            return "blocked"
        if decision is GateDecision.CONFIRM:
            if self.approval is None:
                # No approver available: fail closed, keep the action pending
                # so an explicit approve()/deny() or typed yes can resolve it.
                self._pending_action = action
                self.actions.append({"kind": action.kind, "status": "needs_approval"})
                self._receipt("action_needs_approval", text=action.text)
                return "needs_approval"
            granted, confirm_status = confirm_action(self.approval, action)
            if not granted:
                self.actions.append({"kind": action.kind, "status": confirm_status})
                self._receipt("action_denied", text=action.text)
                return confirm_status
        return self._dispatch(action)


def run_duplex(provider: str | None, transport_factory, *,
               env: dict[str, str] | None = None,
               **shell_kwargs) -> dict:
    """Open a duplex session through ``open_session``, pump it and close it.

    Refuses with ``VoiceBackendError`` when the provider is not ready (a cloud
    provider without its API key); the transport factory is never called then.
    """
    session = open_session(provider, transport_factory, env=env)
    try:
        return DuplexShell(session, **shell_kwargs).pump()
    finally:
        try:
            session.close()
        except Exception:
            pass


__all__ = ["DEFAULT_BARGE_WORDS", "DuplexShell", "MAX_AUDIO_BYTES", "MAX_EVENTS",
           "MAX_FRAME_BYTES", "MAX_PARTIALS", "run_duplex"]
