"""Tests for the code-mode runtime surface (``savvy.code_run``)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.code_run import (  # noqa: E402
    DryRunBackend,
    NoToolsBound,
    ScriptRunner,
    UnknownToolName,
    bind_dry_run,
)
from savvy.receipts import ReceiptLog  # noqa: E402
from savvy.tool_registry import ToolRegistry, ToolSpec  # noqa: E402


def registry_with(*names: str, receipts: ReceiptLog | None = None) -> tuple[ToolRegistry, list[str]]:
    """Registry with the builtin specs; bind the explicit dry-run backend."""
    from savvy.tool_registry import builtin_specs

    registry = ToolRegistry(receipts=receipts)
    for spec in builtin_specs():
        registry.register(spec)
    return registry, list(names)


class HappyPathTests(unittest.TestCase):
    def test_script_runs_over_dry_run_tools(self) -> None:
        registry, _ = registry_with()
        bind_dry_run(registry, ("browser.read", "browser.navigate"))
        runner = ScriptRunner(registry, approved=True)
        report = runner.run(
            "browser_read()\nfor i in range(3):\n    browser_navigate(url='https://example.test')\n")
        self.assertTrue(report.ok, report.reason)
        self.assertEqual(report.calls,
                         ("browser.read", "browser.navigate", "browser.navigate",
                          "browser.navigate"))
        self.assertTrue(report.dry_run)
        self.assertEqual(len(report.outputs), len(report.calls))
        self.assertEqual(report.steps > 0, True)

    def test_calls_are_receipted_as_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
            registry, _ = registry_with(receipts=receipts)
            bind_dry_run(registry, ("browser.read",))
            report = ScriptRunner(registry).run("browser_read()")
            self.assertTrue(report.ok)
            self.assertEqual(len(report.receipt_hashes), 1)
            written = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            self.assertIn("tool_call", written)


class RefusalTests(unittest.TestCase):
    def test_mutating_tool_needs_approval_before_the_call(self) -> None:
        executed: list[str] = []

        def handler(payload):
            executed.append("ran")
            return {"ok": True}

        registry = ToolRegistry()
        registry.register(ToolSpec("desktop.click", "desktop", "POST",
                                   "/v1/computer/click", "click", mutating=True))
        registry.bind("desktop.click", handler)
        report = ScriptRunner(registry, dry_run=False).run("desktop_click(x=1)")
        self.assertEqual(report.status, "blocked")
        self.assertEqual(report.reason_code, "gate_blocked")
        self.assertIn("approval_required", report.reason)
        self.assertEqual(executed, [])

    def test_tool_outside_the_allowlist_is_blocked(self) -> None:
        registry, _ = registry_with()
        bind_dry_run(registry, ("browser.read", "browser.navigate"))
        report = ScriptRunner(registry).run("browser_navigate(url='x')",
                                            tools=("browser.read",))
        self.assertEqual(report.status, "blocked")
        self.assertEqual(report.reason_code, "tool_not_allowed")

    def test_no_bound_tool_refuses_before_running(self) -> None:
        registry, _ = registry_with()
        with self.assertRaises(NoToolsBound):
            ScriptRunner(registry).run("browser_read()")

    def test_unknown_tool_name_refuses_at_setup(self) -> None:
        registry, _ = registry_with()
        bind_dry_run(registry, ("browser.read",))
        with self.assertRaises(UnknownToolName):
            ScriptRunner(registry).run("browser_read()", tools=("nope.tool",))

    def test_traversal_path_is_refused_at_registration(self) -> None:
        # The registry validates paths, so a traversal spec never becomes callable.
        with self.assertRaises(Exception):
            ToolSpec("fs.read", "terminal", "GET",
                     "/v1/fs/../../etc/passwd", "traversal path")

    def test_backend_failure_is_an_error_not_a_crash(self) -> None:
        registry = ToolRegistry()
        registry.register(ToolSpec("browser.read", "browser", "GET",
                                   "/v1/browser/page", "read"))
        registry.bind("browser.read", lambda payload: 1 / 0)
        report = ScriptRunner(registry, dry_run=False).run("browser_read()")
        self.assertEqual(report.status, "error")
        self.assertEqual(report.reason_code, "runtime_error")


class BoundaryRedactionTests(unittest.TestCase):
    def test_tool_output_is_redacted_before_it_reaches_the_report(self) -> None:
        registry = ToolRegistry()
        registry.register(ToolSpec("browser.read", "browser", "GET",
                                   "/v1/browser/page", "read"))
        registry.bind("browser.read", lambda payload: {
            "text": "mail alice@example.com or call 9876543210",
            "response_body": "raw body must not survive",
        })
        runner = ScriptRunner(registry, dry_run=False)
        report = runner.run("browser_read()")
        self.assertTrue(report.ok, report.reason)
        rendered = json.dumps(report.to_dict())
        self.assertNotIn("alice@example.com", rendered)
        self.assertNotIn("9876543210", rendered)
        self.assertNotIn("raw body must not survive", rendered)


class CliTests(unittest.TestCase):
    def test_cli_requires_an_explicit_allowlist(self) -> None:
        from savvy.surface_cli import cmd_code

        self.assertEqual(cmd_code(["--script", "browser_read()"]), 2)

    def test_cli_runs_a_dry_run_script(self) -> None:
        from savvy import surface_cli

        self.assertEqual(
            surface_cli.cmd_code(["--script", "browser_read()",
                                  "--allow", "browser.read"]), 0)


if __name__ == "__main__":
    unittest.main()
