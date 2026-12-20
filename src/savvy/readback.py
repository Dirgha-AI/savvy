"""Mandatory write read-back: verify the resulting state before ``executed``.

Every live write (click, type, key, script, api, ...) must be followed by a
read-back probe that observes the state after dispatch. The result is polled
with injected clock and sleeper seams, bounded by attempts and timeout, and
fails closed with a fixed reason code. Evidence receipts carry hashes only:
raw typed text never appears in a result or receipt.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Protocol

from .gate import Action
from .locate import Element

#: Read-back modes: compare a value, require any state change, or presence.
READBACK_KINDS = ("value_equals", "state_changed", "target_present")
#: Reason codes returned by WriteReadBack.verify (``ok`` is the only accept).
READBACK_REASON_CODES = (
    "ok",
    "readback_unavailable",
    "readback_timeout",
    "readback_mismatch",
    "readback_error",
)


class Clock(Protocol):
    """Millisecond clock seam (injected in tests; system default)."""

    def now_ms(self) -> int: ...


class Sleeper(Protocol):
    """Millisecond sleep seam (``FakeSleeper`` advances a fake clock)."""

    def sleep_ms(self, ms: int) -> None: ...


class SystemClock:
    """Wall-clock milliseconds; stateless and stdlib-only."""

    def now_ms(self) -> int:
        return int(time.time() * 1000)


class SystemSleeper:
    """Blocking sleep in milliseconds."""

    def sleep_ms(self, ms: int) -> None:
        if ms > 0:
            time.sleep(ms / 1000.0)


@dataclass(frozen=True)
class ReadBackSpec:
    """What the post-dispatch state must look like, and the poll budget."""

    kind: str = "state_changed"
    expected_value: str | None = None
    timeout_ms: int = 1500
    max_attempts: int = 8
    poll_interval_ms: int = 100


@dataclass(frozen=True)
class ReadBackSnapshot:
    """One probe capture of the state around a write (hash/state only)."""

    window_key: str
    frame_sha256: str
    target_present: bool
    target_enabled: bool
    target_value: str | None
    captured_at_ms: int
    error: str | None = None


class ReadBackProbe(Protocol):
    """Injected state probe: capture one snapshot before/after a write."""

    def capture(self, action: Action,
                element: Element | None) -> ReadBackSnapshot: ...


@dataclass(frozen=True)
class ReadBackResult:
    """Read-back verdict plus hashes only (never raw action text)."""

    ok: bool
    reason_code: str
    detail: str
    attempts: int
    before_sha256: str
    after_sha256: str
    evidence_sha256: str


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("utf-8")


def _sha256_text(value: str | None) -> str:
    if value is None:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _state_fields(snapshot: ReadBackSnapshot | None) -> dict:
    if snapshot is None:
        return {
            "window_key": "",
            "frame_sha256": "",
            "target_present": False,
            "target_enabled": False,
            "target_value_sha256": "",
        }
    return {
        "window_key": snapshot.window_key,
        "frame_sha256": snapshot.frame_sha256,
        "target_present": bool(snapshot.target_present),
        "target_enabled": bool(snapshot.target_enabled),
        "target_value_sha256": _sha256_text(snapshot.target_value),
    }


def _snapshot_hash(snapshot: ReadBackSnapshot | None) -> str:
    if snapshot is None:
        return ""
    return hashlib.sha256(_canonical(_state_fields(snapshot))).hexdigest()


def _evidence_hash(snapshot: ReadBackSnapshot | None, attempts: int) -> str:
    """sha256(JCS(state fields + attempts)); raw typed text is only hashed."""
    fields = _state_fields(snapshot)
    fields["attempts"] = int(attempts)
    return hashlib.sha256(_canonical(fields)).hexdigest()


def _sleep(sleeper, ms: int) -> None:
    if sleeper is None:
        return
    sleep_ms = getattr(sleeper, "sleep_ms", None)
    if callable(sleep_ms):
        sleep_ms(int(ms))
        return
    if callable(sleeper):
        sleeper(max(0, int(ms)) / 1000.0)
        return
    raise TypeError("sleeper must provide sleep_ms(ms) or be callable")


class WriteReadBack:
    """Poll an injected probe after a write until the expected state holds.

    The default spec is ``value_equals(action.text)`` for ``type`` and
    ``state_changed`` for every other write; an explicit spec (argument or
    constructor default) overrides it. Probe exceptions, ``None`` snapshots
    and snapshot errors fail closed as ``readback_error``. Polling is bounded
    by ``max_attempts`` and ``timeout_ms`` using the injected clock/sleeper.
    """

    def __init__(self, probe: ReadBackProbe | None, *, clock: Clock,
                 sleeper, default_spec: ReadBackSpec | None = None) -> None:
        self.probe = probe
        self.clock = clock
        self.sleeper = sleeper
        self.default_spec = default_spec

    def capture_before(self, action: Action,
                       element: Element | None
                       ) -> tuple[ReadBackSnapshot | None, str]:
        """Capture the pre-dispatch snapshot, or (None, reason) fail closed."""
        if self.probe is None:
            return None, "readback_unavailable: no probe configured"
        try:
            snapshot = self.probe.capture(action, element)
        except Exception as exc:
            return None, (f"readback_unavailable: probe error: "
                          f"{type(exc).__name__}: {exc}")
        if snapshot is None:
            return None, "readback_unavailable: probe returned None"
        if snapshot.error:
            return None, f"readback_unavailable: {snapshot.error}"
        return snapshot, ""

    def verify(self, action: Action, element: Element | None,
               before: ReadBackSnapshot,
               spec: ReadBackSpec | None = None) -> ReadBackResult:
        resolved = spec if spec is not None else self.default_spec
        if resolved is None:
            if action.kind == "type":
                resolved = ReadBackSpec(kind="value_equals",
                                        expected_value=action.text)
            else:
                resolved = ReadBackSpec(kind="state_changed")

        if self.probe is None:
            return self._result(False, "readback_unavailable",
                                "no probe configured", 0, before, None)
        if before is None:
            return self._result(False, "readback_unavailable",
                                "missing before snapshot", 0, None, None)
        if before.error:
            return self._result(False, "readback_unavailable",
                                f"before snapshot error: {before.error}", 0,
                                None, None)
        kind = str(resolved.kind or "").strip().lower()
        if kind not in READBACK_KINDS:
            return self._result(False, "readback_error",
                                f"unknown readback kind: {resolved.kind!r}", 0,
                                before, None)
        max_attempts = int(resolved.max_attempts)
        if max_attempts <= 0:
            return self._result(False, "readback_error",
                                "max_attempts must be positive", 0,
                                before, None)
        timeout_ms = int(resolved.timeout_ms)
        if timeout_ms < 0:
            return self._result(False, "readback_error",
                                "timeout_ms must be non-negative", 0,
                                before, None)
        poll_ms = max(0, int(resolved.poll_interval_ms))

        try:
            started = int(self.clock.now_ms())
        except Exception as exc:
            return self._result(False, "readback_error",
                                f"clock error: {type(exc).__name__}: {exc}", 0,
                                before, None)

        attempts = 0
        last_snapshot: ReadBackSnapshot | None = None
        last_failure = "readback_mismatch"
        last_detail = "no attempt made"
        timed_out = False

        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                try:
                    elapsed = int(self.clock.now_ms()) - started
                except Exception as exc:
                    return self._result(
                        False, "readback_error",
                        f"clock error: {type(exc).__name__}: {exc}",
                        attempts, before, last_snapshot)
                if elapsed >= timeout_ms:
                    timed_out = True
                    break
            attempts = attempt
            try:
                snapshot = self.probe.capture(action, element)
            except Exception as exc:
                last_failure = "readback_error"
                last_detail = (f"probe error: {type(exc).__name__}: {exc}")
                snapshot = None
            if snapshot is not None and snapshot.error:
                last_failure = "readback_error"
                last_detail = f"probe snapshot error: {snapshot.error}"
            elif snapshot is None:
                if last_failure != "readback_error":
                    last_failure = "readback_error"
                    last_detail = "probe returned None"
            else:
                last_snapshot = snapshot
                ok, detail = self._check(kind, resolved, action, before,
                                         snapshot)
                if ok:
                    return self._result(True, "ok", detail, attempts, before,
                                        snapshot)
                last_failure = "readback_mismatch"
                last_detail = detail

            if attempt >= max_attempts:
                break
            if poll_ms > 0:
                try:
                    _sleep(self.sleeper, poll_ms)
                except Exception as exc:
                    return self._result(
                        False, "readback_error",
                        f"sleeper error: {type(exc).__name__}: {exc}",
                        attempts, before, last_snapshot)
            try:
                elapsed = int(self.clock.now_ms()) - started
            except Exception as exc:
                return self._result(
                    False, "readback_error",
                    f"clock error: {type(exc).__name__}: {exc}",
                    attempts, before, last_snapshot)
            if elapsed >= timeout_ms:
                timed_out = True
                break

        if timed_out:
            return self._result(
                False, "readback_timeout",
                f"no matching state within {timeout_ms}ms", attempts, before,
                last_snapshot)
        return self._result(False, last_failure, last_detail, attempts, before,
                            last_snapshot)

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _check(kind: str, spec: ReadBackSpec, action: Action,
               before: ReadBackSnapshot,
               snapshot: ReadBackSnapshot) -> tuple[bool, str]:
        if kind == "value_equals":
            expected = spec.expected_value
            if expected is None and action.kind == "type":
                expected = action.text
            if expected is None:
                return False, "value_equals requires expected_value"
            if not snapshot.target_present:
                return False, "target not present"
            if not snapshot.target_enabled:
                return False, "target disabled"
            if snapshot.target_value is None:
                return False, "target value missing"
            if snapshot.target_value != expected:
                return False, "target value mismatch"
            return True, "target value equals expected"
        if kind == "state_changed":
            changed: list[str] = []
            if snapshot.frame_sha256 != before.frame_sha256:
                changed.append("frame")
            if snapshot.window_key != before.window_key:
                changed.append("window")
            if snapshot.target_value != before.target_value:
                changed.append("value")
            if snapshot.target_present != before.target_present:
                changed.append("presence")
            if snapshot.target_enabled != before.target_enabled:
                changed.append("enabled")
            if not changed:
                return False, "state unchanged"
            return True, "state changed: " + ",".join(changed)
        if kind == "target_present":
            if snapshot.target_present:
                return True, "target present"
            return False, "target not present"
        return False, f"unknown readback kind: {kind!r}"

    @staticmethod
    def _result(ok: bool, reason_code: str, detail: str, attempts: int,
                before: ReadBackSnapshot | None,
                after: ReadBackSnapshot | None) -> ReadBackResult:
        return ReadBackResult(
            ok=ok,
            reason_code=reason_code,
            detail=detail,
            attempts=int(attempts),
            before_sha256=_snapshot_hash(before),
            after_sha256=_snapshot_hash(after),
            evidence_sha256=_evidence_hash(after, attempts),
        )
