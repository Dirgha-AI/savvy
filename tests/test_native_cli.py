"""Tests for savvy.native_cli: `savvy models` and `savvy run` (dry-run only)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.receipts import verify  # noqa: E402


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


def write_script(path: Path, replies: list[str]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in replies) + "\n", encoding="utf-8")
    return path


class ModelsCliTests(unittest.TestCase):
    def test_models_list_json(self):
        code, out, _err = run_cli(native_cli.cmd_models, ["list", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        ids = [p["id"] for p in payload["profiles"]]
        self.assertIn("ui-tars-1.5-7b", ids)
        self.assertIn("generic", ids)

    def test_models_list_text(self):
        code, out, _err = run_cli(native_cli.cmd_models, ["list"])
        self.assertEqual(code, 0)
        self.assertIn("ui-tars-1.5-7b", out)
        self.assertIn("Apache-2.0", out)

    def test_models_show_resolves_and_falls_back(self):
        code, out, _err = run_cli(native_cli.cmd_models,
                                  ["show", "ByteDance-Seed/UI-TARS-1.5-7B", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["resolved"], "ui-tars-1.5-7b")
        self.assertEqual(payload["coordinate_space"], "0-1000")
        code, out, _err = run_cli(native_cli.cmd_models, ["show", "vendor/unknown", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["resolved"], "generic")

    def test_models_default_json(self):
        env = {k: v for k, v in os.environ.items() if k != "SAVVY_GROUNDER_MODEL"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, out, _err = run_cli(native_cli.cmd_models, ["default", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["default"], "indeed-ui-8b")
        self.assertEqual(payload["laptop_fallback"], "qwen3-vl-4b")
        self.assertEqual(payload["env"], "SAVVY_GROUNDER_MODEL")
        self.assertEqual(payload["resolved"], "indeed-ui-8b")
        self.assertEqual(payload["source"], "default")

    def test_models_default_env_override(self):
        with mock.patch.dict(os.environ, {"SAVVY_GROUNDER_MODEL": "laptop-fallback"}):
            code, out, _err = run_cli(native_cli.cmd_models, ["default", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["resolved"], "qwen3-vl-4b")
        self.assertEqual(payload["resolved_profile"], "qwen3-vl-4b")
        self.assertEqual(payload["source"], "env")


class ParseCliTests(unittest.TestCase):
    def test_parse_command_line(self):
        code, out, _err = run_cli(native_cli.cmd_parse, ["click 10, 20", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["verb"], "click")
        self.assertEqual(payload["coords"], [10, 20])

    def test_parse_command_line_text_matches_rust_shape(self):
        code, out, _err = run_cli(native_cli.cmd_parse, ["click 10, 20"])
        self.assertEqual(code, 0)
        self.assertIn('ParsedCommand { verb: "click"', out)
        self.assertIn("coords: [10, 20]", out)

    def test_parse_element_ref_requires_shown_ids(self):
        code, _out, _err = run_cli(native_cli.cmd_parse, ["press #2", "--json"])
        self.assertEqual(code, 1)
        code, out, _err = run_cli(native_cli.cmd_parse,
                                  ["press #2", "--element-ids", "1,2", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["element_id"], 2)

    def test_parse_native_reply(self):
        raw = ("Thought: click search.\n"
               "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')")
        code, out, _err = run_cli(native_cli.cmd_parse, [
            raw, "--native", "--width", "1280", "--height", "800", "--json",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["native"]["name"], "click")
        self.assertEqual(payload["action"]["target"], "640,400")
        self.assertEqual(payload["gate"]["decision"], "allow")

    def test_parse_native_rejects_unknown(self):
        code, out, _err = run_cli(native_cli.cmd_parse, [
            "Action: teleport(x=1)", "--native", "--json",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["parsed"])


class RunCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_run_script_dry_run_json_and_trace(self):
        script = write_script(self.tmp / "script.jsonl", [
            "Thought: click search.\nAction: click(start_box='<|box_start|>(177,549)<|box_end|>')",
            "Thought: type.\nAction: type(content='quarterly report')",
            "Thought: done.\nAction: finished(content='ok')",
        ])
        trace = self.tmp / "trace.jsonl"
        receipts = self.tmp / "receipts.jsonl"
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "Search for the quarterly report",
            "--script", str(script), "--trace", str(trace),
            "--receipts", str(receipts), "--json",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["receipts"], 3)
        self.assertTrue(payload["receipts_verified"])
        self.assertEqual(len(payload["steps"]), 3)
        self.assertTrue(trace.exists())
        self.assertEqual(len(trace.read_text().splitlines()), 4)
        ok, message = verify(receipts)
        self.assertTrue(ok, message)

    def test_run_script_text_output(self):
        script = write_script(self.tmp / "script.jsonl", ["Action: finished(content='ok')"])
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "do it", "--script", str(script),
            "--receipts", str(self.tmp / "r.jsonl"),
        ])
        self.assertEqual(code, 0)
        self.assertIn("status=done", out)
        self.assertIn("receipts_verified=True", out)

    def test_run_blocked_then_reflection_then_done(self):
        script = write_script(self.tmp / "script.jsonl", [
            "Action: type(content='password: hunter2')",
            "Action: finished(content='ok')",
        ])
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "type", "--script", str(script),
            "--receipts", str(self.tmp / "r.jsonl"), "--json",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["reflections"], 1)
        self.assertEqual(payload["steps"][0]["status"], "blocked")

    def test_run_live_is_refused(self):
        code, out, err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", "x.jsonl", "--live", "--json",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["reason_code"], "live_requires_executor")
        code, _out, err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", "x.jsonl", "--live",
        ])
        self.assertEqual(code, 1)
        self.assertIn("refused", err)

    def test_run_usage_errors(self):
        code, _out, err = run_cli(native_cli.cmd_run, ["--instruction", "click"])
        self.assertEqual(code, 2)
        self.assertIn("exactly one of --script or --base-url", err)
        code, _out, err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", str(self.tmp / "missing.jsonl"),
        ])
        self.assertEqual(code, 2)
        bad = self.tmp / "bad.jsonl"
        bad.write_text("not json\n", encoding="utf-8")
        code, _out, err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", str(bad),
        ])
        self.assertEqual(code, 2)

    def test_run_invalid_budget_is_usage_error(self):
        script = write_script(self.tmp / "script.jsonl", ["Action: finished()"])
        for extra in (["--max-steps", "0"], ["--max-observations", "0"],
                      ["--max-reflections", "-1"]):
            with self.subTest(extra=extra):
                code, _out, err = run_cli(native_cli.cmd_run, [
                    "--instruction", "click", "--script", str(script), *extra,
                ])
                self.assertEqual(code, 2)
                self.assertIn("must be", err)

    def test_run_step_budget_exit_code(self):
        script = write_script(self.tmp / "script.jsonl", [
            "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')",
        ])
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", str(script),
            "--max-steps", "1", "--receipts", str(self.tmp / "r.jsonl"), "--json",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "step_budget_exhausted")

    def test_run_approve_allows_confirm_action(self):
        script = write_script(self.tmp / "script.jsonl", [
            "Action: type(content='delete file')",
            "Action: finished()",
        ])
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "delete", "--script", str(script), "--approve",
            "--receipts", str(self.tmp / "r.jsonl"), "--json",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "done")

    def test_run_default_model_is_indeed_ui_8b(self):
        script = write_script(self.tmp / "script.jsonl", ["Action: finished(content='ok')"])
        env = {k: v for k, v in os.environ.items() if k != "SAVVY_GROUNDER_MODEL"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "do it", "--script", str(script),
                "--receipts", str(self.tmp / "r.jsonl"), "--json",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["model"], "indeed-ui-8b")

    def test_run_env_swaps_grounder_model(self):
        script = write_script(self.tmp / "script.jsonl", ["Action: finished(content='ok')"])
        with mock.patch.dict(os.environ, {"SAVVY_GROUNDER_MODEL": "laptop-fallback"}):
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "do it", "--script", str(script),
                "--receipts", str(self.tmp / "r.jsonl"), "--json",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["model"], "qwen3-vl-4b")

    def test_run_model_flag_overrides_env(self):
        script = write_script(self.tmp / "script.jsonl", ["Action: finished(content='ok')"])
        with mock.patch.dict(os.environ, {"SAVVY_GROUNDER_MODEL": "laptop-fallback"}):
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "do it", "--script", str(script),
                "--model", "ui-tars-1.5-7b",
                "--receipts", str(self.tmp / "r.jsonl"), "--json",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["model"], "ui-tars-1.5-7b")

    def test_run_no_preconditions_flag(self):
        script = write_script(self.tmp / "script.jsonl", [
            "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')",
            "Action: finished(content='ok')",
        ])
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "click", "--script", str(script),
            "--no-preconditions", "--receipts", str(self.tmp / "r.jsonl"), "--json",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["precondition_blocks"], 0)


class _ModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        payload = json.dumps({"choices": [{"message": {
            "content": "Thought: done.\nAction: finished(content='from endpoint')"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class RunCliEndpointTests(unittest.TestCase):
    def test_run_base_url_loopback(self):
        server = HTTPServer(("127.0.0.1", 0), _ModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        tmp = Path(tempfile.mkdtemp())
        code, out, _err = run_cli(native_cli.cmd_run, [
            "--instruction", "do it",
            "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
            "--model", "ui-tars-1.5-7b", "--receipts", str(tmp / "r.jsonl"), "--json",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["final_text"], "from endpoint")


if __name__ == "__main__":
    unittest.main()
