"""Workflow orchestration tests: validation, gate, loops, conditions, HTTP, receipts."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.egress import EgressGuard  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.workflow import (  # noqa: E402
    MAX_ITERATIONS,
    WorkflowError,
    WorkflowRunner,
    validate_workflow,
)


class Approval:
    def __init__(self, granted=True):
        self.granted = granted


class RecordedActs:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __call__(self, action):
        self.calls.append(action)
        if self.results:
            return self.results.pop(0)
        return {"ok": True}


class RecordedFetch:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def __call__(self, request):
        self.calls.append(request)
        if self.responses:
            return self.responses.pop(0)
        return {"status": 200, "body": "ok"}


def guard(*hosts):
    """EgressGuard with a fixed public resolver (no DNS in tests)."""
    return EgressGuard(hosts, resolver=lambda host, port: ("93.184.216.34",))


def click_step(label="Continue"):
    return {"kind": "action", "action": {"kind": "click", "text": label}}


class ValidationTests(unittest.TestCase):
    def test_valid_workflow_summary(self):
        steps = [
            {"kind": "set", "name": "n", "value": 2},
            {"kind": "loop", "times": 2, "steps": [click_step()]},
            {"kind": "if", "cond": {"eq": ["$n", 2]}, "then": [click_step()],
             "else": []},
            {"kind": "http", "method": "get", "url": "https://example.com/api"},
        ]
        summary = validate_workflow(steps)
        self.assertEqual(summary["steps"], 4)
        self.assertEqual(summary["leaf_steps"], 4)
        self.assertEqual(summary["max_depth"], 1)
        self.assertEqual(summary["kinds"]["loop"], 1)

    def test_unknown_kind_and_malformed_steps_are_rejected(self):
        bad = [
            [{"kind": "teleport"}],
            [{"kind": "action"}],
            [{"kind": "action", "action": {"kind": "click", "text": 5}}],
            [{"kind": "set", "name": "1bad", "value": 1}],
            [{"kind": "http", "method": "TRACE", "url": "https://example.com"}],
            [{"kind": "http", "url": "   "}],
            [{"kind": "if", "then": []}],
            [{"kind": "if", "cond": {"nope": [1, 2]}, "then": []}],
            [{"kind": "loop", "steps": []}],
            [{"kind": "loop", "times": 1, "while": True, "steps": []}],
            [{"kind": "loop", "times": -1, "steps": []}],
            [{"kind": "loop", "times": True, "steps": []}],
            [{"kind": "loop", "while": True, "max": 0, "steps": []}],
            [{"kind": "loop", "times": MAX_ITERATIONS + 1, "steps": []}],
            ["not-a-step"],
        ]
        for steps in bad:
            with self.assertRaises(WorkflowError, msg=repr(steps)):
                validate_workflow(steps)

    def test_nesting_depth_is_bounded(self):
        steps = [click_step()]
        for _ in range(10):
            steps = [{"kind": "if", "cond": True, "then": steps}]
        with self.assertRaises(WorkflowError) as caught:
            validate_workflow(steps)
        self.assertIn("nesting", str(caught.exception))

    def test_runner_rejects_bad_mode_and_budget(self):
        with self.assertRaises(WorkflowError):
            WorkflowRunner(mode="drive")
        with self.assertRaises(WorkflowError):
            WorkflowRunner(budget=0)
        with self.assertRaises(WorkflowError):
            WorkflowRunner(acts="not-callable")


class DryRunTests(unittest.TestCase):
    def test_dry_run_plans_actions_and_http_without_dispatch(self):
        acts, fetch = RecordedActs(), RecordedFetch()
        runner = WorkflowRunner(acts=acts, fetch=fetch, mode=ActuationMode.DRY_RUN)
        result = runner.run([
            click_step(),
            {"kind": "http", "url": "http://localhost:8080/health"},
        ])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["planned"], 2)
        self.assertEqual(result["executed"], 0)
        self.assertEqual(acts.calls, [])
        self.assertEqual(fetch.calls, [])

    def test_live_mode_without_dispatchers_still_plans(self):
        runner = WorkflowRunner(mode=ActuationMode.DRIVE)
        result = runner.run([click_step()])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["planned"], 1)


class ActionTests(unittest.TestCase):
    def test_live_action_dispatches_through_gate(self):
        acts = RecordedActs()
        runner = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE)
        result = runner.run([click_step("Continue")])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["executed"], 1)
        self.assertEqual(acts.calls[0].kind, "click")
        self.assertEqual(acts.calls[0].text, "Continue")

    def test_blocked_credentials_never_dispatch(self):
        acts = RecordedActs()
        runner = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE)
        result = runner.run([{"kind": "action",
                              "action": {"kind": "type", "text": "my password is hunter2"}}])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(acts.calls, [])

    def test_confirm_needs_approval_unless_granted(self):
        acts = RecordedActs()
        step = {"kind": "action", "action": {"kind": "click", "text": "Delete Item Alpha"}}
        refused = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE).run([step])
        self.assertEqual(refused["status"], "needs_approval")
        self.assertEqual(acts.calls, [])
        allowed = WorkflowRunner(acts=acts, approval=Approval(),
                                 mode=ActuationMode.DRIVE).run([step])
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(len(acts.calls), 1)

    def test_guide_mode_blocks_write_actions(self):
        runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.GUIDE)
        result = runner.run([click_step()])
        self.assertEqual(result["status"], "blocked")
        self.assertIn("guide", result["outcomes"][-1]["detail"])

    def test_dispatch_failure_stops_workflow(self):
        acts = RecordedActs(results=[{"ok": False, "reason": "target missing"}])
        runner = WorkflowRunner(acts=acts, mode=ActuationMode.DRIVE)
        result = runner.run([click_step(), click_step()])
        self.assertEqual(result["status"], "error")
        self.assertEqual(len(acts.calls), 1)
        self.assertIn("target missing", result["outcomes"][-1]["detail"])

    def test_raising_dispatcher_is_typed_error(self):
        def boom(_action):
            raise RuntimeError("device gone")

        result = WorkflowRunner(acts=boom, mode=ActuationMode.DRIVE).run([click_step()])
        self.assertEqual(result["status"], "error")
        self.assertIn("RuntimeError", result["outcomes"][-1]["detail"])


class ConditionTests(unittest.TestCase):
    def test_if_branches_on_resolved_variables(self):
        runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN)
        steps = [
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
        ]
        result = runner.run(steps)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["planned"], 4)

    def test_false_branch_skips_then(self):
        runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN)
        result = runner.run([{"kind": "if", "cond": False,
                              "then": [click_step()]}])
        self.assertEqual(result["planned"], 0)

    def test_variables_never_leak_into_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN,
                                    receipts=ReceiptLog(path))
            runner.run([{"kind": "set", "name": "secretish", "value": "hunter2-value"},
                        click_step("Delete Item Alpha")])
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("hunter2-value", text)
            self.assertNotIn("Delete Item Alpha", text)
            ok, detail = verify(path)
            self.assertTrue(ok, detail)


class LoopTests(unittest.TestCase):
    def test_times_loop_runs_body_n_times_with_index_var(self):
        runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN)
        result = runner.run([
            {"kind": "loop", "times": 3, "index_var": "i",
             "steps": [{"kind": "http", "url": "http://localhost:8080/item?i=$i"}]},
        ])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["planned"], 3)

    def test_while_loop_stops_when_condition_false(self):
        result = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN).run([
            {"kind": "set", "name": "n", "value": 0},
            {"kind": "loop", "while": {"gt": [2, "$n"]}, "max": 5, "steps": [
                {"kind": "set", "name": "n", "value": 2},
            ]},
        ])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["variables"]["n"], 2)

    def test_while_loop_that_never_ends_fails_closed(self):
        result = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN).run([
            {"kind": "loop", "while": True, "max": 3, "steps": [click_step()]},
        ])
        self.assertEqual(result["status"], "error")
        self.assertIn("max 3", result["outcomes"][-1]["detail"])
        self.assertEqual(result["planned"], 3)

    def test_budget_exhaustion_stops_and_reports(self):
        result = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN,
                                budget=2).run([click_step(), click_step(), click_step()])
        self.assertEqual(result["status"], "budget_exceeded")
        self.assertEqual(result["steps"], 3)
        self.assertEqual(result["planned"], 2)


class HttpTests(unittest.TestCase):
    def test_allowed_host_dispatches_to_injected_fetcher(self):
        fetch = RecordedFetch([{"status": 201, "body": "created"}])
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "http", "method": "post", "url": "https://api.example.test/jobs",
             "headers": {"X-Token": "literal"}, "body": {"a": 1}, "save": "created"},
        ])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["executed"], 1)
        self.assertEqual(fetch.calls[0]["method"], "POST")
        self.assertEqual(fetch.calls[0]["url"], "https://api.example.test/jobs")
        self.assertEqual(result["variables"]["created"], "created")

    def test_unlisted_host_needs_approval_then_dispatches(self):
        fetch = RecordedFetch()
        step = {"kind": "http", "url": "https://other.example.test/x"}
        refused = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                 egress=guard("api.example.test")).run([step])
        self.assertEqual(refused["status"], "needs_approval")
        self.assertEqual(fetch.calls, [])
        allowed = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                 egress=guard("api.example.test"),
                                 approval=Approval()).run([step])
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(len(fetch.calls), 1)

    def test_blocked_host_never_reaches_fetcher(self):
        fetch = RecordedFetch()
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "http", "url": "http://169.254.169.254/latest/meta-data/"},
        ])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(fetch.calls, [])

    def test_variables_resolve_in_url_and_headers(self):
        fetch = RecordedFetch()
        runner = WorkflowRunner(fetch=fetch, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([
            {"kind": "set", "name": "path", "value": "jobs/42"},
            {"kind": "http", "url": "https://api.example.test/$path",
             "headers": {"X-Run": "${path}"}},
        ])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(fetch.calls[0]["url"], "https://api.example.test/jobs/42")
        self.assertEqual(fetch.calls[0]["headers"], {"X-Run": "jobs/42"})

    def test_non_2xx_and_malformed_responses_fail_closed(self):
        runner = WorkflowRunner(fetch=RecordedFetch([{"status": 503}]),
                                mode=ActuationMode.DRIVE, egress=guard("api.example.test"))
        step = {"kind": "http", "url": "https://api.example.test/x"}
        self.assertEqual(runner.run([step])["status"], "error")
        bad = WorkflowRunner(fetch=RecordedFetch(["not-a-dict"]),
                             mode=ActuationMode.DRIVE, egress=guard("api.example.test"))
        result = bad.run([step])
        self.assertEqual(result["status"], "error")
        self.assertIn("integer status", result["outcomes"][-1]["detail"])

    def test_raising_fetcher_is_typed_error(self):
        def boom(_request):
            raise TimeoutError("timed out")

        runner = WorkflowRunner(fetch=boom, mode=ActuationMode.DRIVE,
                                egress=guard("api.example.test"))
        result = runner.run([{"kind": "http", "url": "https://api.example.test/x"}])
        self.assertEqual(result["status"], "error")
        self.assertIn("TimeoutError", result["outcomes"][-1]["detail"])


class ReceiptTests(unittest.TestCase):
    def test_receipts_are_hash_only_and_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            runner = WorkflowRunner(acts=RecordedActs(), mode=ActuationMode.DRY_RUN,
                                    receipts=ReceiptLog(path))
            result = runner.run([
                {"kind": "set", "name": "n", "value": 1},
                {"kind": "loop", "times": 2, "steps": [click_step("Continue")]},
            ])
            self.assertEqual(result["status"], "ok")
            ok, detail = verify(path)
            self.assertTrue(ok, detail)
            records = [line for line in path.read_text(encoding="utf-8").splitlines()
                       if line.strip()]
            self.assertEqual(len(records), result["receipts"])
            payloads = [r["payload"] for r in (__import__("json").loads(x) for x in records)]
            for payload in payloads:
                self.assertEqual(set(payload), {"step", "kind", "status", "input_sha256"})
                self.assertEqual(len(payload["input_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()


class CliTests(unittest.TestCase):
    def test_cli_validate_and_plan(self):
        import json as _json
        from savvy.workflow_cli import main as cli_main
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "wf.json"
            good.write_text(_json.dumps([
                {"kind": "set", "name": "n", "value": 1},
                {"kind": "action", "action": {"kind": "click", "text": "Continue"}},
            ]), encoding="utf-8")
            self.assertEqual(cli_main(["validate", str(good)]), 0)
            self.assertEqual(cli_main(["plan", str(good)]), 0)
            bad = Path(tmp) / "bad.json"
            bad.write_text(_json.dumps([{"kind": "nope"}]), encoding="utf-8")
            self.assertEqual(cli_main(["validate", str(bad)]), 2)
            missing = Path(tmp) / "missing.json"
            self.assertEqual(cli_main(["validate", str(missing)]), 2)
