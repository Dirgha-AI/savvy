"""Live OSWorld provider tests: gating, reset/evaluate/execute, receipts, CLI."""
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

from savvy.osworld import OsworldError, OsworldTask, run_task  # noqa: E402
from savvy.osworld_cli import main as osworld_cli  # noqa: E402
from savvy.osworld_live import (  # noqa: E402
    DEFAULT_EVALUATOR_SCRIPT, DEFAULT_RESULT_PATH, CommandResult,
    LiveOsWorldProvider,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeRunner:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def run(self, argv, *, timeout=60.0):
        self.calls.append({"argv": list(argv), "timeout": timeout})
        item = self.responses.pop(0) if self.responses else CommandResult(0)
        if isinstance(item, BaseException):
            raise item
        return item

    @property
    def argvs(self):
        return [call["argv"] for call in self.calls]


def make_task(task_id="task-1", *, config=None, script=None):
    evaluator = {"func": "check_done"}
    if script is not None:
        evaluator["script"] = script
    return OsworldTask(task_id=task_id, instruction="Open settings", snapshot="clean",
                       evaluator=evaluator, config=tuple(config or ()))


def live_provider(runner, **extra):
    extra.setdefault("live", True)
    return LiveOsWorldProvider("box", runner=runner, **extra)


def first_record(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8").splitlines()[0])


class GateAndValidationTests(unittest.TestCase):
    def test_gating_refuses_by_default_and_env_enables(self):
        runner, task = FakeRunner(), make_task()
        provider = LiveOsWorldProvider("box", runner=runner, live=None, env={})
        self.assertFalse(provider.live_enabled)
        for call in (lambda: provider.reset(task), lambda: provider.evaluate(task),
                     lambda: provider.execute("pyautogui.click(1, 2)", task)):
            with self.assertRaises(OsworldError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "osworld_live_disabled")
        self.assertEqual(runner.calls, [])
        self.assertIn("reset", provider.plan(task))
        self.assertTrue(LiveOsWorldProvider("box", runner=runner,
                                            env={"SAVVY_LIVE": "1"}).live_enabled)
        self.assertFalse(LiveOsWorldProvider("box", runner=runner, live=False,
                                             env={"SAVVY_LIVE": "1"}).live_enabled)

    def test_invalid_configuration_and_runner_results_fail_closed(self):
        cases = [("", {}), ("-box", {}), ("a b", {}), ("box", {"transport": "shell"}),
                 ("box", {"timeout": 0}), ("box", {"timeout": float("inf")}),
                 ("box", {"evaluator_script": "relative.py"}),
                 ("box", {"result_path": "/tmp/../etc/passwd"})]
        for target, kwargs in cases:
            with self.subTest(target=target, kwargs=kwargs):
                with self.assertRaises(OsworldError):
                    LiveOsWorldProvider(target, runner=FakeRunner(), live=True, **kwargs)
        with self.assertRaises(OsworldError) as ctx:
            live_provider(FakeRunner([RuntimeError("boom")])).reset(make_task())
        self.assertEqual(ctx.exception.code, "osworld_runner_failed")
        with self.assertRaises(OsworldError) as ctx:
            live_provider(FakeRunner(["not-a-result"])).reset(make_task())
        self.assertEqual(ctx.exception.code, "osworld_runner_invalid")


class ResetTests(unittest.TestCase):
    def test_task_config_commands_run_and_receipt_is_digest_only(self):
        task = make_task(config=[{"type": "execute",
                                  "parameters": {"command": "sh /opt/clean.sh"}}])
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            provider = live_provider(runner, receipts=log)
            provider.reset(task)
            ok, message = verify(Path(tmp) / "receipts.jsonl")
            text = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
        self.assertTrue(ok, message)
        self.assertEqual(runner.argvs, [["docker", "exec", "box", "sh", "/opt/clean.sh"]])
        self.assertEqual(runner.calls[0]["timeout"], 60.0)
        self.assertNotIn("clean.sh", text)
        record = json.loads(text.splitlines()[0])
        self.assertEqual(record["kind"], "osworld.live.reset")
        self.assertTrue(record["payload"]["ok"])
        self.assertEqual(record["payload"]["task_sha256"], provider.task_digests["task-1"])
        self.assertEqual(len(provider.task_digests["task-1"]), 64)

    def test_default_restart_ssh_wrapping_and_failure(self):
        docker, podman, ssh = FakeRunner(), FakeRunner(), FakeRunner()
        live_provider(docker).reset(make_task())
        live_provider(podman, transport="podman").reset(make_task())
        live_provider(ssh, transport="ssh", reset_commands=[["echo", "a b"]]).reset(
            make_task())
        self.assertEqual((docker.argvs, podman.argvs, ssh.argvs),
                         ([["docker", "restart", "box"]], [["podman", "restart", "box"]],
                          [["ssh", "-o", "BatchMode=yes", "box", "echo 'a b'"]]))
        with self.assertRaises(OsworldError) as ctx:
            live_provider(FakeRunner(), transport="ssh").reset(make_task())
        self.assertEqual(ctx.exception.code, "osworld_reset_unconfigured")
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            failed = live_provider(
                FakeRunner([CommandResult(1, "", "restart failed")]), receipts=log)
            with self.assertRaises(OsworldError) as ctx:
                failed.reset(make_task())
            payload = first_record(Path(tmp) / "receipts.jsonl")["payload"]
        self.assertEqual(ctx.exception.code, "osworld_reset_failed")
        self.assertEqual((payload["ok"], payload["exit_code"]), (False, 1))


class EvaluateTests(unittest.TestCase):
    def test_evaluator_script_and_result_file_are_parsed(self):
        runner = FakeRunner([CommandResult(0), CommandResult(0, "1.0\n")])
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            score = live_provider(runner, receipts=log).evaluate(
                make_task(script="/opt/eval.py"))
            payload = first_record(Path(tmp) / "receipts.jsonl")["payload"]
        self.assertEqual(score, 1.0)
        self.assertEqual(runner.argvs, [
            ["docker", "exec", "box", "/opt/eval.py", "task-1"],
            ["docker", "exec", "box", "cat", DEFAULT_RESULT_PATH]])
        self.assertEqual((payload["ok"], payload["passed"], payload["score"]),
                         (True, True, 1.0))
        default = FakeRunner([CommandResult(0), CommandResult(0, "0.25")])
        self.assertEqual(live_provider(default).evaluate(make_task()), 0.25)
        self.assertEqual(default.argvs[0],
                         ["docker", "exec", "box", DEFAULT_EVALUATOR_SCRIPT, "task-1"])

    def test_bad_evaluator_output_fails_closed(self):
        cases = [
            ([CommandResult(0), CommandResult(0, "bad")], "osworld_evaluate_invalid"),
            ([CommandResult(0), CommandResult(0, "")], "osworld_evaluate_invalid"),
            ([CommandResult(0), CommandResult(0, "nan")], "osworld_evaluate_invalid"),
            ([CommandResult(0), CommandResult(0, "1.5")], "osworld_evaluate_invalid"),
            ([CommandResult(0), CommandResult(0, "-0.1")], "osworld_evaluate_invalid"),
            ([CommandResult(0), CommandResult(0, "x" * 80)], "osworld_evaluate_invalid"),
            ([CommandResult(2, "", "eval boom")], "osworld_evaluate_failed"),
            ([CommandResult(0), CommandResult(1, "", "no result")], "osworld_evaluate_failed"),
            ([RuntimeError("runner down")], "osworld_runner_failed"),
        ]
        for responses, code in cases:
            with self.subTest(code=code, responses=responses):
                with tempfile.TemporaryDirectory() as tmp:
                    log = ReceiptLog(Path(tmp) / "receipts.jsonl")
                    with self.assertRaises(OsworldError) as ctx:
                        live_provider(FakeRunner(responses), receipts=log).evaluate(
                            make_task())
                    payload = first_record(Path(tmp) / "receipts.jsonl")["payload"]
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual((payload["ok"], payload["passed"]), (False, False))


class ExecuteTests(unittest.TestCase):
    def test_actions_map_to_xdotool_through_transport(self):
        runner, task = FakeRunner(), make_task()
        provider = live_provider(runner)
        for action in ("pyautogui.click(10, 20)", "pyautogui.write('ada')",
                       "pyautogui.hotkey('ctrl', 'c')", "pyautogui.scroll(-3)"):
            provider.execute(action, task)
        self.assertEqual(runner.argvs, [
            ["docker", "exec", "box", "xdotool", "mousemove", "10", "20"],
            ["docker", "exec", "box", "xdotool", "click", "1"],
            ["docker", "exec", "box", "xdotool", "type", "--clearmodifiers", "--", "ada"],
            ["docker", "exec", "box", "xdotool", "key", "--clearmodifiers", "--", "ctrl+c"],
            ["docker", "exec", "box", "xdotool", "click", "--repeat", "3", "4"]])

    def test_receipts_are_hash_only_failures_raise_and_bad_actions_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            live_provider(FakeRunner(), receipts=log).execute(
                "pyautogui.write('hunter2')", make_task())
            text = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            ok, message = verify(Path(tmp) / "receipts.jsonl")
        self.assertTrue(ok, message)
        self.assertNotIn("hunter2", text)
        payload = json.loads(text.splitlines()[0])["payload"]
        self.assertEqual((payload["ok"], payload["kind"], len(payload["action_sha256"])),
                         (True, "write", 64))
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            provider = live_provider(
                FakeRunner([CommandResult(1, "", "cannot open display")]), receipts=log)
            with self.assertRaises(OsworldError) as ctx:
                provider.execute("pyautogui.click(1, 2)", make_task())
            payload = first_record(Path(tmp) / "receipts.jsonl")["payload"]
        self.assertEqual(ctx.exception.code, "osworld_execute_failed")
        self.assertFalse(payload["ok"])
        for action in ("rm -rf /", "os.system('id')", "pyautogui.__import__('os')",
                       "pyautogui.click(1)", "pyautogui.write(5)",
                       "pyautogui.scroll(float('nan'))", ""):
            with self.subTest(action=action):
                runner = FakeRunner()
                with self.assertRaises(OsworldError) as ctx:
                    live_provider(runner).execute(action, make_task())
                self.assertEqual(ctx.exception.code, "osworld_action_invalid")
                self.assertEqual(runner.calls, [])


class DriverIntegrationTests(unittest.TestCase):
    def test_provider_plugs_into_osworld_run_task(self):
        task = make_task(config=[{"type": "execute",
                                  "parameters": {"command": "sh reset.sh"}}],
                         script="/opt/eval.py")
        runner = FakeRunner([CommandResult(0)] * 5 + [CommandResult(0, "1.0\n")])
        actions = ["pyautogui.click(10, 10)", "pyautogui.write('ada')", "DONE"]
        agent = lambda task, step, observation: (  # noqa: E731
            actions[step] if step < len(actions) else None)
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            provider = live_provider(runner, receipts=log)
            record = run_task(task, provider=provider, agent=agent, out_dir=tmp,
                              max_steps=5, receipts=log)
            ok, message = verify(Path(tmp) / "receipts.jsonl")
            kinds = [json.loads(line)["kind"] for line in
                     (Path(tmp) / "receipts.jsonl").read_text().splitlines()]
        self.assertEqual((record["passed"], record["result"]), (True, 1.0))
        self.assertTrue(ok, message)
        counts = [kinds.count(k) for k in ("osworld.live.reset", "osworld.live.execute",
                                           "osworld.live.evaluate", "osworld.task")]
        self.assertEqual(counts, [1, 2, 1, 1])
        self.assertIn(task.task_id, provider.task_digests)
        self.assertEqual(runner.argvs[0], ["docker", "exec", "box", "sh", "reset.sh"])


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = osworld_cli(argv)
        return code, out.getvalue(), err.getvalue()

    def write_task(self, root: Path) -> None:
        (root / "task-1").mkdir(parents=True, exist_ok=True)
        (root / "task-1" / "task.json").write_text(json.dumps({
            "id": "task-1", "instruction": "Open", "snapshot": "clean",
            "evaluator": {"func": "c", "script": "/opt/eval.py"},
            "config": [{"type": "execute", "parameters": {"command": "sh reset.sh"}}],
        }), encoding="utf-8")

    def test_live_cli_dry_run_and_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_task(Path(tmp))
            code, text, _ = self.run_cli(["live", "--target", "savvy-box", "--tasks", tmp])
            self.assertEqual(code, 0)
            self.assertIn("docker exec savvy-box sh reset.sh", text)
            self.assertIn("dry run", text)
            code, text, _ = self.run_cli(
                ["live", "--target", "savvy-box", "--tasks", tmp, "--json"])
            payload = json.loads(text)
            self.assertEqual((code, payload["live"], payload["plans"][0]["reset"]),
                             (0, False, [["docker", "exec", "savvy-box", "sh", "reset.sh"]]))
            code, _text, err = self.run_cli(["live", "--target", "bad/target",
                                             "--tasks", tmp])
            self.assertEqual((code, '"ok": false' in err), (2, True))
            code, _text, _err = self.run_cli(
                ["live", "--target", "box", "--tasks", str(Path(tmp) / "missing")])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
