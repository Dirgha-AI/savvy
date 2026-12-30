"""OSWorld harness tests: task loading, gated driver, results, receipts, baseline."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.osworld import (  # noqa: E402
    OsworldError, OsworldProvider, OsworldTask, check_baseline, load_task,
    load_tasks, run_suite, run_task,
)
from savvy.osworld_cli import main as osworld_cli  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


def task_dict(task_id="task-1", instruction="Open the settings app", **extra):
    data = {"id": task_id, "instruction": instruction, "snapshot": "clean",
            "evaluator": {"func": "check_done", "result": {"type": "exact"}},
            "config": [{"type": "execute", "parameters": {"command": "true"}}],
            "related_apps": ["desktop"]}
    data.update(extra)
    return data


def write_task(root: Path, task_id: str, *, domain: str = "") -> Path:
    directory = root / domain / task_id if domain else root / task_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "task.json").write_text(json.dumps(task_dict(task_id)), encoding="utf-8")
    return directory


class FakeProvider(OsworldProvider):
    def __init__(self, result: float = 1.0, *, fail_reset: bool = False,
                 fail_evaluate: bool = False):
        self.result = result
        self.fail_reset = fail_reset
        self.fail_evaluate = fail_evaluate
        self.resets: list[str] = []
        self.actions: list[str] = []

    def reset(self, task):
        if self.fail_reset:
            raise RuntimeError("no vm")
        self.resets.append(task.snapshot)

    def evaluate(self, task):
        if self.fail_evaluate:
            raise RuntimeError("evaluator down")
        return self.result

    def execute(self, action, task):
        self.actions.append(action)


def scripted(*actions):
    items = list(actions)

    def agent(task, step, observation):
        return items[step] if step < len(items) else None

    return agent


class LoadTests(unittest.TestCase):
    def test_load_dir_and_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single = write_task(root, "task-1")
            task = load_task(single)
            self.assertEqual(task.task_id, "task-1")
            self.assertEqual(task.snapshot, "clean")
            write_task(root, "task-2", domain="chrome")
            tasks = load_tasks(root)
            self.assertEqual(sorted(t.task_id for t in tasks), ["task-1", "task-2"])
            by_id = {t.task_id: t for t in tasks}
            self.assertEqual(by_id["task-2"].domain, "chrome")

    def test_load_json_and_jsonl_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tasks.json").write_text(json.dumps([task_dict("a"), task_dict("b")]),
                                             encoding="utf-8")
            (root / "tasks.jsonl").write_text(
                json.dumps(task_dict("c")) + "\n" + json.dumps(task_dict("d")) + "\n",
                encoding="utf-8")
            self.assertEqual([t.task_id for t in load_tasks(root / "tasks.json")], ["a", "b"])
            self.assertEqual([t.task_id for t in load_tasks(root / "tasks.jsonl")], ["c", "d"])

    def test_invalid_tasks_fail_closed(self):
        cases = [
            {"instruction": "x"},  # no id
            {"id": "../escape", "instruction": "x"},
            {"id": "t1", "instruction": "   "},
            {"id": "t1", "instruction": "x", "evaluator": {"result": {}}},
            {"id": "t1", "instruction": "x", "config": "nope"},
        ]
        for case in cases:
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "task.json"
                    path.write_text(json.dumps(case), encoding="utf-8")
                    with self.assertRaises(OsworldError):
                        load_task(path)

    def test_empty_tree_and_missing_path_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OsworldError) as ctx:
                load_tasks(tmp)
            self.assertEqual(ctx.exception.code, "osworld_tasks_empty")
        with self.assertRaises(OsworldError):
            load_tasks("/nonexistent/tasks.json")


class RunTaskTests(unittest.TestCase):
    def test_passing_task_writes_osworld_layout_and_receipt(self):
        task = OsworldTask(task_id="task-1", instruction="Type ada",
                           snapshot="clean", domain="desktop")
        provider = FakeProvider(result=1.0)
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
            record = run_task(task, provider=provider, agent=scripted(
                "pyautogui.click(10, 10)", "pyautogui.write('ada')", "DONE"),
                out_dir=tmp, max_steps=5, receipts=receipts)
            out = Path(tmp) / "task-1"
            self.assertTrue(record["passed"])
            self.assertEqual(record["failure_class"], None)
            self.assertEqual(json.loads((out / "result.txt").read_text()), 1.0)
            traj = [json.loads(line) for line in (out / "traj.jsonl").read_text().splitlines()]
            self.assertEqual([row["response"] for row in traj], ["ok", "ok", "done"])
            summary = json.loads((out / "savvy_summary.json").read_text())
            self.assertEqual(summary["done"], 1)
            self.assertEqual(summary["steps"], 2)
            ok, message = verify(Path(tmp) / "receipts.jsonl")
            self.assertTrue(ok, message)
            self.assertEqual(provider.resets, ["clean"])
            self.assertEqual(provider.actions, ["pyautogui.click(10, 10)",
                                                "pyautogui.write('ada')"])

    def test_blocked_action_is_never_dispatched(self):
        task = OsworldTask(task_id="task-1", instruction="Type ada")
        provider = FakeProvider(result=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            record = run_task(task, provider=provider, agent=scripted(
                "rm -rf /", "pyautogui.click(10, 10)"), out_dir=tmp, max_steps=3)
        self.assertFalse(record["passed"])
        self.assertEqual(record["blocked"], 1)
        self.assertEqual(provider.actions, ["pyautogui.click(10, 10)"])

    def test_confirm_action_waits_for_approval(self):
        task = OsworldTask(task_id="task-1", instruction="Pay")
        provider = FakeProvider(result=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            no_approval = run_task(task, provider=provider,
                                   agent=scripted("send payment of $10"),
                                   out_dir=Path(tmp) / "a", max_steps=2)
            approved = run_task(task, provider=provider,
                                agent=scripted("send payment of $10"),
                                out_dir=Path(tmp) / "b", max_steps=2,
                                approve=lambda action: True)
        self.assertEqual(no_approval["confirm_blocked"], 1)
        self.assertEqual(no_approval["blocked"], 0)
        self.assertEqual(approved["confirm_blocked"], 0)
        self.assertEqual(provider.actions, ["send payment of $10"])

    def test_failed_task_gets_failure_class(self):
        task = OsworldTask(task_id="task-1", instruction="Click twice")
        with tempfile.TemporaryDirectory() as tmp:
            record = run_task(task, provider=FakeProvider(result=0.0),
                              agent=scripted("pyautogui.click(10, 10)",
                                             "pyautogui.click(10, 10)"),
                              out_dir=tmp, max_steps=3)
        self.assertFalse(record["passed"])
        self.assertEqual(record["failure_class"], "ui_state_precondition")
        self.assertEqual(record["signals"]["repeat_clicks"], 1)

    def test_premature_done_and_max_steps_classes(self):
        with tempfile.TemporaryDirectory() as tmp:
            premature = run_task(OsworldTask("t1", "x"), provider=FakeProvider(0.0),
                                 agent=scripted("DONE"), out_dir=Path(tmp) / "p",
                                 max_steps=2)
            exhausted = run_task(OsworldTask("t2", "x"), provider=FakeProvider(0.0),
                                 agent=scripted("pyautogui.click(10, 10)",
                                                "pyautogui.click(50, 60)"),
                                 out_dir=Path(tmp) / "m", max_steps=2)
        self.assertEqual(premature["failure_class"], "premature_done")
        self.assertEqual(exhausted["failure_class"], "max_steps")

    def test_reset_failure_is_setup_error(self):
        task = OsworldTask(task_id="task-1", instruction="x")
        with tempfile.TemporaryDirectory() as tmp:
            record = run_task(task, provider=FakeProvider(fail_reset=True),
                              agent=scripted("DONE"), out_dir=tmp, max_steps=2)
        self.assertFalse(record["passed"])
        self.assertEqual(record["failure_class"], "setup_error")

    def test_evaluate_failure_fails_closed_to_zero(self):
        task = OsworldTask(task_id="task-1", instruction="x")
        with tempfile.TemporaryDirectory() as tmp:
            record = run_task(task, provider=FakeProvider(fail_evaluate=True),
                              agent=scripted("DONE"), out_dir=tmp, max_steps=2)
        self.assertFalse(record["passed"])
        self.assertEqual(record["result"], 0.0)

    def test_rounding_and_nonfinite_results_do_not_flip_pass(self):
        class NearOne(FakeProvider):
            def evaluate(self, task):
                return 0.9999996

        with tempfile.TemporaryDirectory() as tmp:
            near = run_task(OsworldTask("t1", "x"), provider=NearOne(),
                            agent=scripted("DONE"), out_dir=Path(tmp) / "a", max_steps=2)
            inf = run_task(OsworldTask("t2", "x"), provider=FakeProvider(float("inf")),
                           agent=scripted("DONE"), out_dir=Path(tmp) / "b", max_steps=2)
        self.assertFalse(near["passed"])
        self.assertEqual(near["result"], 0.9999996)
        self.assertEqual(inf["result"], 0.0)
        self.assertFalse(inf["passed"])

    def test_raising_observe_does_not_abort_the_suite(self):
        class BadObserve(FakeProvider):
            def observe(self, task):
                raise RuntimeError("capture failed")

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_suite([OsworldTask("a", "x", domain="chrome")],
                                provider=BadObserve(0.0), agent=scripted("DONE"),
                                out_dir=tmp, max_steps=2)
        self.assertEqual(summary["domains"]["chrome"]["total"], 1)


class SuiteTests(unittest.TestCase):
    def test_suite_summary_domains_and_receipts(self):
        tasks = [OsworldTask("a", "Type ada", domain="chrome"),
                 OsworldTask("b", "Type ada", domain="chrome")]
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_suite(tasks, provider=FakeProvider(1.0),
                                agent=scripted("pyautogui.write('ada')", "DONE"),
                                out_dir=tmp, max_steps=3,
                                receipts_path=Path(tmp) / "receipts.jsonl")
            self.assertEqual(summary["score"], 1.0)
            self.assertEqual(summary["domains"]["chrome"], {"total": 2, "passed": 2})
            written = json.loads((Path(tmp) / "summary.json").read_text())
            self.assertEqual(written["passed"], 2)
            ok, _ = verify(Path(tmp) / "receipts.jsonl")
            self.assertTrue(ok)

    def test_baseline_regression_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_suite([OsworldTask("a", "x")], provider=FakeProvider(0.0),
                                agent=scripted("DONE"), out_dir=tmp, max_steps=2)
        ok, message = check_baseline(summary, {"score": 0.0, "baseline": {"a": False}})
        self.assertTrue(ok, message)
        ok, message = check_baseline(summary, {"score": 1.0, "baseline": {"a": True}})
        self.assertFalse(ok)
        self.assertIn("score", message)
        ok, message = check_baseline(
            {"score": 0.0, "tasks": [{"id": "a", "passed": False}]},
            {"score": 0.0, "baseline": {"a": True}})
        self.assertFalse(ok)
        self.assertIn("regressed", message)
        ok, message = check_baseline(
            {"score": 1.0, "tasks": [{"id": "a", "passed": True}]},
            {"score": 0.0, "tasks": [{"id": "a", "passed": True}]})
        self.assertTrue(ok, message)


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = osworld_cli(argv)
        return code, out.getvalue(), err.getvalue()

    def test_list_tasks_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_task(Path(tmp), "task-1")
            code, text, _ = self.run_cli(["list", "--tasks", tmp])
            self.assertEqual(code, 0)
            self.assertIn("task-1", text)
            code, text, _ = self.run_cli(["list", "--tasks", tmp, "--json"])
            self.assertEqual(json.loads(text)["count"], 1)

    def test_classify_results_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_dir = root / "gate-on" / "os" / "task-1"
            task_dir.mkdir(parents=True)
            (task_dir / "result.txt").write_text("0\n", encoding="utf-8")
            (task_dir / "traj.jsonl").write_text(
                json.dumps({"action": "pyautogui.click(10, 10)"}) + "\n"
                + json.dumps({"action": "pyautogui.click(10, 10)"}) + "\n",
                encoding="utf-8")
            code, text, _ = self.run_cli(["classify", "--results", str(root), "--json"])
            self.assertEqual(code, 0)
            result = json.loads(text)
            self.assertEqual(result["conditions"]["gate-on"]["total"], 1)
            self.assertEqual(result["conditions"]["gate-on"]["classes"]["ui_state_precondition"], 1)

    def test_invalid_tasks_cli_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _text, err = self.run_cli(["list", "--tasks", str(Path(tmp) / "missing")])
        self.assertEqual(code, 2)
        self.assertIn('"ok": false', err)


if __name__ == "__main__":
    unittest.main()
