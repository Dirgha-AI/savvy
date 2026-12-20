"""Facade tests: Savvy wires session, receipts, decider, planner and actuator."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.api import Savvy  # noqa: E402
from savvy.config import SavvyConfig  # noqa: E402
from savvy.decider import Judgment  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.identity_gate import (  # noqa: E402
    ElementKey, FreshEvidence, IdentityGate, TargetContext, WindowIdentity,
)
from savvy.locate import Element  # noqa: E402
from savvy.observe import Observation  # noqa: E402
from savvy.readback import (  # noqa: E402
    ReadBackSnapshot, WriteReadBack,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.session import SessionState  # noqa: E402


def _element(ref=1, bounds=(10, 10, 50, 20), enabled=True):
    return Element(ref=ref, source="uia", role="button", name="Save",
                   bounds=bounds, enabled=enabled, score=1.0)


class FakeObserver:
    def __init__(self, observation):
        self.observation = observation
        self.calls = []

    def observe(self, **kwargs):
        self.calls.append(kwargs)
        return self.observation


class FakePlanner:
    def __init__(self, commands):
        self.commands = list(commands)
        self.intents = []

    def plan(self, intent):
        self.intents.append(intent)
        return iter(self.commands)


class SavvyFacadeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"

    def _make(self, config=None, **kwargs):
        return Savvy(config or SavvyConfig(), ReceiptLog(self.path), **kwargs)

    def _records(self):
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def test_start_transitions_and_receipt(self):
        savvy = self._make()
        result = savvy.start()
        self.assertEqual(result, {"state": "listening", "mode": "dry-run"})
        self.assertEqual(savvy.session.state, SessionState.LISTENING)
        record = self._records()[-1]
        self.assertEqual(record["kind"], "session.start")
        self.assertEqual(record["payload"]["mode"], "dry-run")
        self.assertIn("decider", record["payload"]["components"])
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_stop(self):
        savvy = self._make()
        savvy.start()
        result = savvy.stop()
        self.assertEqual(result, {"state": "stopped"})
        self.assertEqual(savvy.session.state, SessionState.STOPPED)
        self.assertEqual(self._records()[-1]["kind"], "session.stop")

    def test_stop_without_start_forces_stopped(self):
        savvy = self._make()
        self.assertEqual(savvy.stop(), {"state": "stopped"})
        self.assertEqual(savvy.session.state, SessionState.STOPPED)
        self.assertTrue(self._records()[-1]["payload"]["forced"])

    def test_status_components(self):
        observer = FakeObserver(Observation(frame=None, width=1, height=1,
                                            changed=[], elements=[]))
        savvy = self._make(planner=FakePlanner([]), observer=observer)
        status = savvy.status()
        self.assertEqual(status["state"], "idle")
        self.assertEqual(status["mode"], "dry-run")
        self.assertEqual(status["receipt_seq"], 0)
        self.assertEqual(status["components"],
                         ["decider", "judge", "observer", "planner"])
        savvy.start()
        self.assertEqual(savvy.status()["receipt_seq"], 1)

    def test_decide_receipt_is_redacted(self):
        savvy = self._make()
        judgment = savvy.decide("should I reply to alice@example.com?")
        self.assertIsInstance(judgment, Judgment)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("alice@example.com", raw)
        self.assertIn("[EMAIL]", raw)
        self.assertEqual(self._records()[-1]["kind"], "judgment")

    def test_decide_accepts_one_token_decider(self):
        class OneToken:
            def decide(self, question, options):
                return (options[1], 0.9)

        savvy = self._make(decider=OneToken())
        judgment = savvy.decide("pick one", ["a", "b"])
        self.assertTrue(judgment.value)
        self.assertEqual(judgment.confidence, 0.9)

    def test_plan_without_planner_raises(self):
        savvy = self._make()
        with self.assertRaises(RuntimeError) as ctx:
            savvy.plan("open mail")
        self.assertEqual(str(ctx.exception), "no planner configured")
        self.assertEqual(self._records(), [])

    def test_plan_receipts_command_count(self):
        planner = FakePlanner(["click 1", "type hi"])
        savvy = self._make(planner=planner)
        commands = savvy.plan("open mail")
        self.assertEqual(commands, ["click 1", "type hi"])
        self.assertEqual(planner.intents, ["open mail"])
        record = self._records()[-1]
        self.assertEqual(record["kind"], "plan")
        self.assertEqual(record["payload"]["commands"], 2)
        self.assertEqual(record["payload"]["intent"], "open mail")

    def test_act_dry_run_grounded_element(self):
        savvy = self._make()
        outcome = savvy.act(Action(kind="click"), element=_element(), point=(20, 15))
        self.assertEqual(outcome.status, "dry_run")
        self.assertTrue(outcome.verdict.ok)
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        record = self._records()[-1]
        self.assertEqual(record["kind"], "actuation")
        self.assertTrue(record["payload"]["verdict_ok"])

    def test_act_rejects_ungrounded_point(self):
        savvy = self._make()
        outcome = savvy.act(Action(kind="click"), element=_element(), point=(500, 500))
        self.assertEqual(outcome.status, "verify_failed")

    def test_act_live_wires_identity_and_readback_plugs(self):
        window = WindowIdentity(app_id="notepad", pid=7, window_id="win-1")
        el = _element()
        el.stable_id = "save-btn"

        class Provider:
            def snapshot(self, *, timeout_ms=500):
                return FreshEvidence(
                    window=window, elements=(el,), frame_sha256="f2",
                    observation_seq=2, captured_at_ms=1050)

        class Executor:
            def __init__(self):
                self.calls = []

            def run(self, command):
                self.calls.append(command)
                return "ok"

        class Probe:
            def __init__(self):
                self.calls = 0

            def capture(self, action, element):
                self.calls += 1
                frame = "f1" if self.calls == 1 else "f2"
                return ReadBackSnapshot(
                    window_key="win-1", frame_sha256=frame,
                    target_present=True, target_enabled=True,
                    target_value="", captured_at_ms=1000 + self.calls)

        class Clock:
            def now_ms(self):
                return 0

        class Sleeper:
            def sleep_ms(self, ms):
                pass

        executor = Executor()
        probe = Probe()
        readback = WriteReadBack(probe, clock=Clock(), sleeper=Sleeper())
        provider = Provider()
        gate = IdentityGate(provider)
        savvy = self._make(
            config=SavvyConfig(mode="live"),
            actuator_executor=executor, identity_gate=gate,
            context_provider=provider, readback=readback)
        self.assertEqual(
            savvy.component_names(),
            ["actuator_executor", "context_provider", "decider",
             "identity_gate", "judge", "readback"])
        planned = TargetContext(
            window=window,
            element=ElementKey(role=el.role, name=el.name,
                               stable_id=el.stable_id, bounds=el.bounds,
                               source=el.source),
            frame_sha256="f1", observation_seq=1, captured_at_ms=1000)
        outcome = savvy.act(Action(kind="click"), element=el, point=(20, 15),
                            planned_context=planned)
        self.assertEqual(outcome.status, "executed")
        self.assertTrue(outcome.identity.ok)
        self.assertTrue(outcome.readback.ok)
        self.assertEqual(executor.calls, ["input tap 20 14"])
        self.assertEqual(probe.calls, 2)
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        payload = self._records()[-1]["payload"]
        self.assertTrue(payload["identity_ok"])
        self.assertTrue(payload["readback_ok"])

    def test_act_live_without_identity_plugs_fails_closed(self):
        executor_calls = []

        class Executor:
            def run(self, command):
                executor_calls.append(command)
                return "ok"

        savvy = self._make(config=SavvyConfig(mode="live"),
                           actuator_executor=Executor())
        outcome = savvy.act(Action(kind="click"), element=_element(),
                            point=(20, 15))
        self.assertEqual(outcome.status, "identity_failed")
        self.assertEqual(executor_calls, [])

    def test_observe_with_fake_observer(self):
        observation = Observation(frame=None, width=100, height=50,
                                  changed=[(0, 0), (64, 0)], elements=[_element()])
        observer = FakeObserver(observation)
        savvy = self._make(observer=observer)
        result = savvy.observe(use_uia=False)
        self.assertIs(result, observation)
        self.assertEqual(observer.calls, [{"use_uia": False}])
        record = self._records()[-1]
        self.assertEqual(record["kind"], "observe")
        payload = record["payload"]
        self.assertEqual((payload["changed"], payload["elements"]), (2, 1))
        self.assertFalse(payload["prompt_injection_detected"])
        self.assertFalse(payload["bot_block_or_captcha_detected"])
        self.assertEqual(payload["reasons"], [])
        self.assertEqual(payload["redacted_excerpt"], "")

    def test_observe_without_observer_is_none(self):
        self.assertIsNone(self._make().observe())

    def test_double_start_returns_error_dict(self):
        savvy = self._make()
        savvy.start()
        result = savvy.start()
        self.assertIn("error", result)
        self.assertEqual(result["state"], "listening")
        starts = [r for r in self._records() if r["kind"] == "session.start"]
        self.assertEqual(len(starts), 1)

    def test_redacted_hides_api_key(self):
        savvy = self._make(config=SavvyConfig(api_key="top-secret-key"))
        text = savvy.redacted()
        self.assertNotIn("top-secret-key", text)
        self.assertIn("***", text)

    def test_facade_imports_no_heavy_modules(self):
        # Import hygiene must be checked in a FRESH interpreter: test discovery
        # imports driver test modules into this process regardless of order.
        import os
        import subprocess
        from pathlib import Path

        code = (
            "import sys, savvy.api; "
            "heavy = {'torch','tensorflow','jax','transformers','sounddevice','mss','cv2','numpy'}; "
            "bad = heavy & set(m.split('.')[0] for m in sys.modules); "
            "assert not bad, bad; "
            "assert 'savvy.drivers.screen_win' not in sys.modules, 'screen driver imported'"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])


if __name__ == "__main__":
    unittest.main()
