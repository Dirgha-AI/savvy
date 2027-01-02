"""MCP stdio server tests: parity with rust/src/mcp_tools.rs + main.rs.

Covers initialize/tools/list, all six dry-run tool calls and their required
-argument errors, JSON-RPC error codes (-32700/-32600/-32601/-32602), id echo
and degradation, escaping (replies stay one line), the 1 MiB line cap with
drain-and-continue, `savvy mcp` dispatch in the CLI, and a real
subprocess/stdio loopback through McpClient + StdioTransport.
"""
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy import cli, mcp_server  # noqa: E402
from savvy.mcp_client import McpClient, StdioTransport  # noqa: E402
from savvy.mcp_server import (  # noqa: E402
    MCP_MAX_LINE, CappedLineReader, dispatch, handle_request, serve_stdio,
)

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


def call(tool: str, arguments: str, id_token: str = "1") -> str:
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},"method":"tools/call",'
        f'"params":{{"name":"{tool}","arguments":{{{arguments}}}}}}}'
    )


class HandleRequestTests(unittest.TestCase):
    """One request line in, one response line out (or None for blanks)."""

    def test_initialize(self):
        r = handle_request('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
        self.assertIn('"id":1', r)
        self.assertIn('"protocolVersion":"2024-11-05"', r)
        self.assertIn('"capabilities":{"tools":{}}', r)
        self.assertIn(f'"serverInfo":{{"name":"savvy","version":"0.2.2"}}', r)

    def test_tools_list_has_seven_tools(self):
        r = handle_request('{"jsonrpc":"2.0","id":"L","method":"tools/list"}')
        self.assertIn('"id":"L"', r)
        tools = json.loads(r)["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)
        for tool in tools:
            self.assertIsInstance(tool["inputSchema"], dict, tool["name"])
            self.assertIn("description", tool)

    def test_blank_lines_are_silent(self):
        self.assertIsNone(handle_request(""))
        self.assertIsNone(handle_request("   \t "))
        self.assertIsNone(handle_request("\r"))


class ToolCallTests(unittest.TestCase):
    """All six tools: dry-run replies and required-argument errors."""

    def test_observe_defaults_to_screen_scope(self):
        r = dispatch(call("savvy_observe", ""), "1")
        self.assertIn("dry-run observe: scope=screen; no capture in core", r)
        self.assertTrue(r.startswith('{"jsonrpc":"2.0"'))

    def test_observe_honours_scope(self):
        r = dispatch(call("savvy_observe", '"scope":"terminal"'), "1")
        self.assertIn("scope=terminal", r)

    def test_observe_non_string_scope_falls_back_to_default(self):
        r = dispatch(call("savvy_observe", '"scope":5'), "1")
        self.assertIn("scope=screen", r)

    def test_plan_replies_with_intent(self):
        r = dispatch(call("savvy_plan", '"intent":"open mail"'), "2")
        self.assertIn("dry-run plan for: open mail", r)

    def test_plan_requires_intent(self):
        r = dispatch(call("savvy_plan", ""), "3")
        self.assertIn('"code":-32602', r)
        self.assertIn("intent required", r)

    def test_plan_non_string_intent_is_required_error(self):
        r = dispatch(call("savvy_plan", '"intent":7'), "3")
        self.assertIn("intent required", r)

    def test_act_classifies_action(self):
        r = dispatch(
            call("savvy_act", '"action":{"kind":"click","text":"ok button"}'), "4"
        )
        self.assertIn("dry-run act: kind=click", r)
        self.assertIn("risk=Write", r)
        self.assertIn("decision=Allow", r)

    def test_act_requires_action(self):
        r = dispatch(call("savvy_act", ""), "5")
        self.assertIn('"code":-32602', r)
        self.assertIn("action required", r)

    def test_act_with_sudo_text_reports_block(self):
        r = dispatch(
            call("savvy_act", '"action":{"kind":"script","text":"sudo rm -rf /"}'), "6"
        )
        self.assertIn("risk=Destructive", r)
        self.assertIn("decision=Block", r)

    def test_act_flag_grants_nothing(self):
        r = dispatch(
            call("savvy_act", '"action":{"kind":"click"},"approved":true'), "7"
        )
        # A caller-supplied boolean is not a decision: the action still needs a
        # ticket bound to its hash.
        self.assertIn("approval required", r)
        self.assertIn("caller-supplied approved flag grants nothing", r)

    def test_act_non_object_action_is_invalid_argument(self):
        for arguments, message in (
            ('"action":null', "action must be an object"),
            ('"action":"rm -rf /tmp/xyz"', "action must be an object"),
            ('"action":{}', "action kind must be a non-empty string"),
            ('"action":{"kind":5}', "action kind must be a non-empty string"),
            ('"action":{"kind":"click","target":7}', "action target must be a string"),
        ):
            with self.subTest(arguments=arguments):
                r = dispatch(call("savvy_act", arguments), "7")
                self.assertIn('"code":-32602', r)
                self.assertIn(message, r)
                self.assertNotIn("dry-run act", r)
                self.assertNotIn("approval required", r)

    def test_decide_includes_rules_judgment(self):
        r = dispatch(
            call("savvy_decide", '"question":"should I delete this file"'), "8"
        )
        self.assertIn("dry-run decide: should I delete this file", r)
        self.assertIn("speech_for_me=false", r)
        self.assertIn("is_risky=true", r)

    def test_decide_wake_word_is_speech_for_me(self):
        r = dispatch(
            call("savvy_decide", '"question":"savvy open the mail"'), "8"
        )
        self.assertIn("speech_for_me=true", r)

    def test_decide_requires_question(self):
        r = dispatch(call("savvy_decide", ""), "9")
        self.assertIn('"code":-32602', r)
        self.assertIn("question required", r)

    def test_stop_reports_no_active_task(self):
        r = dispatch(call("savvy_stop", ""), "10")
        self.assertIn("dry-run stop: no active task", r)

    def test_replay_requires_workflow_id(self):
        r = dispatch(call("savvy_replay", ""), "11")
        self.assertIn('"code":-32602', r)
        self.assertIn("workflow_id required", r)

    def test_replay_reports_zero_steps(self):
        r = dispatch(call("savvy_replay", '"workflow_id":"wf-7"'), "12")
        self.assertIn("dry-run replay: wf-7 (0 steps executed)", r)

    def test_unknown_tool_is_invalid_params(self):
        r = dispatch(call("savvy_nope", ""), "13")
        self.assertIn('"code":-32602', r)
        self.assertIn("unknown tool savvy_nope", r)

    def test_params_must_be_object(self):
        line = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[1]}'
        r = handle_request(line)
        self.assertIn('"code":-32602', r)
        self.assertIn("params must be an object", r)

    def test_tool_name_required(self):
        line = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{}}'
        r = handle_request(line)
        self.assertIn('"code":-32602', r)
        self.assertIn("tool name required", r)

    def test_arguments_must_be_object(self):
        line = ('{"jsonrpc":"2.0","id":1,"method":"tools/call",'
                '"params":{"name":"savvy_stop","arguments":[1]}}')
        r = handle_request(line)
        self.assertIn('"code":-32602', r)
        self.assertIn("arguments must be an object", r)

    def test_null_arguments_allowed(self):
        line = ('{"jsonrpc":"2.0","id":1,"method":"tools/call",'
                '"params":{"name":"savvy_stop","arguments":null}}')
        r = handle_request(line)
        self.assertIn("dry-run stop: no active task", r)


class ErrorAndIdTests(unittest.TestCase):
    """JSON-RPC framing errors and id echo rules."""

    def test_malformed_json_gets_parse_error_null_id(self):
        r = handle_request("{this is not json")
        self.assertIn('"id":null', r)
        self.assertIn('"code":-32700', r)
        self.assertIn("Parse error:", r)
        self.assertIn('"error"', r)

    def test_non_object_json_is_invalid_request(self):
        r = handle_request("[1,2,3]")
        self.assertIn('"id":null', r)
        self.assertIn('"code":-32600', r)

    def test_invalid_id_token_is_parse_error(self):
        r = handle_request('{"jsonrpc":"2.0","id":12 34,"method":"initialize"}')
        self.assertIn('"id":null', r)
        self.assertIn('"code":-32700', r)
        self.assertNotIn("12 34", r)
        self.assertNotIn('"result"', r)

    def test_invalid_id_values_degrade_to_null(self):
        for bad in ("true", "false", '[1]', '{"x":1}'):
            with self.subTest(id=bad):
                line = f'{{"jsonrpc":"2.0","id":{bad},"method":"initialize"}}'
                r = handle_request(line)
                self.assertIn('"id":null', r)
                self.assertIn('"result"', r)

    def test_missing_id_is_null(self):
        r = handle_request('{"jsonrpc":"2.0","method":"initialize"}')
        self.assertIn('"id":null', r)
        self.assertIn('"result"', r)

    def test_string_numeric_and_null_ids_echo(self):
        r = handle_request('{"jsonrpc":"2.0","id":"req-9","method":"tools/list"}')
        self.assertIn('"id":"req-9"', r)
        r = handle_request('{"jsonrpc":"2.0","id":42,"method":"initialize"}')
        self.assertIn('"id":42', r)
        r = handle_request('{"jsonrpc":"2.0","id":null,"method":"initialize"}')
        self.assertIn('"id":null', r)

    def test_raw_number_id_echoes_verbatim(self):
        # 1e3 must echo as the token "1e3", not a re-encoded 1000.0.
        r = handle_request('{"jsonrpc":"2.0","id":1e3,"method":"initialize"}')
        self.assertIn('"id":1e3', r)

    def test_id_string_escapes_reencode(self):
        line = r'{"jsonrpc":"2.0","id":"a\"b\\c\n\u00e9","method":"initialize"}'
        r = handle_request(line)
        self.assertIn('"id":"a\\"b\\\\c\\né"', r)
        self.assertNotIn("\n", r)

    def test_id_cannot_break_out_of_field(self):
        line = (
            r'{"jsonrpc":"2.0","id":"x\"}, \"method\":\"tools/list",'
            r'"method":"initialize"}'
        )
        r = handle_request(line)
        self.assertIn('"result"', r)
        self.assertIn("protocolVersion", r)
        self.assertNotIn('"tools":[', r)
        self.assertNotIn("\n", r)

    def test_invalid_requests_get_32600(self):
        r = handle_request('{"jsonrpc":"2.0","id":5}')
        self.assertIn('"code":-32600', r)
        self.assertIn('"id":5', r)

        r = handle_request('{"jsonrpc":"2.0","id":6,"method":123}')
        self.assertIn('"code":-32600', r)

        r = handle_request('{"jsonrpc":"1.0","id":7,"method":"initialize"}')
        self.assertIn('"code":-32600', r)

        r = handle_request('{"id":8,"method":"initialize"}')
        self.assertIn('"code":-32600', r)

    def test_unknown_method_gets_32601(self):
        r = handle_request('{"jsonrpc":"2.0","id":9,"method":"unknown/method"}')
        self.assertIn('"code":-32601', r)
        self.assertIn('"id":9', r)
        self.assertIn("Method not found", r)

    def test_deep_nesting_is_parse_error(self):
        deep = "[" * 200 + "]" * 200
        r = handle_request(deep)
        self.assertIn('"code":-32700', r)
        self.assertIn('"id":null', r)

    def test_nan_and_infinity_rejected(self):
        for bad in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=bad):
                r = handle_request(f'{{"jsonrpc":"2.0","id":1,"x":{bad}}}')
                self.assertIn('"code":-32700', r)

    def test_spaces_around_colon_tolerated(self):
        line = ('{"jsonrpc":"2.0","id":15,"method":"tools/call",'
                '"params":{"name" : "savvy_plan","arguments":{"intent" : "pay invoice"}}}')
        r = handle_request(line)
        self.assertIn("dry-run plan for: pay invoice", r)

    def test_argument_text_cannot_hijack_method_dispatch(self):
        line = (
            r'{"jsonrpc":"2.0","id":20,"method":"tools/call","params":'
            r'{"name":"savvy_plan","arguments":{"intent":'
            r'"say \"initialize\" and \"tools/list\" and \"tools/call\""}}}'
        )
        r = handle_request(line)
        self.assertIn('"result"', r)
        self.assertIn(
            r'dry-run plan for: say \"initialize\" and \"tools/list\" and \"tools/call\"',
            r,
        )
        self.assertNotIn("protocolVersion", r)
        self.assertNotIn('"tools":[', r)

    def test_nested_name_cannot_change_tool(self):
        line = (
            '{"jsonrpc":"2.0","id":22,"method":"tools/call","params":'
            '{"name":"savvy_stop","arguments":{"name":"savvy_plan","intent":"x"}}}'
        )
        r = handle_request(line)
        self.assertIn("dry-run stop: no active task", r)
        self.assertNotIn("dry-run plan", r)


class EscapingTests(unittest.TestCase):
    """Replies re-escape quotes/newlines and stay a single line."""

    def test_intent_quotes_and_newlines_are_json_escaped(self):
        line = call("savvy_plan", '"intent":"he said \\"hi\\"\\nthen left"', "14")
        r = dispatch(line, "14")
        self.assertIn(r'he said \"hi\"\nthen left', r)
        self.assertNotIn("\n", r)

    def test_unicode_passes_through_unescaped(self):
        r = dispatch(call("savvy_plan", '"intent":"café ✓"'), "1")
        self.assertIn("dry-run plan for: café ✓", r)
        self.assertNotIn("\\u", r)


class LineCapTests(unittest.TestCase):
    """The 1 MiB line cap: reject, drain, keep serving."""

    def test_max_line_constant(self):
        self.assertEqual(MCP_MAX_LINE, 1_048_576)

    def test_capped_reader_returns_lines(self):
        reader = CappedLineReader(io.BytesIO(b'{"id":1}\n{"id":2}\n'))
        self.assertEqual(reader.read_line(1024), ('{"id":1}', False))
        self.assertEqual(reader.read_line(1024), ('{"id":2}', False))
        self.assertIsNone(reader.read_line(1024))

    def test_capped_reader_last_line_without_newline(self):
        reader = CappedLineReader(io.BytesIO(b'{"id":1}'))
        self.assertEqual(reader.read_line(1024), ('{"id":1}', False))
        self.assertIsNone(reader.read_line(1024))

    def test_capped_reader_strips_crlf(self):
        reader = CappedLineReader(io.BytesIO(b'{"id":1}\r\n'))
        self.assertEqual(reader.read_line(1024), ('{"id":1}', False))

    def test_overlong_line_is_flagged_and_drained(self):
        overlong = b"x" * (1024 + 10)
        reader = CappedLineReader(io.BytesIO(overlong + b"\n" + b'{"id":2}\n'))
        self.assertEqual(reader.read_line(1024), ("", True))
        self.assertEqual(reader.read_line(1024), ('{"id":2}', False))

    def test_exactly_max_bytes_is_allowed(self):
        line = b"x" * 1024
        reader = CappedLineReader(io.BytesIO(line + b"\n"))
        self.assertEqual(reader.read_line(1024), ("x" * 1024, False))

    def test_serve_stdio_rejects_overlong_and_continues(self):
        payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        pad = b" " * (MCP_MAX_LINE + 1)
        stdin = io.BytesIO(payload + pad + b"\n" + payload + b'   \n')
        stdout = io.StringIO()
        serve_stdio(stdin, stdout)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn('"protocolVersion"', lines[0])
        self.assertIn('"code":-32600', lines[1])
        self.assertIn(f"line exceeds {MCP_MAX_LINE} bytes", lines[1])
        self.assertIn('"protocolVersion"', lines[2])

    def test_serve_stdio_blank_line_produces_no_output(self):
        stdin = io.BytesIO(b"   \n" + b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n')
        stdout = io.StringIO()
        serve_stdio(stdin, stdout)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('"tools":[', lines[0])

    def test_serve_stdio_supports_binary_stdout(self):
        stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
        stdout = io.BytesIO()
        serve_stdio(stdin, stdout)
        self.assertIn(b'"protocolVersion"', stdout.getvalue())


class CliTests(unittest.TestCase):
    """`savvy mcp` dispatch and help/unknown-command surfaces."""

    def test_mcp_dispatch_calls_serve_stdio(self):
        with mock.patch("savvy.mcp_server.serve_stdio") as served:
            code = cli.main(["mcp"])
        served.assert_called_once_with()
        self.assertEqual(code, 0)

    def test_mcp_console_entry_point_serves_stdio(self):
        with mock.patch("savvy.mcp_server.serve_stdio") as served:
            mcp_server.main()
        served.assert_called_once_with()

    def test_help_lists_mcp(self):
        for flag in ("-h", "--help", "help"):
            with self.subTest(flag=flag):
                out = io.StringIO()
                with mock.patch("sys.stdout", new=out):
                    code = cli.main([flag])
                self.assertEqual(code, 0)
                self.assertIn("| mcp]", out.getvalue())

    def test_unknown_command_lists_mcp(self):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("sys.stdout", new=out), mock.patch("sys.stderr", new=err):
            code = cli.main(["nope"])
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("unknown command: nope", err.getvalue())
        self.assertIn("mcp", err.getvalue())
        self.assertIn("savvy --help", err.getvalue())

    def test_version_prints_and_exits_zero(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", new=out):
            code = cli.main(["--version"])
        self.assertEqual(code, 0)
        self.assertRegex(out.getvalue().strip(), r"^savvy \d+\.\d+\.\d+$")

    def test_mcp_help_prints_usage_without_serving(self):
        out = io.StringIO()
        with mock.patch("savvy.mcp_server.serve_stdio") as served, mock.patch("sys.stdout", new=out):
            code = cli.main(["mcp", "--help"])
        served.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("usage: savvy mcp", out.getvalue())

    def test_mcp_extra_args_still_serve(self):
        with mock.patch("savvy.mcp_server.serve_stdio") as served:
            code = cli.main(["mcp", "--ignored"])
        served.assert_called_once_with()
        self.assertEqual(code, 0)


class SubprocessLoopbackTests(unittest.TestCase):
    """Real stdio loopback: `python -m savvy.mcp_server` via McpClient."""

    @classmethod
    def setUpClass(cls):
        env = dict(os.environ)
        src = str(ROOT / "src")
        existing = env.get("PYTHONPATH", "")
        if src not in existing.split(os.pathsep):
            env["PYTHONPATH"] = src + (os.pathsep + existing if existing else "")
        cls.env = env

    def _client(self) -> McpClient:
        transport = StdioTransport(
            [sys.executable, "-m", "savvy.mcp_server"], timeout=30, env=self.env
        )
        self.addCleanup(transport.close)
        return McpClient(transport, "savvy-python")

    def test_initialize_list_and_call(self):
        client = self._client()
        result = client.initialize()
        self.assertEqual(result["serverInfo"]["name"], "savvy")
        self.assertEqual(result["protocolVersion"], "2024-11-05")

        tools = client.list_tools()
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)

        text = client.call_tool("savvy_observe", {})
        self.assertIn("dry-run observe: scope=screen; no capture in core", text)
        text = client.call_tool("savvy_act", {"action": {"kind": "click"}})
        self.assertIn("dry-run act: kind=click", text)
        text = client.call_tool("savvy_decide", {"question": "should I delete this file"})
        self.assertIn("speech_for_me=false", text)
        self.assertIn("is_risky=true", text)

    def test_unicode_survives_the_round_trip(self):
        client = self._client()
        client.initialize()
        text = client.call_tool("savvy_plan", {"intent": "café ✓ plan"})
        self.assertIn("dry-run plan for: café ✓ plan", text)

    def test_cli_main_mcp_subprocess(self):
        # `savvy.cli.main(["mcp"])` must serve the same protocol.
        proc = subprocess.run(
            [sys.executable, "-c",
             "from savvy.cli import main; raise SystemExit(main(['mcp']))"],
            input='{"jsonrpc":"2.0","id":7,"method":"initialize"}\n',
            capture_output=True, text=True, encoding="utf-8", env=self.env,
            cwd=str(ROOT), timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"id":7', proc.stdout)
        self.assertIn('"protocolVersion":"2024-11-05"', proc.stdout)


class AdapterSurfaceTests(unittest.TestCase):
    """Explicit computer-use primitives (screenshot/click/type/read_screen/policy_check)."""

    @staticmethod
    def _text(response: str) -> str:
        return json.loads(response)["result"]["content"][0]["text"]

    @staticmethod
    def _ticket(text: str) -> tuple[str, str]:
        import re
        m = re.search(r"id=(ap-[0-9a-f]+) action_hash=([0-9a-f]+)", text)
        assert m is not None, text
        return m.group(1), m.group(2)

    def test_screenshot_is_dry_run_and_honours_scope(self):
        r = dispatch(call("savvy_screenshot", ""), "1")
        self.assertIn("dry-run screenshot: scope=screen; no capture in core", r)
        r = dispatch(call("savvy_screenshot", '"scope":"browser"'), "1")
        self.assertIn("scope=browser", r)

    def test_read_screen_is_dry_run(self):
        r = dispatch(call("savvy_read_screen", ""), "1")
        self.assertIn("dry-run read_screen: scope=screen; no capture in core", r)

    def test_click_requires_target(self):
        r = dispatch(call("savvy_click", ""), "1")
        self.assertIn('"code":-32602', r)
        self.assertIn("target required", r)
        r = dispatch(call("savvy_click", '"target":"   "'), "1")
        self.assertIn("target required", r)

    def test_click_asks_for_an_approval_ticket(self):
        r = dispatch(call("savvy_click", '"target":"Submit order"'), "1")
        text = self._text(r)
        self.assertIn("dry-run click: kind=click", text)
        self.assertIn("risk=Write", text)
        self.assertIn("approval required", text)
        approval_id, action_hash = self._ticket(text)
        self.assertTrue(approval_id.startswith("ap-"))
        self.assertEqual(len(action_hash), 64)

    def test_click_runs_once_after_a_bound_approval(self):
        text = self._text(dispatch(call("savvy_click", '"target":"OK"'), "1"))
        approval_id, action_hash = self._ticket(text)
        decided = dispatch(call("savvy_approval",
            f'"verb":"decide","approval_id":"{approval_id}",'
            f'"action_hash":"{action_hash}","decision":"approve"'), "2")
        payload = json.loads(
            json.loads(decided)["result"]["content"][0]["text"])
        self.assertEqual(payload["status"], "approved")
        args = (f'"target":"OK","approval_id":"{approval_id}",'
                f'"action_hash":"{action_hash}"')
        first = self._text(dispatch(call("savvy_click", args), "3"))
        self.assertIn("approval accepted", first)
        self.assertIn("dry-run executed once", first)
        replay = self._text(dispatch(call("savvy_click", args), "4"))
        self.assertIn("approval replay", replay)
        self.assertIn("not executed again", replay)

    def test_click_approval_is_bound_to_the_target(self):
        text = self._text(dispatch(call("savvy_click", '"target":"Delete"'), "1"))
        approval_id, action_hash = self._ticket(text)
        dispatch(call("savvy_approval",
            f'"verb":"decide","approval_id":"{approval_id}",'
            f'"action_hash":"{action_hash}","decision":"approve"'), "2")
        other = self._text(dispatch(call("savvy_click",
            f'"target":"Pay now","approval_id":"{approval_id}",'
            f'"action_hash":"{action_hash}"'), "3"))
        self.assertIn("approval refused", other)
        self.assertIn("not executed", other)

    def test_type_requires_text(self):
        r = dispatch(call("savvy_type", ""), "1")
        self.assertIn("text required", r)
        r = dispatch(call("savvy_type", '"text":5'), "1")
        self.assertIn("text required", r)

    def test_type_is_gated_and_asks_for_approval(self):
        text = self._text(dispatch(call("savvy_type", '"text":"hello"'), "1"))
        self.assertIn("dry-run type: kind=type", text)
        self.assertIn("risk=Write", text)
        self.assertIn("approval required", text)

    def test_type_with_destructive_text_is_blocked(self):
        text = self._text(dispatch(call("savvy_type", '"text":"sudo rm -rf /"'), "1"))
        self.assertIn("decision=Block", text)
        self.assertIn("hard rule", text)
        self.assertNotIn("approval required", text)

    def test_policy_check_reports_the_gate_verdict_without_executing(self):
        payload = json.loads(self._text(dispatch(call("savvy_policy_check",
            '"action":{"kind":"click","target":"OK"}'), "1")))
        self.assertEqual(payload["risk"], "Write")
        self.assertEqual(payload["decision"], "Allow")
        self.assertTrue(payload["mutating"])
        self.assertEqual(len(payload["action_hash"]), 64)

    def test_policy_check_block_for_destructive_action(self):
        payload = json.loads(self._text(dispatch(call("savvy_policy_check",
            '"action":{"kind":"script","text":"sudo rm -rf /"}'), "1")))
        self.assertEqual(payload["decision"], "Block")
        self.assertEqual(payload["risk"], "Destructive")
        self.assertFalse(payload["mutating"])

    def test_policy_check_hash_matches_the_click_ticket(self):
        ticket_text = self._text(dispatch(call("savvy_click", '"target":"OK"'), "1"))
        _, ticket_hash = self._ticket(ticket_text)
        payload = json.loads(self._text(dispatch(call("savvy_policy_check",
            '"action":{"kind":"click","target":"OK"}'), "2")))
        self.assertEqual(payload["action_hash"], ticket_hash)

    def test_policy_check_requires_action(self):
        r = dispatch(call("savvy_policy_check", ""), "1")
        self.assertIn("action required", r)

    def test_policy_check_rejects_malformed_action_instead_of_allow(self):
        # A string action used to coerce to an empty click and return Allow
        # with the hash of that empty click, not of the caller's command.
        for arguments in ('"action":"rm -rf /tmp/xyz"', '"action":{}',
                          '"action":{"text":"rm -rf /tmp/xyz"}'):
            with self.subTest(arguments=arguments):
                r = dispatch(call("savvy_policy_check", arguments), "1")
                self.assertIn('"code":-32602', r)
                self.assertNotIn('"decision":"Allow"', r)
                self.assertNotIn("action_hash", r)

    def test_tools_list_declares_action_kind_required(self):
        tools = {tool["name"]: tool for tool in json.loads(
            handle_request('{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
        )["result"]["tools"]}
        for name in ("savvy_act", "savvy_approval", "savvy_policy_check"):
            schema = tools[name]["inputSchema"]["properties"]["action"]
            self.assertEqual(schema.get("required"), ["kind"], name)
            self.assertEqual(schema["properties"]["kind"]["type"], "string", name)

    def test_notifications_get_no_reply_line(self):
        r = handle_request('{"jsonrpc":"2.0","method":"notifications/initialized"}')
        self.assertIsNone(r)
        r = handle_request('{"jsonrpc":"2.0","method":"notifications/cancelled","params":{}}')
        self.assertIsNone(r)

    def test_notification_does_not_silence_requests(self):
        out = io.StringIO()
        serve_stdio(
            io.BytesIO(
                b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            ),
            out,
            mcp_server.McpSession(),
        )
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('"id":1', lines[0])


if __name__ == "__main__":
    unittest.main()
