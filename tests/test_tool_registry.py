"""Unified tool registry tests: capability discovery, honest availability,
NOCA catalog shape and gated/dry-run dispatch."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.noca_controllers import InvalidMethod, InvalidPath  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.tool_registry import (  # noqa: E402
    DOMAINS,
    ToolRegistry,
    ToolSpec,
    UnknownTool,
    builtin_specs,
)


def full_registry(receipts=None):
    registry = ToolRegistry(receipts=receipts)
    for spec in builtin_specs():
        registry.register(spec)
    return registry


class RegistryShapeTests(unittest.TestCase):
    def test_builtin_specs_cover_all_three_domains(self):
        registry = full_registry()
        self.assertEqual({spec.domain for spec in registry.specs()}, set(DOMAINS))
        capabilities = registry.capabilities()
        self.assertEqual(capabilities["total"], 10)
        self.assertEqual(capabilities["available"], 0)
        for domain in DOMAINS:
            self.assertGreater(capabilities["domains"][domain]["total"], 0)
        self.assertEqual(registry.noca_catalog()["version"], 2)

    def test_duplicate_and_invalid_specs_rejected(self):
        registry = full_registry()
        with self.assertRaises(ValueError):
            registry.register(builtin_specs()[0])
        with self.assertRaises(ValueError):
            ToolSpec("x.y", "phone", "GET", "/v1/x")
        with self.assertRaises(InvalidMethod):
            ToolSpec("x.y", "browser", "PATCH", "/v1/x")
        with self.assertRaises(InvalidPath):
            ToolSpec("x.y", "browser", "GET", "/v1/x?y=1")
        with self.assertRaises(ValueError):
            registry.discover("unknown")

    def test_bind_makes_tool_available_and_discovery_reflects_it(self):
        registry = full_registry()
        self.assertFalse(registry.discover("terminal")[0]["available"])
        registry.bind("terminal.exec", lambda args: "ok")
        terminal = {tool["name"]: tool for tool in registry.discover("terminal")}
        self.assertTrue(terminal["terminal.exec"]["available"])
        self.assertFalse(terminal["terminal.output"]["available"])
        self.assertEqual(registry.capabilities()["available"], 1)
        catalog = {tool["name"]: tool for tool in registry.noca_catalog()["tools"]}
        self.assertEqual(set(catalog["terminal.exec"]),
                         {"name", "service", "method", "path", "mutating",
                          "available", "description"})
        self.assertEqual(catalog["desktop.click"]["service"], "computer")
        self.assertTrue(catalog["terminal.exec"]["available"])
        self.assertFalse(catalog["desktop.click"]["available"])

    def test_unknown_tool_raises(self):
        with self.assertRaises(UnknownTool):
            full_registry().get("nope.nope")


class RegistryCallTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.registry = full_registry()
        self.registry.bind("desktop.click",
                           lambda args: self.calls.append(args) or {"ok": True})
        self.registry.bind("terminal.exec", lambda args: {"stdout": "hi"})

    def test_unbound_tool_is_unavailable(self):
        result = self.registry.call("browser.read", {}, approved=True, dry_run=False)
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.reason_code, "unavailable")

    def test_mutating_tool_needs_approval_and_dry_run_does_not_invoke(self):
        blocked = self.registry.call("desktop.click", {"x": 1, "y": 2})
        self.assertEqual(blocked.status, "needs_approval")
        dry = self.registry.call("desktop.click", {"x": 1, "y": 2},
                                 approved=True, dry_run=True)
        self.assertEqual(dry.status, "dry_run")
        self.assertEqual(self.calls, [])
        live = self.registry.call("desktop.click", {"x": 1, "y": 2},
                                  approved=True, dry_run=False)
        self.assertEqual(live.status, "executed")
        self.assertEqual(live.result, {"ok": True})
        self.assertEqual(self.calls, [{"x": 1, "y": 2}])

    def test_read_tool_runs_live_without_approval(self):
        self.registry.bind("browser.read", lambda args: {"url": "about:blank"})
        result = self.registry.call("browser.read", {}, dry_run=False)
        self.assertEqual(result.status, "executed")
        self.assertEqual(result.result, {"url": "about:blank"})

    def test_handler_error_fails_closed(self):
        def boom(args):
            raise RuntimeError("device gone")

        self.registry.bind("terminal.output", boom)
        result = self.registry.call("terminal.output", {}, dry_run=False)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason_code, "handler_error")
        self.assertNotIn("device gone", result.reason)

    def test_receipts_hold_hashes_and_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            registry = full_registry(ReceiptLog(path))
            registry.bind("terminal.exec", lambda args: {"stdout": "secret-output"})
            result = registry.call("terminal.exec", {"command": "echo secret-arg"},
                                   approved=True, dry_run=False)
            self.assertTrue(result.receipt_hash)
            ok, detail = verify(path)
            self.assertTrue(ok, detail)
            text = path.read_text()
            self.assertNotIn("secret-arg", text)
            self.assertNotIn("secret-output", text)


if __name__ == "__main__":
    unittest.main()
