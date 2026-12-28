"""Tests for savvy.failure_classifier: UI-state/precondition vs grounding."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.failure_classifier import (  # noqa: E402
    FAILURE_CLASSES,
    GATE_REFUSAL,
    GROUNDING,
    MAX_STEPS,
    PARSE_FAILURE,
    PREMATURE_DONE,
    SETUP_ERROR,
    UI_STATE_PRECONDITION,
    classify_local_record,
    classify_osworld_results,
    classify_osworld_task,
    summarize,
)


def local_record(**overrides):
    record = {
        "id": "task-1",
        "success": False,
        "actions": [],
        "refusals": 0,
        "parse_errors": 0,
        "done_emitted": False,
        "steps": 3,
        "max_steps": 6,
    }
    record.update(overrides)
    return record


def click(x, y, **extra):
    action = {"action": "click", "x": x, "y": y}
    action.update(extra)
    return action


class LocalRecordClassificationTests(unittest.TestCase):
    def test_passed_record_has_no_failure_class(self):
        result = classify_local_record(local_record(success=True))
        self.assertTrue(result["passed"])
        self.assertIsNone(result["failure_class"])

    def test_gate_refusal(self):
        record = local_record(actions=[click(100, 100, allowed=False,
                                             reasons=["outside_manifest"])])
        self.assertEqual(classify_local_record(record)["failure_class"], GATE_REFUSAL)
        record = local_record(refusals=1)
        self.assertEqual(classify_local_record(record)["failure_class"], GATE_REFUSAL)

    def test_unparseable_refusal_is_parse_failure(self):
        record = local_record(
            parse_errors=1, refusals=1,
            actions=[{"action": "invalid", "allowed": False,
                      "reasons": ["forbidden_target:unparseable"]}])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], PARSE_FAILURE)
        self.assertEqual(result["signals"]["refusals"], 0)
        self.assertEqual(result["signals"]["unparseable_refusals"], 1)

    def test_precondition_kind_is_ui_state(self):
        record = local_record(actions=[click(100, 100, precondition="repeat_noop")])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["precondition_kinds"], ["repeat_noop"])

    def test_noop_click_is_ui_state(self):
        record = local_record(actions=[click(100, 100, noop=True)])
        self.assertEqual(classify_local_record(record)["failure_class"], UI_STATE_PRECONDITION)

    def test_repeated_click_point_is_ui_state(self):
        record = local_record(actions=[click(100, 100), click(104, 103)])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["repeat_clicks"], 1)

    def test_non_consecutive_repeat_is_not_flagged(self):
        record = local_record(actions=[click(100, 100), click(500, 400), click(100, 100)])
        result = classify_local_record(record)
        self.assertEqual(result["signals"]["repeat_clicks"], 0)
        self.assertEqual(result["failure_class"], GROUNDING)

    def test_duplicate_type_is_ui_state(self):
        record = local_record(actions=[
            click(100, 100),
            {"action": "type", "text": "hello"},
            {"action": "type", "text": "hello"},
        ])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["duplicate_type"], 1)

    def test_non_consecutive_duplicate_type_is_not_flagged(self):
        record = local_record(actions=[
            click(100, 100),
            {"action": "type", "text": "hello"},
            click(400, 300),
            {"action": "type", "text": "hello"},
        ])
        result = classify_local_record(record)
        self.assertEqual(result["signals"]["duplicate_type"], 0)
        self.assertEqual(result["failure_class"], GROUNDING)

    def test_type_without_click_is_ui_state(self):
        record = local_record(actions=[{"action": "type", "text": "hello"}])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["type_without_focus"], 1)

    def test_repair_kinds_do_not_mark_ui_state(self):
        record = local_record(steps=6, max_steps=6, actions=[
            click(100, 100, precondition="focus_repair"),
            click(400, 300),
        ])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], MAX_STEPS)
        self.assertEqual(result["signals"]["precondition_kinds"], [])
        self.assertEqual(result["signals"]["repair_kinds"], ["focus_repair"])

    def test_repaired_types_are_not_type_without_focus(self):
        record = local_record(actions=[
            {"action": "type", "text": "hello", "precondition": "focus_repair"},
            {"action": "type", "text": "world", "precondition": "advance_field"},
        ])
        result = classify_local_record(record)
        self.assertEqual(result["signals"]["type_without_focus"], 0)
        self.assertEqual(result["signals"]["repair_kinds"], ["advance_field", "focus_repair"])
        self.assertEqual(result["failure_class"], GROUNDING)

    def test_noop_clicks_not_double_counted(self):
        record = local_record(noop_clicks=2, actions=[
            click(100, 100, noop=True),
            click(200, 200, noop=True),
        ])
        result = classify_local_record(record)
        self.assertEqual(result["signals"]["noop_clicks"], 2)

    def test_parse_failure(self):
        record = local_record(parse_errors=1, actions=[click(100, 100), click(400, 300)])
        self.assertEqual(classify_local_record(record)["failure_class"], PARSE_FAILURE)

    def test_premature_done(self):
        record = local_record(done_emitted=True, actions=[click(100, 100)])
        self.assertEqual(classify_local_record(record)["failure_class"], PREMATURE_DONE)

    def test_max_steps(self):
        record = local_record(steps=6, max_steps=6, actions=[click(100, 100)])
        self.assertEqual(classify_local_record(record)["failure_class"], MAX_STEPS)

    def test_grounding_residual(self):
        record = local_record(steps=2, actions=[click(100, 100), click(400, 300)])
        result = classify_local_record(record)
        self.assertEqual(result["failure_class"], GROUNDING)
        self.assertEqual(result["signals"]["repeat_clicks"], 0)

    def test_priority_refusal_beats_precondition_and_parse(self):
        record = local_record(
            refusals=1, parse_errors=2, done_emitted=True,
            actions=[click(100, 100, precondition="disabled_target")])
        self.assertEqual(classify_local_record(record)["failure_class"], GATE_REFUSAL)

    def test_priority_precondition_beats_parse_and_done(self):
        record = local_record(
            parse_errors=1, done_emitted=True,
            actions=[click(100, 100, precondition="type_without_focus")])
        self.assertEqual(classify_local_record(record)["failure_class"], UI_STATE_PRECONDITION)


class OSWorldTaskClassificationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def make_task(self, name, *, result="0", summary=None, actions=None):
        task = self.tmp / name
        task.mkdir(parents=True)
        if result is not None:
            (task / "result.txt").write_text(result, encoding="utf-8")
        if summary is not None:
            (task / "savvy_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        if actions is not None:
            lines = [json.dumps({"action": action}) for action in actions]
            (task / "traj.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return task

    def test_missing_result_is_setup_error(self):
        task = self.make_task("t-setup", result=None)
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], SETUP_ERROR)
        self.assertFalse(result["passed"])

    def test_passed_task(self):
        task = self.make_task("t-pass", result="1", summary={"steps": 4})
        result = classify_osworld_task(task)
        self.assertTrue(result["passed"])
        self.assertIsNone(result["failure_class"])

    def test_blocked_action_is_gate_refusal(self):
        task = self.make_task("t-gate", summary={"blocked": 1, "steps": 3})
        self.assertEqual(classify_osworld_task(task)["failure_class"], GATE_REFUSAL)

    def test_repeated_clicks_are_ui_state(self):
        task = self.make_task("t-repeat", summary={"steps": 3}, actions=[
            "pyautogui.click(100, 100)",
            "pyautogui.click(103, 102)",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["repeat_clicks"], 1)

    def test_type_without_click_is_ui_state(self):
        task = self.make_task("t-type", summary={"steps": 2}, actions=[
            "pyautogui.write('hello')",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["type_without_focus"], 1)

    def test_type_after_click_is_not_flagged(self):
        task = self.make_task("t-type-ok", summary={"steps": 3}, actions=[
            "pyautogui.click(100, 100)",
            "pyautogui.write('hello')",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], GROUNDING)
        self.assertEqual(result["signals"]["type_without_focus"], 0)

    def test_multiline_action_click_then_write(self):
        task = self.make_task("t-multiline", summary={"steps": 3}, actions=[
            "pyautogui.click(100, 100)\ntime.sleep(0.5)\npyautogui.write('hello')",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], GROUNDING)
        self.assertEqual(result["signals"]["type_without_focus"], 0)

    def test_duplicate_write_is_ui_state(self):
        task = self.make_task("t-dup", summary={"steps": 3}, actions=[
            "pyautogui.click(100, 100)",
            "pyautogui.write('hello')",
            "pyautogui.write('hello')",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["failure_class"], UI_STATE_PRECONDITION)
        self.assertEqual(result["signals"]["duplicate_type"], 1)

    def test_non_consecutive_clicks_are_not_repeats(self):
        task = self.make_task("t-nonconsec", summary={"steps": 4}, actions=[
            "pyautogui.click(100, 100)",
            "pyautogui.hotkey('ctrl', 'a')",
            "pyautogui.click(100, 100)",
        ])
        result = classify_osworld_task(task)
        self.assertEqual(result["signals"]["repeat_clicks"], 0)
        self.assertEqual(result["failure_class"], GROUNDING)

    def test_parse_failure(self):
        task = self.make_task("t-parse", summary={"parse_failed": 1, "steps": 3})
        self.assertEqual(classify_osworld_task(task)["failure_class"], PARSE_FAILURE)

    def test_premature_done(self):
        task = self.make_task("t-done", summary={"done": 1, "steps": 3})
        self.assertEqual(classify_osworld_task(task)["failure_class"], PREMATURE_DONE)

    def test_max_steps(self):
        task = self.make_task("t-max", summary={"steps": 15})
        self.assertEqual(classify_osworld_task(task)["failure_class"], MAX_STEPS)

    def test_grounding_residual(self):
        task = self.make_task("t-ground", summary={"steps": 4}, actions=[
            "pyautogui.click(100, 100)",
            "pyautogui.click(400, 300)",
        ])
        self.assertEqual(classify_osworld_task(task)["failure_class"], GROUNDING)

    def test_classify_results_and_summarize(self):
        root = self.tmp / "results"
        for condition, result, summary in (
            ("gate-on", "1", {"steps": 2}),
            ("gate-on", "0", {"blocked": 1, "steps": 3}),
            ("gate-off", "0", {"steps": 3}),
            ("gate-off", "0", {"steps": 15}),
        ):
            domain = root / condition / "chrome"
            task = domain / f"task-{condition}-{result}-{summary.get('steps')}"
            task.mkdir(parents=True)
            (task / "result.txt").write_text(result, encoding="utf-8")
            (task / "savvy_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        report = classify_osworld_results(root, max_steps=15)
        on = report["conditions"]["gate-on"]
        off = report["conditions"]["gate-off"]
        self.assertEqual(on["total"], 2)
        self.assertEqual(on["passed"], 1)
        self.assertEqual(on["classes"][GATE_REFUSAL], 1)
        self.assertEqual(off["passed"], 0)
        self.assertEqual(off["classes"][MAX_STEPS], 1)
        self.assertEqual(off["classes"][GROUNDING], 1)
        self.assertEqual(len(report["tasks"]), 4)

    def test_summarize_counts_all_classes(self):
        records = [
            {"passed": True},
            {"passed": False, "failure_class": GROUNDING},
            {"passed": False, "failure_class": GROUNDING},
            {"passed": False, "failure_class": UI_STATE_PRECONDITION},
        ]
        summary = summarize(records)
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["failed"], 3)
        self.assertEqual(summary["classes"][GROUNDING], 2)
        self.assertEqual(summary["classes"][UI_STATE_PRECONDITION], 1)
        self.assertEqual(set(summary["classes"]), set(FAILURE_CLASSES))


if __name__ == "__main__":
    unittest.main()
