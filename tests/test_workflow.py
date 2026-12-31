"""Workflow orchestration tests: validation, gate, loops, conditions, HTTP, receipts."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from savvy.egress import EgressGuard  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.workflow import (  # noqa: E402
    MAX_ITERATIONS, WorkflowError, WorkflowRunner, validate_workflow,
)
class Approval:
    def __init__(self, granted=True):
        self.granted = granted
class RecordedActs:
    def __init__(self, results=None):
        self.calls, self.results = [], list(results or [])
    def __call__(self, action):
        self.calls.append(action)
        return self.results.pop(0) if self.results else {"ok": True}
class RecordedFetch:
    def __init__(self, responses=None):
        self.calls, self.responses = [], list(responses or [])
    def __call__(self, request):
        self.calls.append(request)
        return self.responses.pop(0) if self.responses else {"status": 200, "body": "ok"}
def guard(*hosts):
    """EgressGuard with a fixed public resolver (no DNS in tests)."""
    return EgressGuard(hosts, resolver=lambda host, port: ("93.184.216.34",))
def click_step(label="Continue"):
    return {"kind": "action", "action": {"kind": "click", "text": label}}
def main_runner(**kwargs):
    kwargs.setdefault("acts", RecordedActs())
    kwargs.setdefault("mode", ActuationMode.DRY_RUN)
    return WorkflowRunner(**kwargs)
class ValidationTests(unittest.TestCase):
    def test_valid_workflow_summary(self):
        steps = [
            {"kind": "set", "name": "n", "value": 2},
            {"kind": "loop", "times": 2, "steps": [click_step()]},
            {"kind": "if", "cond": {"eq": ["$n", 2]}, "then": [click_step()]},
            {"kind": "http", "method": "get", "url": "https://example.com/api"},
        ]
        summary = validate_workflow(steps)
        self.assertEqual((summary["steps"], summary["leaf_steps"],
                          summary["max_depth"]), (4, 4, 1))
        self.assertEqual(summary["kinds"]["loop"], 1)
    def test_unknown_kind_and_malformed_steps_are_rejected(self):
        bad = [
            [{"kind": "teleport"}], [{"kind": "action"}],
            [{"kind": "action", "action": {"kind": "click", "text": 5}}],
            [{"kind": "set", "name": "1bad", "value": 1}],
            [{"kind": "http", "method": "TRACE", "url": "https://example.com"}],
            [{"kind": "if", "cond": {"nope": [1, 2]}, "then": []}],
            [{"kind": "loop", "steps": []}],
            [{"kind": "loop", "times": 1, "while": True, "steps": []}],
            [{"kind": "loop", "times": True, "steps": []}],
            [{"kind": "loop", "times": MAX_ITERATIONS + 1, "steps": []}],
            ["not-a-step"],
        ]
        for steps in bad:
            with self.assertRaises(WorkflowError, msg=repr(steps)):
                validate_workflow(steps)
    def test_condition_depth_loop_steps_and_truthy_nesting_are_bounded(self):
        deep = {}
        for _ in range(40):
            deep = {"not": deep}
        with self.assertRaises(WorkflowError):
            validate_workflow([{"kind": "if", "cond": deep, "then": []}])
        with self.assertRaises(WorkflowError):
            validate_workflow([{"kind": "loop", "times": 2}])
        result = main_runner().run([
            {"kind": "if", "cond": {"truthy": {"eq": [1, 2]}},
             "then": [click_step()]}])
        self.assertEqual((result["status"], result["planned"]), ("ok", 0))
    def test_nesting_depth_and_runner_args_are_bounded(self):
        steps = [click_step()]
        for _ in range(10):
            steps = [{"kind": "if", "cond": True, "then": steps}]
        with self.assertRaises(WorkflowError) as caught:
            validate_workflow(steps)
        self.assertIn("nesting", str(caught.exception))
        for kwargs in ({"mode": "drive"}, {"budget": 0}, {"acts": "not-callable"}):
            with self.assertRaises(WorkflowError):
                WorkflowRunner(**kwargs)
class ActionAndDryRunTests(unittest.TestCase):
    def test_dry_run_plans_without_dispatch(self):
        acts, fetch = RecordedActs(), RecordedFetch()
        runner = WorkflowRunner(acts=acts, fetch=fetch, mode=ActuationMode.DRY_RUN)
        result = runner.run([click_step(),
                             {"kind": "http", "url": "http://localhost:8080/health"}])
        self.assertEqual((result["status"], result["planned"], result["executed"]),
                         ("ok", 2, 0))
        self.assertEqual((acts.calls, fetch.calls), ([], []))
        self.assertEqual(WorkflowRunner(mode=ActuationMode.DRIVE).run(
            [click_step()])["planned"], 1)
    def test_live_action_dispatches_through_gate(self):
        acts = RecordedActs()
        result = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE).run(
            [click_step("Continue")])
        self.assertEqual((result["status"], result["executed"]), ("ok", 1))
        self.assertEqual((acts.calls[0].kind, acts.calls[0].text),
                         ("click", "Continue"))
    def test_blocked_credentials_never_dispatch(self):
        acts = RecordedActs()
        result = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE).run([
            {"kind": "action",
             "action": {"kind": "type", "text": "my password is hunter2"}}])
        self.assertEqual((result["status"], acts.calls), ("blocked", []))
    def test_confirm_needs_approval_unless_granted(self):
        acts = RecordedActs()
        step = {"kind": "action",
                "action": {"kind": "click", "text": "Delete Item Alpha"}}
        refused = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE).run([step])
        self.assertEqual((refused["status"], acts.calls), ("needs_approval", []))
        allowed = WorkflowRunner(acts=acts, approval=Approval(),
                                 mode=ActuationMode.DRIVE).run([step])
        self.assertEqual((allowed["status"], len(acts.calls)), ("ok", 1))
    def test_guide_mode_blocks_writes_and_dispatch_failures_stop(self):
        guide = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.GUIDE)
        blocked = guide.run([click_step()])
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("guide", blocked["outcomes"][-1]["detail"])
        failing = RecordedActs([{"ok": False, "reason": "target missing"}])
        result = WorkflowRunner(acts=failing, mode=ActuationMode.DRIVE).run(
            [click_step(), click_step()])
        self.assertEqual((result["status"], len(failing.calls)), ("error", 1))
        def boom(_action):
            raise RuntimeError("device gone")
        raised = WorkflowRunner(acts=boom, mode=ActuationMode.DRIVE).run(
            [click_step()])
        self.assertEqual(raised["status"], "error")
        self.assertIn("RuntimeError", raised["outcomes"][-1]["detail"])
class ConditionTests(unittest.TestCase):
    def test_if_branches_on_resolved_variables(self):
        result = main_runner().run([
            {"kind": "set", "name": "mode", "value": "fast"},
            {"kind": "if", "cond": {"eq": ["$mode", "fast"]},
             "then": [click_step("A")], "else": [click_step("B")]},
            {"kind": "if", "cond": {"contains": ["$mode", "ast"]},
             "then": [click_step("C")]},
            {"kind": "if", "cond": {"and": [{"ne": ["$mode", "slow"]},
                                          {"truthy": "$mode"}]},
             "then": [click_step("D")]},
            {"kind": "if", "cond": {"not": {"gt": [1, 2]}},
             "then": [click_step("E")]},
        ])
        self.assertEqual((result["status"], result["planned"]), ("ok", 4))
        skipped = main_runner().run([{"kind": "if", "cond": False,
                                      "then": [click_step()]}])
        self.assertEqual(skipped["planned"], 0)
    def test_variables_never_leak_into_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            runner = main_runner(receipts=ReceiptLog(path))
            runner.run([{"kind": "set", "name": "secretish",
                         "value": "hunter2-value"}, click_step("Delete Item Alpha")])
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("hunter2-value", text)
            self.assertNotIn("Delete Item Alpha", text)
            ok, detail = verify(path)
            self.assertTrue(ok, detail)
class LoopTests(unittest.TestCase):
    def test_times_loop_runs_body_n_times_with_index_var(self):
        result = main_runner().run([
            {"kind": "loop", "times": 3, "index_var": "i", "steps": [
                {"kind": "http", "url": "http://localhost:8080/item?i=$i"}]}])
        self.assertEqual((result["status"], result["planned"]), ("ok", 3))
    def test_while_loop_stops_and_never_ending_loop_fails_closed(self):
        stopped = main_runner().run([
            {"kind": "set", "name": "n", "value": 0},
            {"kind": "loop", "while": {"gt": [2, "$n"]}, "max": 5,
             "steps": [{"kind": "set", "name": "n", "value": 2}]}])
        self.assertEqual((stopped["status"], stopped["variables"]["n"]), ("ok", 2))
        endless = main_runner().run([
            {"kind": "loop", "while": True, "max": 3, "steps": [click_step()]}])
        self.assertEqual(endless["status"], "error")
        self.assertIn("max 3", endless["outcomes"][-1]["detail"])
        self.assertEqual(endless["planned"], 3)
    def test_budget_exhaustion_stops_and_reports(self):
        result = main_runner(budget=2).run(
            [click_step(), click_step(), click_step()])
        self.assertEqual((result["status"], result["steps"], result["planned"]),
                         ("budget_exceeded", 3, 2))
class HttpTests(unittest.TestCase):
    def test_allowed_host_dispatches_to_injected_fetcher(self):
        fetch = RecordedFetch([{"status": 201, "body": "created"}])
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "http", "method": "post", "url": "https://api.example.test/jobs",
             "headers": {"X-Token": "literal"}, "body": {"a": 1}, "save": "created"}])
        self.assertEqual((result["status"], result["executed"]), ("ok", 1))
        self.assertEqual((fetch.calls[0]["method"], fetch.calls[0]["url"]),
                         ("POST", "https://api.example.test/jobs"))
        self.assertEqual(result["variables"]["created"], "created")
    def test_unlisted_host_needs_approval_then_dispatches(self):
        fetch = RecordedFetch()
        step = {"kind": "http", "url": "https://other.example.test/x"}
        refused = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                 egress=guard("api.example.test")).run([step])
        self.assertEqual((refused["status"], fetch.calls), ("needs_approval", []))
        allowed = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                 egress=guard("api.example.test"),
                                 approval=Approval()).run([step])
        self.assertEqual((allowed["status"], len(fetch.calls)), ("ok", 1))
    def test_blocked_host_never_reaches_fetcher(self):
        fetch = RecordedFetch()
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "http", "url": "http://169.254.169.254/latest/meta-data/"}])
        self.assertEqual((result["status"], fetch.calls), ("blocked", []))
    def test_variables_resolve_in_url_and_headers(self):
        fetch = RecordedFetch()
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "set", "name": "path", "value": "jobs/42"},
            {"kind": "http", "url": "https://api.example.test/$path",
             "headers": {"X-Run": "${path}"}}])
        self.assertEqual((result["status"], fetch.calls[0]["url"],
                          fetch.calls[0]["headers"]),
                         ("ok", "https://api.example.test/jobs/42",
                          {"X-Run": "jobs/42"}))
    def test_non_2xx_and_malformed_responses_fail_closed(self):
        step = {"kind": "http", "url": "https://api.example.test/x"}
        for response in ({"status": 503}, ["not-a-dict"]):
            runner = WorkflowRunner(fetch=RecordedFetch([response]),
                                    mode=ActuationMode.DRIVE,
                                    egress=guard("api.example.test"))
            self.assertEqual(runner.run([step])["status"], "error")
        def boom(_request):
            raise TimeoutError("timed out")
        runner = WorkflowRunner(fetch=boom, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([step])
        self.assertEqual(result["status"], "error")
        self.assertIn("TimeoutError", result["outcomes"][-1]["detail"])
class ReceiptTests(unittest.TestCase):
    def test_receipts_are_hash_only_and_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            runner = main_runner(receipts=ReceiptLog(path))
            result = runner.run([
                {"kind": "set", "name": "n", "value": 1},
                {"kind": "loop", "times": 2, "steps": [click_step("Continue")]}])
            ok, detail = verify(path)
            self.assertTrue(ok, detail)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), result["receipts"])
            for line in lines:
                payload = json.loads(line)["payload"]
                self.assertEqual(set(payload),
                                 {"step", "kind", "status", "input_sha256"})
                self.assertEqual(len(payload["input_sha256"]), 64)
class CliTests(unittest.TestCase):
    def test_cli_validate_and_plan(self):
        from savvy.workflow_cli import main as cli_main
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "wf.json"
            good.write_text(json.dumps([
                {"kind": "set", "name": "n", "value": 1},
                {"kind": "action", "action": {"kind": "click", "text": "Continue"}},
            ]), encoding="utf-8")
            self.assertEqual(cli_main(["validate", str(good)]), 0)
            self.assertEqual(cli_main(["plan", str(good)]), 0)
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps([{"kind": "nope"}]), encoding="utf-8")
            self.assertEqual(cli_main(["validate", str(bad)]), 2)
            self.assertEqual(cli_main(["validate", str(Path(tmp) / "missing.json")]), 2)
if __name__ == "__main__":
    unittest.main()
