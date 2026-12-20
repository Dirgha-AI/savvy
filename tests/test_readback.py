"""Write read-back tests: spec matching, polling bounds, fail-closed probes,
hash-only evidence, shared vectors and randomized invariants."""
import hashlib
import json
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.gate import Action  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.readback import (  # noqa: E402
    ReadBackResult, ReadBackSnapshot, ReadBackSpec, WriteReadBack,
)

FIXTURES = ROOT / "tests" / "fixtures"


class FakeClock:
    def __init__(self, now=0):
        self.now = now
        self.reads = 0

    def now_ms(self):
        self.reads += 1
        return self.now


class FakeSleeper:
    def __init__(self, clock):
        self.clock = clock
        self.sleeps = []

    def sleep_ms(self, ms):
        self.sleeps.append(ms)
        self.clock.now += ms


class ScriptedProbe:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    def capture(self, action, element):
        self.calls += 1
        if not self.snapshots:
            raise AssertionError("probe called more times than scripted")
        item = self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]
        if isinstance(item, BaseException):
            raise item
        return item


def snap(window_key="win-1", frame="frame-a", present=True, enabled=True,
         value="", captured=1000, error=None):
    return ReadBackSnapshot(
        window_key=window_key, frame_sha256=frame, target_present=present,
        target_enabled=enabled, target_value=value,
        captured_at_ms=captured, error=error)


def element():
    return Element(ref=1, source="uia", role="Edit", name="Name",
                   bounds=(0, 0, 100, 20), enabled=True, score=1.0,
                   stable_id="name-field", value="")


def snap_from(raw):
    return ReadBackSnapshot(
        window_key=str(raw.get("window_key", "")),
        frame_sha256=str(raw.get("frame_sha256", "")),
        target_present=bool(raw.get("target_present", False)),
        target_enabled=bool(raw.get("target_enabled", False)),
        target_value=raw.get("target_value"),
        captured_at_ms=int(raw.get("captured_at_ms", 0)),
        error=raw.get("error"),
    )


def spec_from(raw):
    if raw is None:
        return None
    return ReadBackSpec(
        kind=str(raw.get("kind", "state_changed")),
        expected_value=raw.get("expected_value"),
        timeout_ms=int(raw.get("timeout_ms", 1500)),
        max_attempts=int(raw.get("max_attempts", 8)),
        poll_interval_ms=int(raw.get("poll_interval_ms", 100)),
    )


def make_readback(probe, clock=None, default_spec=None):
    clock = clock or FakeClock()
    sleeper = FakeSleeper(clock)
    return WriteReadBack(probe, clock=clock, sleeper=sleeper,
                         default_spec=default_spec), clock, sleeper


class VectorConformanceTests(unittest.TestCase):
    def test_shared_vectors_match_expected_results(self):
        data = json.loads((FIXTURES / "readback_vectors.json").read_text())
        for vector in data["vectors"]:
            raw_snapshots = vector["snapshots"]
            items = []
            for raw in raw_snapshots:
                if raw.get("raise"):
                    items.append(RuntimeError("probe boom"))
                else:
                    items.append(snap_from(raw))
            if not items:
                items = [RuntimeError("probe must not be called")]
            probe = ScriptedProbe(items)
            clock = FakeClock()
            sleeper = FakeSleeper(clock)
            readback = WriteReadBack(probe, clock=clock, sleeper=sleeper)
            action = Action(**vector["action"])
            before = snap_from(vector["before"])
            result = readback.verify(
                action, element(), before, spec=spec_from(vector["spec"]))
            expected = vector["expected"]
            self.assertEqual(
                (result.ok, result.reason_code, result.attempts),
                (expected["ok"], expected["reason_code"],
                 expected["attempts"]),
                f"{vector['name']}: {result.detail}")


class WriteReadBackTests(unittest.TestCase):
    def test_type_defaults_to_value_equals_action_text(self):
        probe = ScriptedProbe([snap(value="hello")])
        readback, _, _ = make_readback(probe)
        action = Action(kind="type", text="hello", target="element")
        result = readback.verify(action, element(), snap(value=""))
        self.assertTrue(result.ok)
        self.assertEqual(result.reason_code, "ok")
        self.assertEqual(result.attempts, 1)

    def test_explicit_spec_overrides_type_default(self):
        probe = ScriptedProbe([snap(value="something else")])
        readback, _, _ = make_readback(probe)
        action = Action(kind="type", text="hello", target="element")
        spec = ReadBackSpec(kind="target_present")
        result = readback.verify(action, element(), snap(value=""), spec=spec)
        self.assertTrue(result.ok)

    def test_default_spec_is_used_when_argument_missing(self):
        probe = ScriptedProbe([snap(present=False)])
        readback, _, _ = make_readback(
            probe, default_spec=ReadBackSpec(kind="target_present"))
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap(present=False))
        self.assertEqual(result.reason_code, "readback_mismatch")

    def test_state_changed_on_click(self):
        probe = ScriptedProbe([snap(frame="frame-a"),
                               snap(frame="frame-b")])
        readback, _, _ = make_readback(probe)
        result = readback.verify(
            Action(kind="click", text="ok"), element(), snap(frame="frame-a"))
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)

    def test_mismatch_and_timeout_are_bounded(self):
        probe = ScriptedProbe([snap(value="wrong")])
        readback, clock, sleeper = make_readback(probe)
        spec = ReadBackSpec(kind="value_equals", expected_value="right",
                            timeout_ms=120, max_attempts=8,
                            poll_interval_ms=50)
        result = readback.verify(Action(kind="type", text="right"), element(),
                                 snap(), spec=spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "readback_timeout")
        self.assertEqual(result.attempts, 3)
        self.assertLessEqual(result.attempts, spec.max_attempts)
        self.assertEqual(sleeper.sleeps, [50, 50, 50])
        self.assertEqual(clock.now, 150)

    def test_max_attempts_bounds_without_timeout(self):
        probe = ScriptedProbe([snap(value="wrong")])
        readback, _, _ = make_readback(probe)
        spec = ReadBackSpec(kind="value_equals", expected_value="right",
                            timeout_ms=10_000, max_attempts=4,
                            poll_interval_ms=10)
        result = readback.verify(Action(kind="type", text="right"), element(),
                                 snap(), spec=spec)
        self.assertEqual(result.reason_code, "readback_mismatch")
        self.assertEqual(result.attempts, 4)
        self.assertEqual(probe.calls, 4)

    def test_probe_raise_snapshot_error_and_none_fail_closed(self):
        raising_probe = ScriptedProbe([RuntimeError("boom")])
        readback, _, _ = make_readback(raising_probe)
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap())
        self.assertEqual(result.reason_code, "readback_error")
        self.assertEqual(result.attempts, 8)

        readback, _, _ = make_readback(
            ScriptedProbe([snap(error="driver down")]))
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap())
        self.assertEqual(result.reason_code, "readback_error")

        none_probe = ScriptedProbe([None])
        readback, _, _ = make_readback(none_probe)
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap())
        self.assertEqual(result.reason_code, "readback_error")
        self.assertEqual(none_probe.calls, 8)

    def test_missing_probe_or_bad_before_is_unavailable(self):
        readback, _, _ = make_readback(None)
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap())
        self.assertEqual(result.reason_code, "readback_unavailable")
        self.assertEqual(result.attempts, 0)

        readback, _, _ = make_readback(ScriptedProbe([snap()]))
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap(error="before failed"))
        self.assertEqual(result.reason_code, "readback_unavailable")

        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 None)
        self.assertEqual(result.reason_code, "readback_unavailable")

    def test_unknown_kind_and_zero_attempts_are_readback_error(self):
        readback, _, _ = make_readback(ScriptedProbe([snap()]))
        result = readback.verify(
            Action(kind="click", text="ok"), element(), snap(),
            spec=ReadBackSpec(kind="bogus"))
        self.assertEqual(result.reason_code, "readback_error")
        self.assertEqual(result.attempts, 0)

        result = readback.verify(
            Action(kind="click", text="ok"), element(), snap(),
            spec=ReadBackSpec(kind="state_changed", max_attempts=0))
        self.assertEqual(result.reason_code, "readback_error")
        self.assertEqual(result.attempts, 0)

    def test_capture_before_fail_closed(self):
        readback, _, _ = make_readback(ScriptedProbe([RuntimeError("down")]))
        snapshot, reason = readback.capture_before(
            Action(kind="click", text="ok"), element())
        self.assertIsNone(snapshot)
        self.assertIn("readback_unavailable", reason)

        readback, _, _ = make_readback(ScriptedProbe([None]))
        snapshot, reason = readback.capture_before(
            Action(kind="click", text="ok"), element())
        self.assertIsNone(snapshot)
        self.assertIn("readback_unavailable", reason)

        good = snap()
        readback, _, _ = make_readback(ScriptedProbe([good]))
        snapshot, reason = readback.capture_before(
            Action(kind="click", text="ok"), element())
        self.assertEqual(snapshot, good)
        self.assertEqual(reason, "")

    def test_evidence_hash_never_contains_raw_typed_text(self):
        secret = "correct-horse-battery-staple"
        probe = ScriptedProbe([snap(value=secret)])
        readback, _, _ = make_readback(probe)
        action = Action(kind="type", text=secret, target="element")
        result = readback.verify(action, element(), snap(value=""))
        self.assertTrue(result.ok)
        blob = repr(result)
        self.assertNotIn(secret, blob)
        expected_fields = {
            "window_key": "win-1",
            "frame_sha256": "frame-a",
            "target_present": True,
            "target_enabled": True,
            "target_value_sha256": hashlib.sha256(
                secret.encode("utf-8")).hexdigest(),
            "attempts": 1,
        }
        canonical = json.dumps(expected_fields, sort_keys=True,
                               separators=(",", ":")).encode()
        self.assertEqual(result.evidence_sha256,
                         hashlib.sha256(canonical).hexdigest())
        # Failure path also hashes only, never stores the secret.
        fail_probe = ScriptedProbe([snap(value="wrong")])
        fail_readback, _, _ = make_readback(fail_probe)
        failed = fail_readback.verify(
            action, element(), snap(value=""),
            spec=ReadBackSpec(kind="value_equals", expected_value=secret,
                              max_attempts=2, poll_interval_ms=0))
        self.assertFalse(failed.ok)
        self.assertNotIn(secret, repr(failed))
        self.assertEqual(len(failed.evidence_sha256), 64)

    def test_before_after_hashes_change_with_state(self):
        probe = ScriptedProbe([snap(frame="frame-b")])
        readback, _, _ = make_readback(probe)
        result = readback.verify(Action(kind="click", text="ok"), element(),
                                 snap(frame="frame-a"))
        self.assertNotEqual(result.before_sha256, result.after_sha256)
        self.assertEqual(len(result.before_sha256), 64)
        self.assertEqual(len(result.after_sha256), 64)


class PropertyTests(unittest.TestCase):
    def test_random_specs_never_exceed_attempt_budget_and_time_monotonic(self):
        rng = random.Random(99)
        for _ in range(100):
            max_attempts = rng.randint(1, 8)
            timeout = rng.randint(0, 600)
            poll = rng.choice([0, 10, 50, 100])
            spec = ReadBackSpec(kind="value_equals", expected_value="yes",
                                timeout_ms=timeout, max_attempts=max_attempts,
                                poll_interval_ms=poll)
            probe = ScriptedProbe([snap(value="no")])
            clock = FakeClock()
            sleeper = FakeSleeper(clock)
            readback = WriteReadBack(probe, clock=clock, sleeper=sleeper)
            result = readback.verify(
                Action(kind="type", text="yes"), element(), snap(value=""),
                spec=spec)
            self.assertFalse(result.ok)
            self.assertLessEqual(result.attempts, max_attempts)
            self.assertEqual(result.attempts, probe.calls)
            self.assertTrue(all(ms >= 0 for ms in sleeper.sleeps))
            self.assertEqual(sum(sleeper.sleeps), clock.now)
            if result.reason_code == "readback_timeout":
                self.assertGreaterEqual(clock.now, timeout)

    def test_random_snapshots_accept_only_matching_value(self):
        rng = random.Random(7)
        for _ in range(100):
            target = rng.choice(["a", "b", "", "hello world"])
            seen = target if rng.random() > 0.4 else target + "x"
            present = rng.random() > 0.1
            enabled = rng.random() > 0.1
            probe = ScriptedProbe([snap(present=present, enabled=enabled,
                                        value=seen)])
            readback, _, _ = make_readback(probe)
            result = readback.verify(
                Action(kind="type", text=target), element(), snap(value=""),
                spec=ReadBackSpec(kind="value_equals", expected_value=target,
                                  max_attempts=1, timeout_ms=100,
                                  poll_interval_ms=0))
            self.assertEqual(result.ok, present and enabled and seen == target)


if __name__ == "__main__":
    unittest.main()
