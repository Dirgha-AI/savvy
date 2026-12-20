"""Benchmark harness tests: pack loading/validation, fixture replay, scoring,
replay conformance, receipts and the baseline regression gate.

No screen, network, device or model: the executors are in-memory fixtures.
"""
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.benchmark import (  # noqa: E402
    ACTION_KEYS,
    ENVIRONMENTS,
    ActionError,
    FixtureExecutor,
    PackError,
    ScoreReport,
    baseline_from_report,
    check_regression,
    default_executors,
    fixture_worlds,
    load_baseline,
    load_pack,
    load_tasks,
    main,
    run_pack,
    run_task,
    save_baseline,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "bench"
PACK = FIXTURES / "pack-50.jsonl"
BASELINE = FIXTURES / "baseline.json"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def raw_task(**overrides):
    """A minimal valid task document."""
    task = {
        "id": "t1",
        "environment": "browser",
        "instruction": "Open the contact page.",
        "actions": [{"kind": "click", "target": "Contact"}],
        "success": {"expect": {"scene": "contact"}},
    }
    task.update(overrides)
    return task


class BenchTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-bench-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write_pack(self, tasks, name="pack.jsonl"):
        path = self.root / name
        if name.endswith(".jsonl"):
            path.write_text(
                "".join(json.dumps(task) + "\n" for task in tasks), encoding="utf-8")
        else:
            path.write_text(json.dumps(tasks), encoding="utf-8")
        return path

    def run_main(self, argv):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()


class FixturePackTests(BenchTestCase):
    def test_fixture_pack_has_50_mixed_tasks(self):
        tasks = load_pack(PACK)
        self.assertEqual(len(tasks), 50)
        self.assertEqual(len({task.id for task in tasks}), 50)
        counts = {}
        for task in tasks:
            counts[task.environment] = counts.get(task.environment, 0) + 1
        self.assertEqual(set(counts), set(ENVIRONMENTS))
        self.assertEqual(counts, {"browser": 18, "phone": 16, "desktop": 16})
        for task in tasks:
            for action in task.actions:
                self.assertLessEqual(set(action), ACTION_KEYS)

    def test_fixture_pack_scores_full(self):
        report = run_pack(load_pack(PACK), pack=PACK.name)
        self.assertIsInstance(report, ScoreReport)
        self.assertEqual(report.total, 50)
        self.assertEqual(report.passed, 50)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.score, 1.0)
        self.assertEqual(report.failures(), [])
        for outcome in report.outcomes:
            self.assertTrue(outcome.ok, outcome)
            self.assertTrue(outcome.replay_ok, outcome)
            self.assertRegex(outcome.state_sha256, HEX64)

    def test_report_is_deterministic_and_json_round_trips(self):
        first = run_pack(load_pack(PACK), pack=PACK.name).to_dict()
        second = run_pack(load_pack(PACK), pack=PACK.name).to_dict()
        self.assertEqual(json.dumps(first, sort_keys=True),
                         json.dumps(second, sort_keys=True))
        decoded = json.loads(json.dumps(first))
        self.assertEqual(decoded["version"], 1)
        self.assertEqual(decoded["score"], 1.0)
        self.assertEqual(len(decoded["tasks"]), 50)
        self.assertEqual(decoded["environments"]["browser"], {"total": 18, "passed": 18})
        self.assertEqual(decoded["environments"]["desktop"], {"total": 16, "passed": 16})
        self.assertEqual(decoded["environments"]["phone"], {"total": 16, "passed": 16})
        for task in decoded["tasks"]:
            self.assertEqual(task["status"], "pass")
            self.assertEqual(task["replay"], "match")
            self.assertRegex(task["state_sha256"], HEX64)

    def test_summary_is_human_readable(self):
        summary = run_pack(load_pack(PACK), pack=PACK.name).summary()
        self.assertIn("score: 50/50 (1.000)", summary)
        self.assertIn("browser 18/18", summary)
        self.assertIn("desktop 16/16", summary)
        self.assertIn("phone 16/16", summary)
        self.assertIn("failures: none", summary)

    def test_one_receipt_per_task_and_chain_verifies(self):
        path = self.root / "receipts.jsonl"
        report = run_pack(load_pack(PACK), receipts=ReceiptLog(path), pack=PACK.name)
        self.assertEqual(report.passed, 50)
        ok, detail = verify(path)
        self.assertTrue(ok, detail)
        self.assertIn("50 records", detail)
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 50)
        self.assertEqual([record["seq"] for record in records], list(range(50)))
        for record in records:
            self.assertEqual(record["kind"], "benchmark")
            payload = record["payload"]
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["replay"], "match")
            self.assertRegex(payload["state_sha256"], HEX64)
            self.assertEqual(payload["reason"], "ok")
        text = path.read_text(encoding="utf-8")
        for raw in ("Hello from the benchmark.", "Ada Lovelace", "Meeting notes", "correct horse"):
            self.assertNotIn(raw, text)

    def test_every_environment_has_a_fixture_executor(self):
        worlds = fixture_worlds()
        self.assertEqual(set(worlds), set(ENVIRONMENTS))
        for name, world in worlds.items():
            self.assertEqual(world.name, name)
            executor = FixtureExecutor(world)
            self.assertEqual(executor.environment, name)
            self.assertEqual(executor.state["scene"], world.start)


class FixtureExecutorTests(BenchTestCase):
    def test_navigation_history_and_back(self):
        executor = FixtureExecutor(fixture_worlds()["browser"])
        executor.run({"kind": "click", "target": "Contact"})
        self.assertEqual(executor.state["scene"], "contact")
        self.assertEqual(executor.state["history"], ["home"])
        executor.run({"kind": "key", "text": "back"})
        self.assertEqual(executor.state["scene"], "home")
        self.assertEqual(executor.state["history"], [])
        with self.assertRaises(ActionError):
            executor.run({"kind": "key", "text": "back"})

    def test_rejected_action_is_atomic(self):
        executor = FixtureExecutor(fixture_worlds()["browser"])
        before = json.dumps(executor.state, sort_keys=True)
        with self.assertRaises(ActionError):
            executor.run({"kind": "click", "target": "Send"})  # not on the home page
        self.assertEqual(json.dumps(executor.state, sort_keys=True), before)

    def test_required_fields_block_a_button(self):
        executor = FixtureExecutor(fixture_worlds()["browser"])
        executor.run({"kind": "click", "target": "Contact"})
        with self.assertRaises(ActionError):
            executor.run({"kind": "click", "target": "Send"})
        self.assertNotIn("sent", executor.state["flags"])

    def test_setup_overrides_are_merged(self):
        executor = FixtureExecutor(fixture_worlds()["browser"])
        executor.reset({"scene": "login", "fields": {"User": "ada"}, "flags": {"x": True}})
        self.assertEqual(executor.state["scene"], "login")
        self.assertEqual(executor.state["fields"], {"User": "ada"})
        self.assertEqual(executor.state["flags"], {"x": True})

    def test_unknown_setup_scene_raises(self):
        executor = FixtureExecutor(fixture_worlds()["browser"])
        with self.assertRaises(ActionError):
            executor.reset({"scene": "nowhere"})

    def test_selector_is_never_consulted(self):
        # The fixture resolves by visible label; an extra selector key is
        # ignored at execution time but rejected by the pack validator.
        executor = FixtureExecutor(fixture_worlds()["browser"])
        self.assertEqual(executor.run({"kind": "click", "target": "Contact"}),
                         "followed Contact")


class ScoringTests(BenchTestCase):
    def test_action_error_is_reported_not_raised(self):
        task = load_tasks([raw_task(actions=[{"kind": "click", "target": "Nowhere"}])])[0]
        outcome = run_task(task, default_executors()["browser"])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "action_error")
        self.assertIn("no element", outcome.detail)
        self.assertTrue(outcome.replay_ok)

    def test_success_mismatch_is_reported(self):
        task = load_tasks([raw_task(
            actions=[{"kind": "click", "target": "Contact"}],
            success={"expect": {"scene": "thanks"}})])[0]
        outcome = run_task(task, default_executors()["browser"])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "success_mismatch")
        self.assertIn("scene", outcome.detail)

    def test_missing_executor_is_a_failure(self):
        report = run_pack(load_pack(PACK)[:1], executors={})
        self.assertEqual(report.score, 0.0)
        self.assertEqual(report.outcomes[0].reason, "missing_executor")

    def test_injected_executor_runs_each_replay(self):
        made = []

        class RecordingExecutor:
            environment = "browser"

            def __init__(self):
                self.state = {}
                self.calls = []
                made.append(self)

            def reset(self, overrides=None):
                self.state = {"scene": "start", "fields": dict((overrides or {}).get("fields", {}))}
                self.calls = []

            def run(self, action):
                self.calls.append(dict(action))
                self.state = {"scene": "contact", "fields": {"x": "1"}}
                return "ok"

        task = load_tasks([raw_task()])[0]
        report = run_pack([task], executors={"browser": RecordingExecutor})
        self.assertEqual(report.score, 1.0)
        self.assertEqual(len(made), 2)  # replayed twice for conformance
        for executor in made:
            self.assertEqual(executor.calls, list(task.actions))

    def test_nondeterministic_replay_is_detected(self):
        created = []

        class Drifting(FixtureExecutor):
            def __init__(self, world):
                super().__init__(world)
                created.append(self)

            def run(self, action):
                result = super().run(action)
                if len(created) > 1:  # the second (replay) executor drifts
                    self.state["flags"]["drift"] = True
                return result

        task = load_tasks([raw_task()])[0]
        outcome = run_task(task, lambda: Drifting(fixture_worlds()["browser"]))
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.replay_ok)
        self.assertEqual(outcome.reason, "nondeterministic")


class PackValidationTests(BenchTestCase):
    def test_good_packs_load_in_all_three_forms(self):
        items = [raw_task()]
        self.assertEqual(len(load_tasks(items)), 1)
        self.assertEqual(len(load_tasks({"version": 1, "tasks": items})), 1)
        self.assertEqual(len(load_pack(self.write_pack(items, "pack.json"))), 1)
        self.assertEqual(len(load_pack(self.write_pack(items, "pack.jsonl"))), 1)

    def test_malformed_packs_are_rejected(self):
        bad = {
            "empty": [],
            "not a list": 42,
            "task not object": [42],
            "bad id": [raw_task(id="Bad ID")],
            "duplicate id": [raw_task(), raw_task()],
            "bad environment": [raw_task(environment="watch")],
            "unknown task key": [raw_task(extra=1)],
            "missing actions": [raw_task(actions=[])],
            "actions not list": [raw_task(actions="click")],
            "too many actions": [raw_task(actions=[{"kind": "key", "text": "home"}] * 51)],
            "action not object": [raw_task(actions=[42])],
            "unknown kind": [raw_task(actions=[{"kind": "jump", "target": "x"}])],
            "click without target": [raw_task(actions=[{"kind": "click"}])],
            "type without text": [raw_task(actions=[{"kind": "type", "target": "Name"}])],
            "key without name": [raw_task(actions=[{"kind": "key"}])],
            "unknown action key": [raw_task(
                actions=[{"kind": "click", "target": "X", "speed": 3}])],
            "selector action": [raw_task(
                actions=[{"kind": "click", "target": "X", "selector": "#x"}])],
            "xpath action": [raw_task(
                actions=[{"kind": "click", "target": "X", "xpath": "//x"}])],
            "coords action": [raw_task(
                actions=[{"kind": "click", "target": "X", "coords": [1, 2]}])],
            "success not object": [raw_task(success=[])],
            "success extra key": [raw_task(success={"expect": {"a": 1}, "note": "x"})],
            "empty expect": [raw_task(success={"expect": {}})],
            "bad expect value": [raw_task(success={"expect": {"a": object()}})],
            "setup not object": [raw_task(setup=[])],
            "setup unknown key": [raw_task(setup={"url": "x"})],
            "setup field not string": [raw_task(setup={"fields": {"Name": 3}})],
            "setup flag not bool": [raw_task(setup={"flags": {"x": 1}})],
            "bad tags": [raw_task(tags=[1])],
            "bad description": [raw_task(description=3)],
            "bad version": [{"version": 2, "tasks": [raw_task()]}],
        }
        for name, items in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(PackError):
                    load_tasks(items)

    def test_selector_rejection_names_the_rule(self):
        with self.assertRaises(PackError) as caught:
            load_tasks([raw_task(actions=[{"kind": "click", "target": "X", "selector": "#x"}])])
        self.assertIn("selector-free", str(caught.exception))

    def test_invalid_jsonl_line_is_located(self):
        path = self.root / "broken.jsonl"
        path.write_text('{"id": "ok"}\nnot json\n', encoding="utf-8")
        with self.assertRaises(PackError) as caught:
            load_pack(path)
        self.assertIn(":2:", str(caught.exception))

    def test_main_returns_2_for_a_bad_pack(self):
        path = self.root / "bad.jsonl"
        path.write_text('{"id": "x"}\n', encoding="utf-8")
        code, _, err = self.run_main([str(path)])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)


class RegressionGateTests(BenchTestCase):
    def test_baseline_round_trip_passes(self):
        report = run_pack(load_pack(PACK), pack=PACK.name)
        path = self.root / "baseline.json"
        save_baseline(report, path)
        baseline = load_baseline(path)
        self.assertEqual(baseline["score"], 1.0)
        self.assertEqual(len(baseline["tasks"]), 50)
        self.assertEqual(set(baseline["tasks"].values()), {"pass"})
        self.assertEqual(check_regression(report, baseline), [])

    def test_gate_passes_on_the_fixture_baseline(self):
        report_path = self.root / "report.json"
        code, out, err = self.run_main(
            [str(PACK), "--baseline", str(BASELINE), "--report", str(report_path)])
        self.assertEqual(code, 0, err)
        self.assertIn("regression gate: PASS", out)
        self.assertEqual(json.loads(report_path.read_text(encoding="utf-8"))["score"], 1.0)

    def test_planted_regression_fails_the_gate(self):
        lines = PACK.read_text(encoding="utf-8").splitlines()
        first = json.loads(lines[0])
        first["actions"][-1] = {"kind": "click", "target": "Nowhere"}
        broken = self.root / "broken.jsonl"
        broken.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n", encoding="utf-8")

        report = run_pack(load_pack(broken), pack=broken.name)
        self.assertEqual(report.passed, 49)
        problems = check_regression(report, load_baseline(BASELINE))
        self.assertTrue(any(f"task regressed: {first['id']}" in p for p in problems), problems)
        self.assertTrue(any("score dropped" in p for p in problems), problems)

        code, _, err = self.run_main([str(broken), "--baseline", str(BASELINE)])
        self.assertEqual(code, 1)
        self.assertIn("regression gate: FAIL", err)
        self.assertIn(f"task regressed: {first['id']}", err)

    def test_score_drop_without_a_task_regression(self):
        tasks = load_pack(PACK)[:10]
        baseline = baseline_from_report(run_pack(tasks))
        extra_failure = replace(tasks[0], id="new-failing-task",
                                actions=({"kind": "click", "target": "Nowhere"},))
        report = run_pack(tasks + [extra_failure])
        problems = check_regression(report, baseline)
        self.assertTrue(any("score dropped" in p for p in problems), problems)
        self.assertFalse(any("regressed" in p for p in problems), problems)

    def test_missing_task_is_a_regression(self):
        tasks = load_pack(PACK)
        baseline = baseline_from_report(run_pack(tasks))
        problems = check_regression(run_pack(tasks[:49]), baseline)
        self.assertEqual(problems, [f"task missing from report: {tasks[49].id}"])

    def test_improvement_is_not_a_regression(self):
        tasks = load_pack(PACK)[:1]
        failing = replace(tasks[0], actions=({"kind": "click", "target": "Nowhere"},))
        baseline = baseline_from_report(run_pack([failing]))
        self.assertEqual(baseline["tasks"][tasks[0].id], "fail")
        self.assertEqual(check_regression(run_pack(tasks), baseline), [])

    def test_bad_baseline_is_rejected(self):
        bad = [
            "{not json",
            "[]",
            '{"version": 2, "score": 1.0, "tasks": {}}',
            '{"score": 2.0, "tasks": {}}',
            '{"score": true, "tasks": {}}',
            '{"score": 1.0, "tasks": []}',
            '{"score": 1.0, "tasks": {"t": "maybe"}}',
            '{"score": 1.0, "tasks": {}, "extra": 1}',
        ]
        for text in bad:
            with self.subTest(baseline=text):
                path = self.root / "baseline.json"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_baseline(path)

    def test_main_returns_2_for_a_bad_baseline(self):
        path = self.root / "baseline.json"
        path.write_text('{"score": "high"}', encoding="utf-8")
        code, _, err = self.run_main([str(PACK), "--baseline", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)


class CliTests(BenchTestCase):
    def test_json_output_is_parseable(self):
        code, out, err = self.run_main([str(PACK), "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["score"], 1.0)
        self.assertEqual(data["total"], 50)

    def test_write_baseline_then_gate(self):
        path = self.root / "baseline.json"
        code, out, err = self.run_main([str(PACK), "--write-baseline", str(path)])
        self.assertEqual(code, 0, err)
        self.assertEqual(load_baseline(path)["score"], 1.0)
        code, out, err = self.run_main([str(PACK), "--baseline", str(path)])
        self.assertEqual(code, 0, err)
        self.assertIn("regression gate: PASS", out)

    def test_receipts_flag_prints_chain_status(self):
        path = self.root / "receipts.jsonl"
        code, out, err = self.run_main([str(PACK), "--receipts", str(path)])
        self.assertEqual(code, 0, err)
        self.assertIn("chain ok (50 records)", out)
        self.assertTrue(verify(path)[0])

    def test_missing_pack_file_is_an_error(self):
        code, _, err = self.run_main([str(self.root / "absent.jsonl")])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
