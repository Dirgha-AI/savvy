"""Contract test for the `savvy mcp` stdio server (newline-delimited JSON-RPC).

Spawns the real release binary and speaks to it over stdin/stdout. The binary
defaults to rust/target/release/savvy.exe and can be overridden with SAVVY_BIN.

Run from the savvy project root (after `cargo build --release`):

    python -m unittest tests.integration.mcp_contract
"""

import json
import os
import queue
import subprocess
import threading
import unittest
from pathlib import Path

DEFAULT_BIN = (
    Path(__file__).resolve().parents[2]
    / "rust"
    / "target"
    / "release"
    / ("savvy.exe" if os.name == "nt" else "savvy")
)
SAVVY_BIN = Path(os.environ.get("SAVVY_BIN", str(DEFAULT_BIN)))

EXPECTED_TOOLS = {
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
}

# The five tools that must document an object inputSchema (savvy_stop may be bare).
SCHEMA_TOOLS = (
    "savvy_observe", "savvy_plan", "savvy_act", "savvy_decide", "savvy_replay",
    "savvy_screenshot", "savvy_read_screen", "savvy_click", "savvy_type",
    "savvy_policy_check",
)

# Minimal arguments that satisfy each tool's required fields.
TOOL_ARGS = {
    "savvy_observe": {},
    "savvy_plan": {"intent": "open the browser"},
    "savvy_act": {"action": {"kind": "click", "text": "OK"}},
    "savvy_decide": {"question": "should I open the browser?"},
    "savvy_stop": {},
    "savvy_replay": {"workflow_id": "wf-contract-test"},
    "savvy_screenshot": {},
    "savvy_read_screen": {},
    "savvy_click": {"target": "OK"},
    "savvy_type": {"text": "hello"},
    "savvy_approval": {"verb": "status", "approval_id": "ap-none"},
    "savvy_policy_check": {"action": {"kind": "click", "target": "OK"}},
}

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "mcp-contract-test", "version": "0.0.0"},
    },
}


class McpProcess:
    """A `savvy mcp` subprocess with a bounded, thread-fed read loop."""

    def __init__(self, binary, timeout=15.0):
        self.timeout = timeout
        self.proc = subprocess.Popen(
            [str(binary), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)  # EOF sentinel

    def send_raw(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def send(self, payload):
        self.send_raw(json.dumps(payload))

    def read_response(self, timeout=None):
        """Next JSON response, or None if nothing arrived within the timeout."""
        try:
            line = self._lines.get(timeout=self.timeout if timeout is None else timeout)
        except queue.Empty:
            return None
        if line is None:
            raise EOFError("savvy mcp closed stdout")
        return json.loads(line)

    def request(self, payload, timeout=None):
        self.send(payload)
        return self.read_response(timeout)

    def assert_alive(self):
        returncode = self.proc.poll()
        if returncode is not None:
            raise AssertionError(f"savvy mcp exited unexpectedly with code {returncode}")

    def close_stdin(self):
        self.proc.stdin.close()

    def terminate(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self._reader.join(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


@unittest.skipUnless(
    SAVVY_BIN.exists(),
    f"savvy binary not found at {SAVVY_BIN}; build with "
    "`cargo build --release` or set SAVVY_BIN to the binary path",
)
class McpContractTest(unittest.TestCase):
    def setUp(self):
        self.server = McpProcess(SAVVY_BIN)

    def tearDown(self):
        self.server.terminate()

    def request_ok(self, payload):
        response = self.server.request(payload)
        self.assertIsNotNone(response, f"no response to {payload.get('method')}")
        self.assertNotIn("error", response, response)
        return response

    def test_initialize_handshake(self):
        response = self.request_ok(INITIALIZE)
        self.assertEqual(response.get("jsonrpc"), "2.0")
        result = response["result"]
        self.assertIsInstance(result.get("protocolVersion"), str)
        self.assertTrue(result["protocolVersion"])
        self.assertIn("tools", result.get("capabilities", {}))
        self.assertEqual(result.get("serverInfo", {}).get("name"), "savvy")

    def test_tools_list_contract(self):
        response = self.request_ok({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = response["result"]["tools"]
        self.assertEqual(len(tools), 12, [tool.get("name") for tool in tools])
        self.assertEqual({tool["name"] for tool in tools}, EXPECTED_TOOLS)
        by_name = {tool["name"]: tool for tool in tools}
        for name, tool in by_name.items():
            self.assertTrue(tool.get("description"), f"{name} has no description")
        for name in SCHEMA_TOOLS:
            schema = by_name[name].get("inputSchema")
            self.assertIsInstance(schema, dict, f"{name} has no inputSchema")
            self.assertEqual(schema.get("type"), "object", f"{name} schema is not an object")

    def test_tools_call_is_dry_run(self):
        for index, name in enumerate(sorted(EXPECTED_TOOLS)):
            with self.subTest(tool=name):
                response = self.request_ok(
                    {
                        "jsonrpc": "2.0",
                        "id": 100 + index,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": TOOL_ARGS.get(name, {})},
                    }
                )
                content = response["result"]["content"]
                self.assertTrue(content, f"tools/call {name} returned no content")
                self.assertEqual(content[0].get("type"), "text")
                text = content[0].get("text", "")
                self.assertTrue(text.strip(), f"{name} returned empty text")
                # policy_check answers with the gate verdict and approval verbs
                # with ticket state; neither executes an action.
                if name not in ("savvy_approval", "savvy_policy_check"):
                    self.assertIn("dry-run", text.lower(), f"{name} executed something: {text!r}")
        self.server.assert_alive()

    def test_unknown_method_errors_or_noops_and_stays_alive(self):
        self.server.send(
            {"jsonrpc": "2.0", "id": 40, "method": "savvy/does_not_exist", "params": {}}
        )
        response = self.server.read_response(timeout=1.0)
        if response is not None:
            # A conforming server answers with a JSON-RPC error object.
            self.assertIn("error", response, response)
            self.assertNotIn("result", response, response)
        response = self.request_ok(INITIALIZE)
        self.assertIn("result", response)
        self.server.assert_alive()

    def test_stdin_close_exits_zero(self):
        self.request_ok(INITIALIZE)
        self.server.close_stdin()
        returncode = self.server.proc.wait(timeout=15)
        self.assertEqual(returncode, 0)

    def test_malformed_json_line_is_survived(self):
        self.server.send_raw("{this is not json")
        response = self.server.read_response(timeout=1.0)
        self.assertIsNotNone(response, "malformed line must get a JSON-RPC parse error")
        self.assertEqual(response.get("jsonrpc"), "2.0")
        self.assertIsNone(response.get("id"), response)
        error = response.get("error") or {}
        self.assertEqual(error.get("code"), -32700, response)
        response = self.request_ok(INITIALIZE)
        self.assertIn("result", response)
        self.server.assert_alive()


if __name__ == "__main__":
    unittest.main()
