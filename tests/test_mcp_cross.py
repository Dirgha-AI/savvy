"""Cross-language MCP test: the real Rust ``savvy mcp`` server driven by the
Python :class:`~savvy.mcp_client.McpClient` over :class:`StdioTransport`.

Skipped when the release binary is absent: build it with ``cargo build
--release`` inside ``rust/`` (or point ``SAVVY_BIN`` at an existing binary).
"""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.mcp_client import McpClient, McpError, StdioTransport  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BIN = REPO_ROOT / "rust" / "target" / "release" / "savvy.exe"

TOOL_NAMES = [
    "savvy_observe",
    "savvy_plan",
    "savvy_act",
    "savvy_decide",
    "savvy_stop",
    "savvy_replay",
    "savvy_approval",
    "savvy_screenshot",
    "savvy_read_screen",
    "savvy_click",
    "savvy_type",
    "savvy_policy_check",
]

# Minimal arguments that satisfy each tool's required fields.
TOOL_ARGS = {
    "savvy_observe": {},
    "savvy_plan": {"intent": "open the browser"},
    "savvy_act": {"action": {"kind": "click", "text": "OK"}},
    "savvy_decide": {"question": "should I open the browser?"},
    "savvy_stop": {},
    "savvy_replay": {"workflow_id": "wf-cross-test"},
    "savvy_approval": {"verb": "status", "approval_id": "ap-none"},
    "savvy_screenshot": {},
    "savvy_read_screen": {},
    "savvy_click": {"target": "OK"},
    "savvy_type": {"text": "hello"},
    "savvy_policy_check": {"action": {"kind": "click", "target": "OK"}},
}


class RustMcpServerTests(unittest.TestCase):
    """Drive the compiled Rust MCP server through the real stdio transport."""

    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("SAVVY_BIN")
        cls.bin_path = Path(configured) if configured else DEFAULT_BIN
        cls.skip_reason = (
            f"savvy Rust binary not found at {cls.bin_path}; "
            "build it with `cargo build --release` in rust/ or set SAVVY_BIN"
        )

    def setUp(self):
        if not self.bin_path.exists():
            self.skipTest(self.skip_reason)
        # 30 s reader timeout: a hung server fails the test instead of blocking it.
        self.transport = StdioTransport([str(self.bin_path), "mcp"], timeout=30)
        self.client = McpClient(self.transport, "savvy-rust")

    def tearDown(self):
        transport = getattr(self, "transport", None)
        if transport is not None:
            transport.close()

    def request_raw(self, line):
        """Send one raw JSON-RPC line through the transport's public API."""
        return self.transport.send(line)

    # -- tests --------------------------------------------------------
    def test_initialize(self):
        result = self.client.initialize()
        self.assertIsInstance(result.get("protocolVersion"), str)
        self.assertTrue(result["protocolVersion"])
        self.assertEqual(result["serverInfo"]["name"], "savvy")

    def test_list_tools(self):
        tools = self.client.list_tools()
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)
        for tool in tools:
            self.assertIsInstance(tool.get("inputSchema"), dict, tool["name"])

    def test_call_each_tool(self):
        for name in TOOL_NAMES:
            with self.subTest(tool=name):
                text = self.client.call_tool(name, TOOL_ARGS[name])
                self.assertIsInstance(text, str)
                self.assertTrue(text.strip(), f"{name} returned empty text")
                if name == "savvy_observe":
                    self.assertIn("dry-run", text)

        # Missing required args: the Rust server answers with a JSON-RPC error
        # (-32602), so the client raises McpError instead of returning text.
        try:
            outcome = self.client.call_tool("savvy_plan", {})
        except McpError as exc:
            self.assertTrue(str(exc).strip())
        else:
            self.assertIsInstance(outcome, str)
            self.assertTrue(outcome.strip())

    def test_id_echo_and_unknown_method(self):
        echoed = self.request_raw(
            '{"jsonrpc":"2.0","id":77,"method":"initialize","params":{}}'
        )
        self.assertIn('"id":77', echoed)
        self.assertEqual(json.loads(echoed)["id"], 77)

        unknown = self.request_raw(
            '{"jsonrpc":"2.0","id":78,"method":"savvy/no_such_method","params":{}}'
        )
        response = json.loads(unknown)
        self.assertEqual(response["id"], 78)
        self.assertEqual(response["error"]["code"], -32601)

    def test_close(self):
        self.transport.close()
        self.assertIsNotNone(self.transport._proc.poll())


if __name__ == "__main__":
    unittest.main()
