"""Bounded-judgment decider - the decisions model slot.

Savvy splits cognition: a planner proposes actions and a decider answers only
small bounded questions - is this speech for me? is the step done? is this
risky? is the plan stale? The default decider is offline rules (works with no
key, no network, no GPU). A trained tiny decider plugs into the same interface
later; judgments stay bounded either way.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from .calibration import Calibration
from .gate import Action, Risk, classify


@dataclass(frozen=True)
class Judgment:
    name: str
    value: bool
    reason: str
    confidence: float | None = None


# --- Per-model calibration ---------------------------------------------------
# One-token logprob deciders are systematically miscalibrated per model;
# Calibration files hold per-model rescale and temperature settings.
# keeps the same discipline in miniature: every prob-strength judgment passes
# through temperature scaling and an accept/reject band; the band may abstain
# (-> rules fallback / human), never guesses.

@dataclass(frozen=True)
class ModelCalibration:
    temperature: float = 1.0
    accept: float = 0.6   # p >= accept  -> True
    reject: float = 0.4   # p <= reject  -> False ; between -> abstain


def calibrate(prob: float, temperature: float = 1.0) -> float:
    p = min(max(prob, 1e-9), 1 - 1e-9)
    logit = math.log(p / (1 - p)) / max(temperature, 1e-6)
    return 1.0 / (1.0 + math.exp(-logit))


def judged(prob: float, calib: ModelCalibration, name: str = "judgment") -> Judgment:
    p = calibrate(prob, calib.temperature)
    if p >= calib.accept:
        return Judgment(name, True, f"calibrated p={p:.3f} >= accept {calib.accept}", confidence=p)
    if p <= calib.reject:
        return Judgment(name, False, f"calibrated p={p:.3f} <= reject {calib.reject}", confidence=p)
    return Judgment(name, False, f"calibrated p={p:.3f} in abstain band; fall back to rules/human", confidence=p)


class OneTokenDecider(Protocol):
    """Decide each field from ONE generated token's legal-answer logprobs.

    One-token decider: num_predict=1, temp=0, top_logprobs readout,
    softmax over the legal answer tokens only, then per-model calibration.
    Implementations (Ollama/OpenAI/local) plug in here; core stays stdlib.
    """

    def decide(self, question: str, options: tuple[str, ...]) -> tuple[str, float]:
        """Return (chosen_option, calibrated_probability)."""
        ...


class RulesDecider:
    def __init__(self, wake_word: str = "savvy") -> None:
        self.wake_word = wake_word.lower()

    def speech_for_me(self, partial_transcript: str, addressed: bool = False) -> Judgment:
        text = (partial_transcript or "").lower()
        if addressed or self.wake_word in text or text.strip().startswith(("hey ", "ok ")):
            return Judgment("speech_for_me", True, "wake/address marker present")
        return Judgment("speech_for_me", False, "no wake/address marker; keep listening")

    def is_risky(self, action: Action) -> Judgment:
        risk, decision, reason = classify(action)
        return Judgment("is_risky", risk in (Risk.DESTRUCTIVE, Risk.SPEND) or decision.value != "allow", reason)

    def step_done(self, before_hash: str, after_hash: str, expected_change: bool = True) -> Judgment:
        changed = before_hash != after_hash
        if expected_change:
            return Judgment("step_done", changed, "screen/state hash changed" if changed else "no observable change")
        return Judgment("step_done", not changed, "no change expected")

    def plan_stale(self, planned_target: str, current_frame_hash: str, frames_since_plan: int) -> Judgment:
        stale = frames_since_plan > 30  # frames move fast; re-plan rather than act blind
        return Judgment("plan_stale", stale, "plan older than 30 frames" if stale else "plan still fresh")


class CalibratedDecider:
    """Wrap a decider and apply a fitted ``Calibration`` to its judgments.

    With no calibration every call returns exactly what the inner decider
    returns. With one, a judgment's confidence is the score: it is calibrated
    and thresholded. Judgments without a confidence pass through unchanged.
    """

    def __init__(self, inner, calibration: Calibration | None = None) -> None:
        self.inner = inner
        self.calibration = calibration

    def __getattr__(self, name: str):
        attr = getattr(self.inner, name)
        if self.calibration is None or not callable(attr):
            return attr

        def calibrated(*args, **kwargs):
            j = attr(*args, **kwargs)
            if not isinstance(j, Judgment) or j.confidence is None:
                return j
            p = self.calibration.apply(j.confidence)
            return Judgment(j.name, self.calibration.decide(j.confidence),
                            f"{j.reason} (calibrated p={p:.3f})", confidence=p)

        return calibrated
