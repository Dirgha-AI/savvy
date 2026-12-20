"""Actuator tests: the one-step ladder -- gate, approval, mode, identity,
verify, read-back, dispatch, receipt -- plus fail-closed handling.

A fake device executor, fake identity/read-back probes and a temporary
hash-chained ReceiptLog stand in for the real device: no screen, no network,
no secrets.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome, Actuator  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.identity_gate import (  # noqa: E402
    ElementKey, FreshEvidence, IdentityGate, TargetContext, WindowIdentity,
)
from savvy.locate import Element  # noqa: E402
from savvy.readback import (  # noqa: E402
    ReadBackSnapshot, ReadBackSpec, WriteReadBack,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402

WINDOW = WindowIdentity(app_id="notepad", pid=42, window_id="win-1",
                        origin="desktop")


class FakeExecutor:
    """Records commands; optionally raises to exercise the fail-closed path."""

    def __init__(self, result="ok", error=None):
        self.calls = []
        self.result = result
        self.error = error

    def run(self, command):
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return self.result


class FakeClock:
    def __init__(self, now=0):
        self.now = now

    def now_ms(self):
        return self.now


class FakeSleeper:
    def __init__(self, clock):
        self.clock = clock

    def sleep_ms(self, ms):
        self.clock.now += ms


class StaticProvider:
    def __init__(self, evidence):
        self.evidence = evidence
        self.calls = 0

    def snapshot(self, *, timeout_ms=500):
        self.calls += 1
        return self.evidence


class FakeReadBackProbe:
    """Returns the before snapshot then repeats the after snapshot(s)."""

    def __init__(self, before, after=None, error=None):
        self.before = before
        self.after = after if after is not None else before
        self.error = error
        self.calls = 0

    def capture(self, action, element):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.before if self.calls == 1 else self.after


def element(bounds=(10, 10, 100, 40), enabled=True, ref=3):
    return Element(ref=ref, source="uia", role="Button", name="OK",
                   bounds=bounds, enabled=enabled, score=1.0,
                   stable_id="ok-btn")


def snapshot(frame="frame-a", value="", present=True, enabled=True):
    return ReadBackSnapshot(window_key="win-1", frame_sha256=frame,
                            target_present=present, target_enabled=enabled,
                            target_value=value, captured_at_ms=1000)


def planned_for(el, seq=1, at=1000):
    return TargetContext(
        window=WINDOW,
        element=ElementKey(role=el.role, name=el.name,
                           stable_id=el.stable_id, bounds=el.bounds,
                           source=el.source),
        frame_sha256="frame-a", observation_seq=seq, captured_at_ms=at)


def fresh_for(el, seq=2, at=1050, win=WINDOW):
    return FreshEvidence(window=win, elements=(el,), frame_sha256="frame-b",
                         observation_seq=seq, captured_at_ms=at)


def wired(receipts, executor, el=None, after=None, provider=None,
          probe=None, spec=None):
    el = el or element()
    provider = provider or StaticProvider(fresh_for(el))
    probe = probe or FakeReadBackProbe(
        snapshot(), after or snapshot(frame="frame-b"))
    clock = FakeClock()
    readback = WriteReadBack(probe, clock=clock, sleeper=FakeSleeper(clock),
                             default_spec=spec)
    return Actuator(
        receipts, mode=ActuationMode.DRIVE, executor=executor,
        identity_gate=IdentityGate(provider), readback=readback), provider, probe


class ActuatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)

    def records(self):
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def assert_chain_ok(self, count=None):
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        if count is not None:
            self.assertEqual(len(self.records()), count)

    def test_hard_rule_is_blocked_and_receipted(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="script", text="sudo shutdown now"), None, None)
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("hard rule", outcome.reason)
        self.assertEqual(outcome.command, "")
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")
        self.assert_chain_ok(1)

    def test_needs_approval_then_approved_executes(self):
        executor = FakeExecutor()
        el = element()
        actuator, _, _ = wired(self.receipts, executor, el=el)
        action = Action(kind="click", text="delete file", target="element")
        pending = actuator.act(action, None, None)
        self.assertEqual(pending.status, "needs_approval")
        self.assertEqual(executor.calls, [])
        done = actuator.act(action, el, None, approved=True,
                            planned_context=planned_for(el))
        self.assertEqual(done.status, "executed")
        self.assertEqual(executor.calls, ["click delete file"])
        self.assertEqual([o.status for o in actuator.history],
                         ["needs_approval", "executed"])
        self.assert_chain_ok(2)

    def test_approved_confirm_still_dry_run_without_live_mode(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, executor=executor)
        outcome = actuator.act(Action(kind="click", text="delete file"), None, None,
                               approved=True)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(executor.calls, [])

    def test_mode_forbids_pixel_click_in_guide(self):
        actuator = Actuator(self.receipts, mode=ActuationMode.GUIDE,
                            executor=FakeExecutor())
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (50, 20))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("guide", outcome.reason)
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")

    def test_verifier_rejects_far_point(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (500, 500))
        self.assertEqual(outcome.status, "verify_failed")
        self.assertIsNotNone(outcome.verdict)
        self.assertFalse(outcome.verdict.ok)
        self.assertEqual(outcome.command, "")
        self.assert_chain_ok(1)

    def test_verifier_accepts_point_inside_bounds(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (50, 20))
        self.assertEqual(outcome.status, "dry_run")
        self.assertTrue(outcome.verdict.ok)

    def test_dry_run_never_calls_the_executor(self):
        executor = FakeExecutor(error=AssertionError("must not run"))
        actuator = Actuator(self.receipts, executor=executor)
        outcome = actuator.act(Action(kind="type", text="hello"), None, None)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(executor.calls, [])
        self.assertIn("input text", outcome.command)
        self.assert_chain_ok(1)

    def test_live_success_records_identity_readback_and_receipt_chain(self):
        executor = FakeExecutor()
        el = element(bounds=(500, 1100, 200, 200))
        actuator, provider, probe = wired(self.receipts, executor, el=el)
        outcome = actuator.act(Action(kind="click", text="ok"), el, (540, 1200),
                               planned_context=planned_for(el))
        self.assertIsInstance(outcome, ActOutcome)
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(outcome.command, "input tap 540 1200")
        self.assertEqual(executor.calls, ["input tap 540 1200"])
        self.assertTrue(outcome.identity.ok)
        self.assertEqual(outcome.identity.reason_code, "ok")
        self.assertTrue(outcome.readback.ok)
        self.assertEqual(outcome.readback.reason_code, "ok")
        self.assertEqual(outcome.receipt_hash, self.records()[-1]["hash"])
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "executed")
        self.assertTrue(payload["identity_ok"])
        self.assertEqual(payload["identity_reason"], "ok")
        self.assertTrue(payload["readback_ok"])
        self.assertEqual(payload["readback_reason"], "ok")
        self.assertEqual(payload["readback_attempts"], 1)
        self.assertEqual(len(payload["readback_evidence_sha256"]), 64)
        for phase in ("observe", "inference", "dispatch"):
            self.assertIn(phase, payload)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(probe.calls, 2)
        self.assert_chain_ok(1)

    def test_executor_exception_is_receipted_and_blocked(self):
        executor = FakeExecutor(error=RuntimeError("boom"))
        actuator, _, probe = wired(self.receipts, executor,
                                   el=element())
        outcome = actuator.act(Action(kind="type", text="hello"),
                               element(), None,
                               planned_context=planned_for(element()))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("boom", outcome.reason)
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")
        self.assertEqual(probe.calls, 1)  # before capture only; no read-back
        self.assert_chain_ok(1)

    def test_live_without_identity_fails_closed_before_dispatch(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor)
        outcome = actuator.act(Action(kind="type", text="hello"), None, None)
        self.assertEqual(outcome.status, "identity_failed")
        self.assertIn("identity_unavailable", outcome.reason)
        self.assertFalse(outcome.identity.ok)
        self.assertEqual(executor.calls, [])
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["identity_ok"], False)
        self.assertEqual(payload["identity_reason"], "identity_unavailable")
        self.assert_chain_ok(1)

    def test_live_missing_planned_context_fails_closed(self):
        executor = FakeExecutor()
        actuator, provider, _ = wired(self.receipts, executor)
        outcome = actuator.act(Action(kind="click", text="ok"), element(), None)
        self.assertEqual(outcome.status, "identity_failed")
        self.assertEqual(outcome.identity.reason_code, "identity_unavailable")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(executor.calls, [])

    def test_stale_target_and_wrong_window_fail_closed_pre_dispatch(self):
        el = element()
        cases = [
            (StaticProvider(fresh_for(el, seq=0, at=1000)), "stale_evidence"),
            (StaticProvider(fresh_for(el, seq=2, at=2000)), "stale_evidence"),
            (StaticProvider(fresh_for(
                el, win=WindowIdentity("notepad", 99, "win-1", origin="desktop"))),
             "wrong_window"),
        ]
        for provider, code in cases:
            executor = FakeExecutor()
            actuator, _, _ = wired(self.receipts, executor, el=el,
                                   provider=provider)
            outcome = actuator.act(Action(kind="click", text="ok"), el, None,
                                   planned_context=planned_for(el))
            self.assertEqual(outcome.status, "identity_failed")
            self.assertEqual(outcome.identity.reason_code, code)
            self.assertEqual(executor.calls, [])
            payload = self.records()[-1]["payload"]
            self.assertEqual(payload["identity_ok"], False)
            self.assertEqual(payload["identity_reason"], code)

    def test_live_write_without_readback_is_blocked_pre_dispatch(self):
        executor = FakeExecutor()
        el = element()
        provider = StaticProvider(fresh_for(el))
        actuator = Actuator(
            self.receipts, mode=ActuationMode.DRIVE, executor=executor,
            identity_gate=IdentityGate(provider))
        outcome = actuator.act(Action(kind="type", text="hello"), el, None,
                               planned_context=planned_for(el))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("readback_unavailable", outcome.reason)
        self.assertEqual(executor.calls, [])
        payload = self.records()[-1]["payload"]
        self.assertFalse(payload["readback_ok"])
        self.assertEqual(payload["readback_reason"], "readback_unavailable")

    def test_live_write_before_snapshot_failure_is_blocked(self):
        executor = FakeExecutor()
        el = element()
        actuator, _, probe = wired(
            self.receipts, executor, el=el,
            probe=FakeReadBackProbe(snapshot(), error=RuntimeError("probe down")))
        outcome = actuator.act(Action(kind="click", text="ok"), el, None,
                               planned_context=planned_for(el))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("readback_unavailable", outcome.reason)
        self.assertEqual(executor.calls, [])
        self.assertEqual(probe.calls, 1)

    def test_readback_mismatch_marks_failed_never_executed(self):
        executor = FakeExecutor()
        el = element()
        unchanged = snapshot(frame="frame-a")
        actuator, _, probe = wired(
            self.receipts, executor, el=el,
            probe=FakeReadBackProbe(unchanged, unchanged))
        outcome = actuator.act(Action(kind="click", text="ok"), el, None,
                               planned_context=planned_for(el))
        self.assertEqual(outcome.status, "readback_failed")
        self.assertIn("readback_mismatch", outcome.reason)
        self.assertEqual(executor.calls, ["click ok"])
        self.assertFalse(outcome.readback.ok)
        self.assertEqual(outcome.readback.reason_code, "readback_mismatch")
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "readback_failed")
        self.assertFalse(payload["readback_ok"])
        self.assertEqual(payload["readback_reason"], "readback_mismatch")
        self.assertEqual(payload["readback_attempts"], 8)
        self.assert_chain_ok(1)

    def test_readback_timeout_marks_failed(self):
        executor = FakeExecutor()
        el = element()
        unchanged = snapshot(frame="frame-a")
        spec = ReadBackSpec(kind="state_changed", timeout_ms=100,
                            max_attempts=8, poll_interval_ms=50)
        actuator, _, _ = wired(
            self.receipts, executor, el=el,
            probe=FakeReadBackProbe(unchanged, unchanged), spec=spec)
        outcome = actuator.act(Action(kind="click", text="ok"), el, None,
                               planned_context=planned_for(el),
                               readback_spec=spec)
        self.assertEqual(outcome.status, "readback_failed")
        self.assertEqual(outcome.readback.reason_code, "readback_timeout")
        self.assertLessEqual(outcome.readback.attempts, 8)

    def test_type_value_readback_uses_action_text_and_never_stores_it(self):
        executor = FakeExecutor()
        el = element()
        secret = "top secret typed text 123"
        after = snapshot(frame="frame-b", value=secret)
        actuator, _, _ = wired(
            self.receipts, executor, el=el,
            probe=FakeReadBackProbe(snapshot(), after))
        outcome = actuator.act(Action(kind="type", text=secret), el, None,
                               planned_context=planned_for(el))
        self.assertEqual(outcome.status, "executed")
        self.assertTrue(outcome.readback.ok)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn(secret, repr(outcome.readback))
        self.assertNotIn(secret, outcome.reason)
        self.assertEqual(len(outcome.readback.evidence_sha256), 64)
        self.assert_chain_ok(1)

    def test_secret_typed_then_failed_readback_keeps_hash_only(self):
        executor = FakeExecutor()
        el = element()
        secret = "super secret value 999"
        wrong = snapshot(frame="frame-b", value="not it")
        actuator, _, _ = wired(
            self.receipts, executor, el=el,
            probe=FakeReadBackProbe(snapshot(), wrong))
        outcome = actuator.act(Action(kind="type", text=secret), el, None,
                               planned_context=planned_for(el))
        self.assertEqual(outcome.status, "readback_failed")
        self.assertIn("readback_mismatch", outcome.reason)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn(secret, outcome.reason)
        self.assert_chain_ok(1)

    def test_dry_run_and_guide_make_no_probe_calls(self):
        el = element()
        provider = StaticProvider(fresh_for(el))
        probe = FakeReadBackProbe(snapshot(), snapshot(frame="frame-b"))
        clock = FakeClock()
        readback = WriteReadBack(probe, clock=clock, sleeper=FakeSleeper(clock))
        actuator = Actuator(
            self.receipts, mode=ActuationMode.DRY_RUN, executor=FakeExecutor(),
            identity_gate=IdentityGate(provider), readback=readback)
        outcome = actuator.act(Action(kind="type", text="hello"), el, None)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(probe.calls, 0)

        guide = Actuator(
            self.receipts, mode=ActuationMode.GUIDE, executor=FakeExecutor(),
            identity_gate=IdentityGate(provider), readback=readback)
        outcome = guide.act(Action(kind="say", text="look here"), None, None)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(probe.calls, 0)

        live_guidance = Actuator(
            self.receipts, mode=ActuationMode.DRIVE, executor=FakeExecutor(),
            identity_gate=IdentityGate(provider), readback=readback)
        outcome = live_guidance.act(Action(kind="read", target="element"), None, None)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(probe.calls, 0)

    def test_live_without_executor_raises_after_receipting(self):
        el = element()
        actuator, _, _ = wired(self.receipts, None, el=el)
        with self.assertRaises(ValueError):
            actuator.act(Action(kind="type", text="hello"), el, None,
                         planned_context=planned_for(el))
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")
        self.assert_chain_ok(1)

    def test_receipts_never_carry_credential_text(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="type", text="password is hunter2"),
                               None, None)
        self.assertEqual(outcome.status, "blocked")
        self.assertNotIn("hunter2", self.path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
