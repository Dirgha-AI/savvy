"""MCP client tests: wire format, validation, history and fail-closed parsing."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.mcp_client import McpClient, McpError  # noqa: E402

INIT_RESULT = {
    "protocolVersion": "2024-11-05",
    "capabilities": {"tools": {}},
    "serverInfo": {"name": "savvy", "version": "0.1.0"},
}


def reply(request, result=None, error=None):
    """One JSON-RPC response line for a request payload."""
    response = {"jsonrpc": "2.0", "id": request["id"]}
    if error is not None:
        response["error"] = error
    else:
        response["result"] = result if result is not None else {}
    return json.dumps(response)


class FakeTransport:
    """Scripted transport: maps method -> response line(s); records sent lines."""

    def __init__(self, script=None):
        self.script = dict(script or {})
        self.sent = []

    def send(self, line):
        self.sent.append(line)
        request = json.loads(line)
        method = request.get("method")
        entry = self.script.get(method)
        if entry is None:
            raise AssertionError(f"unexpected request {method!r}")
        if isinstance(entry, list):
            entry = entry.pop(0)
        if callable(entry):
            entry = entry(request)
        return entry


def happy_script():
    return {
        "initialize": lambda request: reply(request, result=INIT_RESULT),
        "tools/list": lambda request: reply(
            request, result={"tools": [{"name": "echo", "inputSchema": {}}]}
        ),
        "tools/call": lambda request: reply(
            request, result={"content": [{"type": "text", "text": "hi"}]}
        ),
    }


class McpClientTests(unittest.TestCase):
    def client(self, script):
        return McpClient(FakeTransport(script), "fake-server")

    def test_initialize_sends_protocol_and_client_info(self):
        client = self.client(happy_script())
        result = client.initialize()
        self.assertEqual(result["serverInfo"], {"name": "savvy", "version": "0.1.0"})
        request = json.loads(client.transport.sent[0])
        self.assertEqual(request["jsonrpc"], "2.0")
        self.assertEqual(request["method"], "initialize")
        self.assertEqual(
            request["params"],
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "savvy", "version": "0.1.1"},
            },
        )

    def test_initialize_error_object_raises_with_code(self):
        client = self.client(
            {"initialize": lambda request: reply(
                request, error={"code": -32601, "message": "Method not found"}
            )}
        )
        with self.assertRaises(McpError) as caught:
            client.initialize()
        self.assertEqual(caught.exception.code, -32601)
        self.assertIn("Method not found", str(caught.exception))

    def test_initialize_malformed_json_raises(self):
        client = self.client({"initialize": "{not json"})
        with self.assertRaises(McpError) as caught:
            client.initialize()
        self.assertIn("{not json", str(caught.exception))

    def test_initialize_invalid_result_raises(self):
        for result in (
            {"protocolVersion": "2024-11-05"},
            {"serverInfo": {"name": "x"}},
            {"protocolVersion": "", "serverInfo": {}},
        ):
            with self.subTest(result=result):
                client = self.client(
                    {"initialize": lambda request, result=result: reply(request, result=result)}
                )
                with self.assertRaises(McpError):
                    client.initialize()

    def test_list_tools_dedupes_by_name_and_defaults_schema(self):
        tools = [
            {"name": "a", "inputSchema": {"type": "object"}},
            {"name": "a", "inputSchema": {"type": "string"}},
            {"name": "b"},
        ]
        client = self.client(
            {"tools/list": lambda request: reply(request, result={"tools": tools})}
        )
        got = client.list_tools()
        self.assertEqual([tool["name"] for tool in got], ["a", "b"])
        self.assertEqual(got[0]["inputSchema"], {"type": "object"})
        self.assertEqual(got[1]["inputSchema"], {})

    def test_list_tools_rejects_bad_entries(self):
        for result in (
            {},
            {"tools": "nope"},
            {"tools": [{"inputSchema": {}}]},
            {"tools": [{"name": 7}]},
            {"tools": [{"name": "a", "inputSchema": []}]},
        ):
            with self.subTest(result=result):
                client = self.client(
                    {"tools/list": lambda request, result=result: reply(request, result=result)}
                )
                with self.assertRaises(McpError):
                    client.list_tools()

    def test_call_tool_concatenates_text_items(self):
        content = [
            {"type": "text", "text": "hel"},
            {"type": "image", "data": "ignored"},
            {"type": "text", "text": "lo"},
        ]
        client = self.client(
            {"tools/call": lambda request: reply(request, result={"content": content})}
        )
        self.assertEqual(client.call_tool("echo", {"text": "hi"}), "hello")
        request = json.loads(client.transport.sent[0])
        self.assertEqual(request["params"], {"name": "echo", "arguments": {"text": "hi"}})

    def test_call_tool_is_error_raises_with_timeout_notes(self):
        client = self.client(
            {"tools/call": lambda request: reply(
                request,
                result={"isError": True, "content": [{"type": "text", "text": "boom"}]},
            )}
        )
        with self.assertRaises(McpError) as caught:
            client.call_tool("echo", {}, timeout_notes="30s limit")
        self.assertIn("boom", str(caught.exception))
        self.assertIn("30s limit", str(caught.exception))

    def test_call_tool_error_object_raises_with_code(self):
        client = self.client(
            {"tools/call": lambda request: reply(
                request, error={"code": -32000, "message": "server exploded"}
            )}
        )
        with self.assertRaises(McpError) as caught:
            client.call_tool("echo", {})
        self.assertEqual(caught.exception.code, -32000)
        self.assertIn("server exploded", str(caught.exception))

    def test_ids_increment_and_history_records_requests(self):
        client = self.client(happy_script())
        client.initialize()
        client.list_tools()
        client.call_tool("echo", {})
        self.assertEqual(
            client.history,
            [("initialize", 1), ("tools/list", 2), ("tools/call", 3)],
        )
        self.assertEqual(
            [json.loads(line)["id"] for line in client.transport.sent], [1, 2, 3]
        )

    def test_malformed_json_is_truncated_to_200_chars(self):
        client = self.client({"initialize": "x" * 500})
        with self.assertRaises(McpError) as caught:
            client.initialize()
        message = str(caught.exception)
        self.assertIn("x" * 200, message)
        self.assertNotIn("x" * 201, message)

    def test_no_subprocess_spawned(self):
        client = self.client(happy_script())
        with mock.patch("savvy.mcp_client.subprocess.Popen") as popen:
            client.initialize()
            client.list_tools()
            client.call_tool("echo", {})
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
