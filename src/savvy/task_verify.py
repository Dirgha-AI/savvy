"""Deterministic task-completion verifiers for the native loop.

A task verifier checks a model's ``finished()`` claim before the loop accepts
it as ``done``. Verifiers are plain callables or objects with
``verify(observation, final_text) -> (ok, reason)``; they never call a model or
the network. The loop reflects on a failed check and continues, bounded by
``max_reflections``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol


class TaskVerifier(Protocol):
    """Anything that can confirm a finished claim."""

    def verify(self, observation, final_text: str) -> tuple[bool, str]: ...  # pragma: no cover


class FileExistsVerifier:
    """Pass when ``path`` exists on the local filesystem."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def verify(self, observation, final_text: str) -> tuple[bool, str]:
        if self.path.exists():
            return True, f"file exists: {self.path.name}"
        return False, f"file missing: {self.path.name}"


class TextContainsVerifier:
    """Pass when the final text contains ``needle`` (case-insensitive)."""

    def __init__(self, needle: str):
        if not isinstance(needle, str) or not needle.strip():
            raise ValueError("needle must be a non-empty string")
        self.needle = needle.strip()

    def verify(self, observation, final_text: str) -> tuple[bool, str]:
        if self.needle.lower() in (final_text or "").lower():
            return True, "final text contains the expected text"
        return False, "final text does not contain the expected text"


class AllOfVerifier:
    """Pass only when every wrapped verifier passes."""

    def __init__(self, *verifiers):
        if not verifiers:
            raise ValueError("at least one verifier is required")
        self.verifiers = tuple(verifiers)

    def verify(self, observation, final_text: str) -> tuple[bool, str]:
        for verifier in self.verifiers:
            ok, reason = verifier.verify(observation, final_text)
            if not ok:
                return False, reason
        return True, "all verifiers passed"
