"""Deterministic instruction-match verifier: does this element fit the request?

GUI-Actor's model scorer needs a chat model, which means an offline or
budget-constrained deployment cannot verify a click at all. This module is the
honest default: a lexical scorer that compares the instruction with the
element's visible label/role only, using stdlib string overlap. It never
imports a model, never reads a screen and never guesses silently:

* empty instruction or empty label => not ok (fail closed);
* a tie between the top two candidates => not ok, because "close call" is not
  evidence (the caller may then ask a human or a model);
* everything is case/whitespace normalised and stop-word filtered, so the
  score is reproducible across runs and platforms.

The result is a :class:`savvy.click_verify.Verdict`, so it drops in wherever
``ModelVerifier`` or ``GuiActorVerifier`` is used today.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .click_verify import Verdict
from .locate import Element

#: Words that carry no targeting information in a click instruction.
STOP_WORDS = frozenset({
    "a", "an", "and", "the", "then", "to", "on", "in", "at", "of", "for",
    "please", "click", "press", "tap", "select", "open", "go", "it", "this",
    "that", "now", "here", "tab", "button", "field", "link",
})
_WORD_RE = re.compile(r"[a-z0-9]+")
DEFAULT_THRESHOLD = 0.34
#: A decision needs this much separation from the runner-up to be evidence.
MIN_MARGIN = 0.05


def normalise_words(text: str) -> tuple[str, ...]:
    """Lowercase word tokens with stop words removed, order preserved."""
    return tuple(w for w in _WORD_RE.findall((text or "").lower())
                 if w not in STOP_WORDS)


@dataclass(frozen=True)
class MatchScore:
    score: float
    label: str
    matched: tuple[str, ...]
    runner_up: float

    @property
    def margin(self) -> float:
        return self.score - self.runner_up


def score_pair(instruction: str, label: str) -> float:
    """Symmetric Jaccard overlap of content words, in [0.0, 1.0]."""
    asked = set(normalise_words(instruction))
    seen = set(normalise_words(label))
    if not asked or not seen:
        return 0.0
    return len(asked & seen) / len(asked | seen)


def rank_candidates(instruction: str,
                    labels: Iterable[str]) -> tuple[MatchScore, ...]:
    """Score every distinct label, best first; ties keep their input order."""
    scored = [(score_pair(instruction, label), label) for label in labels]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    results: list[MatchScore] = []
    for index, (score, label) in enumerate(scored):
        runner_up = scored[index + 1][0] if index + 1 < len(scored) else 0.0
        asked = set(normalise_words(instruction))
        matched = tuple(w for w in normalise_words(label) if w in asked)
        results.append(MatchScore(score, label, matched, runner_up))
    return tuple(results)


class LexicalMatchVerifier:
    """Deterministic offline ``CandidateVerifier`` over element labels.

    ``candidates`` is the element table the caller already fused; no extra
    perception is performed here. A click without an element fails closed.
    """

    def __init__(self, candidates: Iterable[Element] = (),
                 threshold: float = DEFAULT_THRESHOLD,
                 min_margin: float = MIN_MARGIN) -> None:
        if not (0.0 < threshold <= 1.0):
            raise ValueError("threshold must be in (0, 1]")
        if min_margin < 0:
            raise ValueError("min_margin must be >= 0")
        self.candidates = tuple(candidates)
        self.threshold = threshold
        self.min_margin = min_margin

    def label_of(self, element: Element) -> str:
        """Visible text of an element: ``name`` is the fused label field."""
        text = getattr(element, "name", "") or getattr(element, "label", "")
        return (text or "").strip()

    def verify(self, candidate) -> Verdict:  # candidate: ClickCandidate
        element = getattr(candidate, "element", None)
        instruction = getattr(candidate, "instruction", "")
        ref = getattr(element, "ref", None) if element is not None else None
        if element is None:
            return Verdict(ok=False, reason="no element proposed",
                           element_ref=None, confidence=0.0)
        label = self.label_of(element)
        if not label:
            return Verdict(ok=False, reason="element has no visible label",
                           element_ref=ref, confidence=0.0)
        if not normalise_words(instruction):
            return Verdict(ok=False, reason="instruction has no content words",
                           element_ref=ref, confidence=0.0)
        # Score against every known label so a close call is visible, then
        # judge the proposed element against the field, not in isolation.
        # Identical labels are one field, not two: dedupe before ranking so
        # two elements sharing a label never read as an ambiguous tie.
        pool = [label]
        pool.extend(self.label_of(e) for e in self.candidates
                    if e is not element and self.label_of(e))
        ranked = rank_candidates(instruction, dict.fromkeys(pool))
        best = ranked[0]
        proposed = next((m for m in ranked if m.label == label), best)
        if proposed.score < self.threshold:
            return Verdict(ok=False,
                           reason=f"label match {proposed.score:.2f} < "
                                  f"{self.threshold:.2f}",
                           element_ref=ref, confidence=proposed.score)
        # Two refusals, both about evidence rather than about the score alone:
        # a better-scoring element means this click is mis-aimed, and a narrow
        # margin means the field cannot distinguish the target at all.
        if best.label != label and best.score > proposed.score:
            return Verdict(ok=False,
                           reason=f"better match exists ({best.label!r})",
                           element_ref=ref, confidence=proposed.score)
        if proposed.margin < self.min_margin:
            return Verdict(ok=False,
                           reason=f"ambiguous field (margin {proposed.margin:.2f})",
                           element_ref=ref, confidence=proposed.score)
        reason = " | ".join(proposed.matched) or "matched label"
        return Verdict(ok=True, reason=reason, element_ref=ref,
                       confidence=proposed.score)
