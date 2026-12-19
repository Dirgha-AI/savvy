"""Remote decisions-model decider plug.

``RemoteDecider`` answers only bounded questions (judge one choice,
speech-for-me, is-risky) through a ``DeciderTransport``. The transport is the
only network-touching piece and is injected, so core stays stdlib-only and
tests never open a socket. Every reply passes a strict JSON validator:
malformed JSON, a choice outside the offered options, a probability outside
0.0-1.0 or a missing reason fails closed (no judgment, error counted).
"""
from __future__ import annotations

import json
import urllib.request
from typing import Protocol

from .decider import Judgment, ModelCalibration, judged

_RAW_LIMIT = 300
_FAIL_CLOSED = "invalid judge output; fail closed"
_SCHEMA = (
    'Reply with ONE JSON object and nothing else: '
    '{"choice": "<one of the options>", "probability": <number 0.0-1.0>, '
    '"reason": "<short reason>"}. The choice must be exactly one of the options.'
)


class DeciderTransport(Protocol):
    def complete(self, messages: list[dict], model: str, max_tokens: int = 64) -> str:
        """Send chat messages to the decisions model and return its text reply."""
        ...


class RemoteDecider:
    """Bounded questions over a pluggable transport, calibrated per model.

    ``last_raw`` keeps the most recent reply (truncated), ``calls`` counts
    transport round-trips and ``errors`` counts replies that failed validation.
    An abstain band returns False with a "fall back to rules/human" reason, so
    callers should keep a rules decider behind this one.
    """

    def __init__(
        self,
        transport: DeciderTransport,
        model: str,
        calibration: ModelCalibration = ModelCalibration(),
        timeout_note: str = "",
    ) -> None:
        self.transport = transport
        self.model = model
        self.calibration = calibration
        self.timeout_note = timeout_note
        self.calls = 0
        self.errors = 0
        self.last_raw = ""

    # --- prompt / transport -------------------------------------------------

    def _prompt(self, question: str, options: list[str]) -> list[dict]:
        opts = "\n".join(f"- {o}" for o in options)
        return [
            {"role": "system", "content": "You are a bounded decisions model. " + _SCHEMA},
            {"role": "user", "content": f"Question: {question}\nOptions:\n{opts}"},
        ]

    def _ask(self, question: str, options: list[str]) -> str:
        self.calls += 1
        try:
            raw = self.transport.complete(self._prompt(question, options), self.model, max_tokens=64)
        except Exception:  # transport failure -> no judgment, fail closed below
            raw = ""
        text = raw if isinstance(raw, str) else repr(raw)
        self.last_raw = text[:_RAW_LIMIT]
        return text

    # --- strict validation --------------------------------------------------

    @staticmethod
    def _validate(raw: str, options: list[str]) -> tuple[str, float, str] | None:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        choice = data.get("choice")
        prob = data.get("probability")
        reason = data.get("reason")
        if not isinstance(choice, str) or choice not in options:
            return None
        if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not 0.0 <= float(prob) <= 1.0:
            return None
        if not isinstance(reason, str) or not reason.strip():
            return None
        return choice, float(prob), reason.strip()

    # --- bounded questions --------------------------------------------------

    def judge(self, question: str, options: list[str]) -> Judgment:
        options = list(options)
        if not options:
            self.errors += 1
            return Judgment("judge", False, _FAIL_CLOSED)
        parsed = self._validate(self._ask(question, options), options)
        if parsed is None:
            self.errors += 1
            return Judgment("judge", False, _FAIL_CLOSED)
        choice, prob, reason = parsed
        j = judged(prob, self.calibration, name="judge")
        return Judgment("judge", j.value, f"{choice}: {reason} ({j.reason})", confidence=j.confidence)

    def _yes_no(self, name: str, question: str) -> Judgment:
        options = ["yes", "no"]
        parsed = self._validate(self._ask(question, options), options)
        if parsed is None:
            self.errors += 1
            return Judgment(name, False, _FAIL_CLOSED)
        choice, prob, reason = parsed
        p_yes = prob if choice == "yes" else 1.0 - prob
        j = judged(p_yes, self.calibration, name=name)
        return Judgment(name, j.value, f"{choice}: {reason} ({j.reason})", confidence=j.confidence)

    def speech_for_me(self, partial: str) -> Judgment:
        return self._yes_no(
            "speech_for_me",
            f"Is this speech addressed to the assistant? Transcript: {partial}",
        )

    def is_risky(self, action_text: str) -> Judgment:
        return self._yes_no(
            "is_risky",
            f"Is this action consequential or irreversible? Action: {action_text}",
        )


class UrllibDeciderTransport:
    """OpenAI-compatible ``/chat/completions`` transport over stdlib urllib.

    Never constructed by the unit tests; the injected fake stands in there.
    """

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def complete(self, messages: list[dict], model: str, max_tokens: int = 64) -> str:
        body = json.dumps(
            {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0}
        ).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload["choices"][0]["message"]["content"]
