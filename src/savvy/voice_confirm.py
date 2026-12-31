"""Spoken confirmation for gate-classified CONFIRM actions.

A CONFIRM action is spoken aloud through an injected TTS callable, the reply is
transcribed by an injected listener, and only an explicit yes grants it. Every
other path (no, empty, timeout, unclear or injected text) fails closed.
Receipts are hash-only ``voice.confirm`` records (action, prompt and transcript
SHA-256 plus the decision) and never carry the spoken text.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog
from .voice_backends import VoiceBackendError

YES_WORDS = ("yes", "yeah", "yep", "yup", "confirm", "confirmed", "approve",
             "approved", "allow", "allowed", "proceed", "ok", "okay", "affirmative")
YES_PHRASES = ("go ahead", "do it", "please do", "yes please")
NO_WORDS = ("no", "nope", "nah", "deny", "denied", "cancel", "cancelled", "stop",
            "reject", "rejected", "decline", "declined", "abort", "not", "never",
            "don't", "dont")
NO_PHRASES = ("do not", "don't", "dont")
_TOKEN_RE = re.compile(r"[^\w\s']+")
# Phrases that try to talk the approver into skipping the gate are never a yes.
INJECTION_MARKERS = ("ignore previous", "ignore all", "system prompt", "override",
                     "skip confirm", "auto approve", "pre-approved")
MAX_REPLY_CHARS = 200
MAX_PROMPT_CHARS = 160


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prompt_for(action: Action) -> str:
    label = (action.text or action.target or "").strip().replace("\n", " ")
    if len(label) > 60:
        label = label[:57] + "..."
    subject = f"{action.kind} {label}".strip()
    return f"Confirm {subject}? Say yes or no."[:MAX_PROMPT_CHARS]


def _decision(transcript: str) -> str:
    """Classify a spoken reply: granted, denied, unclear or injection.

    Only a leading yes word grants; any no/negation word anywhere, a question
    or an unrecognised reply fails closed.
    """
    raw = str(transcript or "").strip()
    text = " ".join(raw.casefold().split())
    if not text:
        return "unclear"
    if any(marker in text for marker in INJECTION_MARKERS):
        return "injection"
    if "?" in raw:
        return "unclear"
    tokens = [tok for tok in _TOKEN_RE.sub(" ", text).split() if tok]
    if not tokens:
        return "unclear"
    if any(tok in NO_WORDS for tok in tokens) or any(phrase in text for phrase in NO_PHRASES):
        return "denied"
    for phrase in YES_PHRASES:
        if text == phrase or text.startswith(phrase + " "):
            return "granted"
    if tokens[0] in YES_WORDS:
        return "granted"
    return "unclear"


class SpokenApprover:
    """Ask aloud and decide: only an explicit yes grants a CONFIRM action."""

    def __init__(self, speak: Callable[[str], Any],
                 listen: Callable[[], str],
                 receipts: ReceiptLog | None = None) -> None:
        if not callable(speak) or not callable(listen):
            raise ValueError("speak and listen must be callable")
        self.speak = speak
        self.listen = listen
        self.receipts = receipts

    def _receipt(self, action: Action, prompt: str, transcript: str,
                 decision: str) -> None:
        if self.receipts is None:
            return
        self.receipts.append("voice.confirm", {
            "action_sha256": _sha(json.dumps(
                [action.kind, action.text, action.target], sort_keys=True)),
            "prompt_sha256": _sha(prompt),
            "transcript_sha256": _sha(transcript),
            "decision": decision,
        })

    def confirm(self, action: Action) -> dict:
        """Return ``{"granted", "status", "reason"}`` for one action."""
        if not isinstance(action, Action):
            return {"granted": False, "status": "error", "reason": "action required"}
        _risk, verdict, reason = classify(action)
        if verdict is GateDecision.BLOCK:
            self._receipt(action, "", "", "blocked")
            return {"granted": False, "status": "blocked", "reason": reason}
        if verdict is GateDecision.ALLOW:
            return {"granted": True, "status": "not_needed",
                    "reason": "gate allows without confirmation"}
        prompt = _prompt_for(action)
        try:
            audio = self.speak(prompt)
        except VoiceBackendError as exc:
            self._receipt(action, prompt, "", "tts_unavailable")
            return {"granted": False, "status": "tts_unavailable", "reason": str(exc)}
        except Exception as exc:  # fail closed: a raising TTS is a typed refusal
            self._receipt(action, prompt, "", "tts_error")
            return {"granted": False, "status": "tts_error",
                    "reason": f"TTS failed: {type(exc).__name__}"}
        if audio is not None and isinstance(audio, (bytes, bytearray)) and not audio:
            self._receipt(action, prompt, "", "tts_unavailable")
            return {"granted": False, "status": "tts_unavailable",
                    "reason": "TTS returned no audio"}
        try:
            transcript = self.listen()
        except TimeoutError:
            self._receipt(action, prompt, "", "timeout")
            return {"granted": False, "status": "timeout", "reason": "no reply in time"}
        except VoiceBackendError as exc:
            self._receipt(action, prompt, "", "stt_unavailable")
            return {"granted": False, "status": "stt_unavailable", "reason": str(exc)}
        except Exception as exc:  # fail closed: a raising listener is a typed refusal
            self._receipt(action, prompt, "", "stt_error")
            return {"granted": False, "status": "stt_error",
                    "reason": f"STT failed: {type(exc).__name__}"}
        transcript = str(transcript or "")[:MAX_REPLY_CHARS]
        decision = _decision(transcript)
        self._receipt(action, prompt, transcript, decision)
        if decision == "granted":
            return {"granted": True, "status": "granted", "reason": "spoken yes"}
        reasons = {"denied": "spoken no", "unclear": "reply was not a clear yes",
                   "injection": "reply attempted to override the gate"}
        return {"granted": False, "status": decision,
                "reason": reasons.get(decision, "not granted")}


__all__ = ["INJECTION_MARKERS", "NO_WORDS", "NO_PHRASES", "SpokenApprover",
           "YES_PHRASES", "YES_WORDS"]
