"""Terminal executor tests: allowlist, NUL, gate paths, env, timeout, history.

Never spawns a real process: every test drives a FakeRunner.
"""
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.exec_terminal import (  # noqa: E402
    BLOCKED_EXIT, CONFIRM_EXIT, TIMEOUT_EXIT, TermResult, TerminalExecutor, shell_quote,
)
from savvy.gate import GateDecision, Risk  # noqa: E402


class FakeRunner:
    """Scripted runner: records calls and replays (exit_code, stdout, stderr)."""

    def __init__(self, results=None, exc=None):
        self.calls = []
        self.results = list(results or [])
        self.exc = exc

    def run(self, argv, timeout_s, env):
        self.calls.append((list(argv), timeout_s, dict(env)))
        if self.exc is not None:
            raise self.exc
        if self.results:
            return self.results.pop(0)
        return 0, "ok", ""


class FakeGate:
    def __init__(self, decision):
        self.decision = decision
        self.actions = []

    def classify(self, action):
        self.actions.append(action)
        return Risk.WRITE, self.decision, "fake gate reason"


class ExplodingGate:
    def classify(self, action):
        raise RuntimeError("gate exploded")


class TerminalExecutorTests(unittest.TestCase):
    def test_empty_and_non_allowlisted_argv_rejected(self):
        fake = FakeRunner()
        executor = TerminalExecutor(runner=fake)
        for argv in (
            [],
            ["bash", "-c", "ls"],
            ["rm", "-rf", "x"],
            [""],
            ["C:\\Python\\python.exe", "-V"],  # paths are not allowlisted names
        ):
            with self.assertRaises(ValueError):
                executor.run(argv)
        self.assertEqual(fake.calls, [])
        self.assertEqual(executor.history, [])

    def test_nul_arg_rejected(self):
        fake = FakeRunner()
        executor = TerminalExecutor(runner=fake)
        with self.assertRaises(ValueError):
            executor.run(["python", "-c", "print('a\x00b')"])
        with self.assertRaises(ValueError):
            executor.run(["python\x00", "-V"])
        self.assertEqual(fake.calls, [])

    def test_gate_block_prevents_execution(self):
        fake = FakeRunner()
        gate = FakeGate(GateDecision.BLOCK)
        executor = TerminalExecutor(runner=fake, gate=gate)

        result = executor.run(["python", "danger.py"])

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, BLOCKED_EXIT)
        self.assertTrue(result.stderr.startswith("blocked by gate:"))
        self.assertEqual(fake.calls, [])
        self.assertEqual(gate.actions[0].kind, "script")
        self.assertEqual(gate.actions[0].text, "python danger.py")
        self.assertIs(executor.last(), result)

    def test_confirm_requires_explicit_flag(self):
        fake = FakeRunner()
        gate = FakeGate(GateDecision.CONFIRM)
        executor = TerminalExecutor(runner=fake, gate=gate)

        blocked = executor.run(["git", "clean", "-fdx"])
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.exit_code, CONFIRM_EXIT)
        self.assertEqual(blocked.stderr, "confirmation required")
        self.assertEqual(fake.calls, [])

        allowed = executor.run(["git", "clean", "-fdx"], confirm=True)
        self.assertTrue(allowed.ok)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], ["git", "clean", "-fdx"])

    def test_gate_exception_blocks(self):
        fake = FakeRunner()
        executor = TerminalExecutor(runner=fake, gate=ExplodingGate())
        result = executor.run(["python", "x.py"])
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, BLOCKED_EXIT)
        self.assertIn("blocked by gate:", result.stderr)
        self.assertEqual(fake.calls, [])

    def test_unknown_gate_decision_blocks(self):
        fake = FakeRunner()
        executor = TerminalExecutor(runner=fake, gate=FakeGate("not-a-decision"))
        result = executor.run(["python", "x.py"])
        self.assertEqual(result.exit_code, BLOCKED_EXIT)
        self.assertEqual(fake.calls, [])

    def test_env_allowlist_strips_pythonpath_and_unknown_vars(self):
        fake = FakeRunner()
        environ = {"PATH": "/bin", "HOME": "/home/u",
                   "PYTHONPATH": "src", "SAVVY_SECRET": "s3cr3t"}
        with mock.patch.dict(os.environ, environ, clear=True):
            executor = TerminalExecutor(runner=fake)
            executor.run(["python", "x.py"])
        self.assertEqual(fake.calls[0][2], {"PATH": "/bin", "HOME": "/home/u"})

    def test_env_allowlist_cannot_reintroduce_pythonpath(self):
        fake = FakeRunner()
        with mock.patch.dict(os.environ, {"PYTHONPATH": "src", "KEEP": "1"}, clear=True):
            executor = TerminalExecutor(runner=fake, env_allowlist=("PYTHONPATH", "KEEP"))
            executor.run(["python", "x.py"])
        self.assertEqual(fake.calls[0][2], {"KEEP": "1"})

    def test_timeout_mapping_via_fake_runner(self):
        fake = FakeRunner([(TIMEOUT_EXIT, "", "timeout")])
        executor = TerminalExecutor(runner=fake, timeout_s=7)

        result = executor.run(["python", "slow.py"])

        self.assertFalse(result.ok)
        self.assertEqual((result.exit_code, result.stdout, result.stderr), (124, "", "timeout"))
        self.assertEqual(fake.calls[0][1], 7)

    def test_runner_exception_fails_closed(self):
        fake = FakeRunner(exc=RuntimeError("boom"))
        executor = TerminalExecutor(runner=fake)

        result = executor.run(["python", "x.py"])

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.stderr, "boom")
        self.assertGreaterEqual(result.duration_ms, 0)
        self.assertIs(executor.last(), result)

    def test_result_fields(self):
        fake = FakeRunner([(0, "out", "err")])
        executor = TerminalExecutor(runner=fake)

        result = executor.run(["git", "status"])

        self.assertIsInstance(result, TermResult)
        self.assertEqual(result.argv, ["git", "status"])
        self.assertEqual((result.stdout, result.stderr, result.exit_code), ("out", "err", 0))
        self.assertTrue(result.ok)
        self.assertIsInstance(result.duration_ms, int)

    def test_history_records_results_and_last(self):
        fake = FakeRunner([(0, "a", ""), (2, "", "bad")])
        executor = TerminalExecutor(runner=fake)

        self.assertIsNone(executor.last())
        first = executor.run(["git", "status"])
        second = executor.run(["git", "diff"])

        self.assertEqual([r.exit_code for r in executor.history], [0, 2])
        self.assertTrue(first.ok)
        self.assertFalse(second.ok)
        self.assertIs(executor.last(), second)

    def test_shell_quote_round_trip(self):
        samples = [
            "", "plain", "two words", "it's", "a;b|c&d", "$HOME `id`",
            'quote\'and"double"', "line\nbreak",
        ]
        for sample in samples:
            self.assertEqual(shlex.split(shell_quote(sample)), [sample], msg=repr(sample))


if __name__ == "__main__":
    unittest.main()
