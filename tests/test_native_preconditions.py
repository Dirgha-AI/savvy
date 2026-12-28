"""Tests for savvy.preconditions and its integration in the native loop."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.native_actions import NativeAction, parse_native_action  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop,
    ScriptedTransport,
    StaticObserver,
    StepRecord,
)
from savvy.observe import Observation  # noqa: E402
from savvy.preconditions import PreconditionChecker, element_at  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class FakeActuator:
    def __init__(self):
        self.calls = []

    def act(self, action, element, point, width=1080, height=2400, approved=False, **kwargs):
        self.calls.append({"action": action, "element": element, "point": point})
        return ActOutcome(status="executed", action=action,
                          command=f"{action.kind} {action.target}".strip(),
                          receipt_hash="f" * 64, reason="dispatched")


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


def obs_with(elements, width=1280, height=800):
    return Observation(frame=PNG, width=width, height=height, changed=[],
                       elements=list(elements), frame_sha256="a" * 64)


DISABLED_BUTTON = Element(ref=2, source="uia", role="button", name="Save",
                          bounds=(100, 100, 200, 50), enabled=False, score=1.0)
ENABLED_BUTTON = Element(ref=3, source="uia", role="button", name="Save",
                         bounds=(100, 100, 200, 50), enabled=True, score=1.0)
SEARCH_INPUT = Element(ref=4, source="uia", role="input", name="Search",
                       bounds=(100, 100, 400, 40), enabled=True, score=1.0)
SCREEN = Element(ref=1, source="pixel", role="screen", name="screen",
                 bounds=(0, 0, 1280, 800), enabled=True, score=1.0)


class PreconditionCheckerTests(unittest.TestCase):
    def test_empty_type_is_blocked(self):
        checker = PreconditionChecker()
        native = NativeAction(name="type", text="   ")
        result = checker.check(native, obs_with([SCREEN]), [])
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "empty_type")
        self.assertIn("no text", result.hint)

    def test_disabled_target_is_blocked(self):
        checker = PreconditionChecker()
        native = parse_native_action(click_reply(150, 150), model_id="indeed-ui-8b")
        result = checker.check(native, obs_with([SCREEN, DISABLED_BUTTON]), [])
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "disabled_target")
        self.assertIn("Save", result.hint)

    def test_enabled_target_passes(self):
        checker = PreconditionChecker()
        native = parse_native_action(click_reply(150, 150), model_id="indeed-ui-8b")
        result = checker.check(native, obs_with([SCREEN, ENABLED_BUTTON]), [])
        self.assertTrue(result.ok)

    def test_type_without_focus_blocks_until_focus_evidence(self):
        checker = PreconditionChecker()
        typing = parse_native_action("Action: type(content='hello')", model_id="indeed-ui-8b")
        obs = obs_with([SCREEN, SEARCH_INPUT])
        self.assertEqual(checker.check(typing, obs, []).kind, "type_without_focus")

        focused = types.SimpleNamespace(ref=5, source="uia", role="input", name="Search",
                                        bounds=(100, 100, 400, 40), enabled=True,
                                        score=1.0, focused=True)
        self.assertTrue(checker.check(typing, obs_with([SCREEN, focused]), []).ok)

        click = parse_native_action(click_reply(200, 150), model_id="indeed-ui-8b")
        step = StepRecord(index=1, action=click, status="executed")
        self.assertTrue(checker.check(typing, obs, [step]).ok)

    def test_type_passes_without_editable_elements(self):
        checker = PreconditionChecker()
        typing = parse_native_action("Action: type(content='hello')", model_id="indeed-ui-8b")
        self.assertTrue(checker.check(typing, obs_with([SCREEN]), []).ok)
        self.assertTrue(checker.check(typing, obs_with([]), []).ok)

    def test_repeat_noop_after_unchanged_frame(self):
        checker = PreconditionChecker()
        click = parse_native_action(click_reply(500, 500), model_id="indeed-ui-8b")
        obs = obs_with([SCREEN])
        checker.note_action(click, "b" * 64, live=True)
        checker.note_observation("b" * 64)
        self.assertEqual(len(checker.noop_clicks), 1)
        result = checker.check(click, obs, [], live=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "repeat_noop")

    def test_changed_frame_is_not_a_noop(self):
        checker = PreconditionChecker()
        click = parse_native_action(click_reply(500, 500), model_id="indeed-ui-8b")
        checker.note_action(click, "b" * 64, live=True)
        checker.note_observation("c" * 64)
        self.assertEqual(checker.noop_clicks, [])
        self.assertTrue(checker.check(click, obs_with([SCREEN]), [], live=True).ok)

    def test_repeat_action_in_live_mode_only(self):
        checker = PreconditionChecker()
        click = parse_native_action(click_reply(500, 500), model_id="indeed-ui-8b")
        step = StepRecord(index=1, action=click, status="executed")
        obs = obs_with([SCREEN])
        self.assertTrue(checker.check(click, obs, [step], live=False).ok)
        result = checker.check(click, obs, [step], live=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "repeat_action")

    def test_repeat_action_allowed_when_frame_changed(self):
        checker = PreconditionChecker()
        click = parse_native_action(click_reply(500, 500), model_id="indeed-ui-8b")
        step = StepRecord(index=1, action=click, status="executed",
                          observation_sha256="old-frame")
        obs = obs_with([SCREEN])
        self.assertTrue(checker.check(click, obs, [step], live=True).ok)

    def test_disabled_checker_passes_everything(self):
        checker = PreconditionChecker(enabled=False)
        native = NativeAction(name="type", text="")
        self.assertTrue(checker.check(native, obs_with([SCREEN, DISABLED_BUTTON]), []).ok)

    def test_element_at_picks_smallest_containing(self):
        hit = element_at((150 / 1280, 120 / 800), [SCREEN, DISABLED_BUTTON], 1280, 800)
        self.assertEqual(hit.ref, 2)
        hit_enabled = element_at((150 / 1280, 120 / 800), [SCREEN, DISABLED_BUTTON],
                                 1280, 800, include_disabled=False)
        self.assertEqual(hit_enabled.ref, 1)
        self.assertIsNone(element_at(None, [SCREEN], 1280, 800))


class NativeLoopPreconditionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts_path = self.tmp / "receipts.jsonl"
        self.receipts = ReceiptLog(self.receipts_path)

    def make_loop(self, replies, **kwargs):
        transport = ScriptedTransport(replies)
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          model=kwargs.pop("model", "indeed-ui-8b"), **kwargs)
        return loop, transport

    def test_disabled_target_blocks_reflects_and_recovers(self):
        observer = StaticObserver(elements=[SCREEN, DISABLED_BUTTON])
        loop, transport = self.make_loop([
            click_reply(150, 150, "click save"),
            click_reply(900, 700, "click elsewhere"),
            "Action: finished(content='ok')",
        ], observer=observer, max_reflections=2)
        result = loop.run("save the form")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.precondition_blocks, 1)
        self.assertEqual([s.status for s in result.steps],
                         ["precondition_blocked", "dry_run", "done"])
        self.assertEqual(result.steps[0].precondition, "disabled_target")
        self.assertIn("disabled", result.steps[0].reflection)
        self.assertEqual(len(transport.calls), 3)
        kinds = [json.loads(line)["kind"]
                 for line in self.receipts_path.read_text().splitlines()]
        self.assertIn("native.precondition_blocked", kinds)
        ok, message = verify(self.receipts_path)
        self.assertTrue(ok, message)

    def test_type_without_focus_blocks_until_click_on_field(self):
        observer = StaticObserver(elements=[SCREEN, SEARCH_INPUT])
        loop, _ = self.make_loop([
            "Action: type(content='hello')",
            click_reply(200, 150, "click search field"),
            "Action: type(content='hello')",
            "Action: finished(content='ok')",
        ], observer=observer, max_reflections=2)
        result = loop.run("type hello")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.precondition_blocks, 1)
        self.assertEqual([s.status for s in result.steps],
                         ["precondition_blocked", "dry_run", "dry_run", "done"])
        self.assertEqual(result.steps[0].precondition, "type_without_focus")

    def test_precondition_exhausts_reflections(self):
        observer = StaticObserver(elements=[SCREEN, DISABLED_BUTTON])
        loop, _ = self.make_loop([
            click_reply(150, 150),
            click_reply(150, 150),
        ], observer=observer, max_reflections=1)
        result = loop.run("save")
        self.assertEqual(result.status, "precondition_blocked")
        self.assertEqual(result.precondition_blocks, 2)

    def test_preconditions_can_be_disabled(self):
        observer = StaticObserver(elements=[SCREEN, DISABLED_BUTTON])
        loop, _ = self.make_loop([
            click_reply(150, 150),
            "Action: finished(content='ok')",
        ], observer=observer, preconditions=False)
        result = loop.run("save")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.precondition_blocks, 0)
        self.assertEqual(result.steps[0].status, "dry_run")

    def test_dry_run_static_observer_type_still_passes(self):
        loop, _ = self.make_loop([
            "Action: type(content='quarterly report')",
            "Action: finished(content='ok')",
        ])
        result = loop.run("type the report")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.precondition_blocks, 0)

    def test_live_repeat_noop_click_is_blocked(self):
        actuator = FakeActuator()
        observer = StaticObserver(frame=PNG)
        loop, _ = self.make_loop([
            click_reply(500, 500),
            click_reply(500, 500),
            "Action: finished(content='ok')",
        ], mode="live", actuator=actuator, observer=observer, max_reflections=2)
        result = loop.run("click the button")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.precondition_blocks, 1)
        self.assertEqual([s.status for s in result.steps],
                         ["executed", "precondition_blocked", "done"])
        self.assertEqual(result.steps[1].precondition, "repeat_noop")
        self.assertEqual(len(actuator.calls), 1)

    def test_checker_state_resets_between_runs(self):
        actuator = FakeActuator()
        observer = StaticObserver(frame=PNG)
        transport = ScriptedTransport([
            click_reply(500, 500),
            "Action: finished(content='ok')",
            click_reply(500, 500),
            "Action: finished(content='ok')",
        ])
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          model="indeed-ui-8b", observer=observer,
                          mode="live", actuator=actuator, max_reflections=2)
        first = loop.run("click the button")
        self.assertEqual(first.status, "done")
        self.assertEqual(first.precondition_blocks, 0)
        self.assertEqual(len(loop.precondition_checker.noop_clicks), 1)
        second = loop.run("click the button again")
        self.assertEqual(second.status, "done")
        self.assertEqual(second.precondition_blocks, 0)
        self.assertEqual([s.status for s in second.steps], ["executed", "done"])
        self.assertEqual(len(actuator.calls), 2)


if __name__ == "__main__":
    unittest.main()
