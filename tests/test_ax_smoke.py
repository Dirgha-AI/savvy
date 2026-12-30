"""AX smoke script tests: offline parse, malformed dumps, JXA script, live gating.

No network and no macOS: every dump is a plain dict, `osascript` is never
executed (subprocess.run is mocked where live mode is exercised under a mocked
Darwin platform), and the shell script / workflow are checked as text only.
"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "src", ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import ax_smoke  # noqa: E402
from savvy.drivers.ax import parse_ax_dump, to_elements  # noqa: E402

# Same shape as tests/test_drivers_ax.py AX_DUMP: 6 nodes, 5 with geometry,
# 1 dropped (AXImage "Icon" has no AXPosition/AXSize/frame).
FIXTURE = {
    "app": "TextEdit",
    "window": "Untitled",
    "AXRole": "AXApplication",
    "AXTitle": "TextEdit",
    "AXEnabled": True,
    "AXPosition": {"x": 0, "y": 0},
    "AXSize": {"width": 800, "height": 600},
    "AXChildren": [
        {"AXRole": "AXWindow", "AXTitle": "Untitled", "AXEnabled": True,
         "AXPosition": {"x": 100, "y": 60},
         "AXSize": {"width": 800, "height": 600},
         "AXChildren": [
             {"AXRole": "AXButton", "AXTitle": "Open", "AXEnabled": True,
              "frame": {"x": 110, "y": 100, "width": 80, "height": 24}},
             {"AXRole": "AXTextArea", "AXTitle": "", "AXValue": "Hello from AX fixture",
              "AXPosition": {"x": 120, "y": 130},
              "AXSize": {"width": 400, "height": 200}},
             {"AXRole": "AXImage", "AXTitle": "Icon"},  # no geometry at all
         ]},
    ],
}


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ax_smoke.main(argv)
    return code, out.getvalue(), err.getvalue()


def completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=["osascript"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class OfflineCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, text):
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_dump_file_prints_summary_reasons_and_limited_elements(self):
        path = self.write("dump.json", json.dumps(FIXTURE))
        code, out, err = run_main(["--dump-file", str(path), "--limit", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("app: TextEdit", out)
        self.assertIn("window: Untitled", out)
        self.assertIn("nodes: 5", out)
        self.assertIn("elements: 4", out)
        self.assertIn("reasons: 1", out)
        self.assertIn("missing geometry", out)
        self.assertIn("AXImage('Icon')", out)
        element_lines = [line for line in out.splitlines()
                         if line.startswith("#")]
        self.assertEqual(len(element_lines), 2)
        self.assertTrue(element_lines[0].startswith("#1 AXApplication 'TextEdit'"))
        self.assertTrue(element_lines[1].startswith("#2 AXWindow 'Untitled'"))

    def test_dump_file_limit_zero_prints_no_element_lines(self):
        path = self.write("dump.json", json.dumps(FIXTURE))
        code, out, _ = run_main(["--dump-file", str(path), "--limit", "0"])
        self.assertEqual(code, 0)
        self.assertEqual([line for line in out.splitlines()
                          if line.startswith("#")], [])

    def test_malformed_json_returns_1(self):
        path = self.write("bad.json", "{not json")
        code, out, err = run_main(["--dump-file", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("cannot read dump", err)
        self.assertEqual(out, "")

    def test_missing_file_returns_1(self):
        code, out, err = run_main(
            ["--dump-file", str(Path(self.tmp.name) / "absent.json")])
        self.assertEqual(code, 1)
        self.assertIn("cannot read dump", err)
        self.assertEqual(out, "")

    def test_non_object_json_is_rejected_by_driver_and_returns_1(self):
        path = self.write("list.json", "[]")
        code, out, err = run_main(["--dump-file", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("malformed AX dump", err)
        self.assertIn("JSON object", err)
        self.assertEqual(out, "")

    def test_malformed_tree_returns_1(self):
        bad = {"AXRole": "AXWindow", "AXChildren": "not-a-list"}
        path = self.write("bad-tree.json", json.dumps(bad))
        code, out, err = run_main(["--dump-file", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("malformed AX dump", err)
        self.assertIn("AXChildren", err)
        self.assertEqual(out, "")

    def test_one_mode_is_required(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ax_smoke.main([])

    def test_fixture_driver_counts_match_report(self):
        snapshot = parse_ax_dump(FIXTURE)
        self.assertEqual((snapshot.app, snapshot.window),
                         ("TextEdit", "Untitled"))
        self.assertEqual(ax_smoke.count_nodes(snapshot.root), 5)
        self.assertEqual(len(to_elements(snapshot)), 4)


class PrintScriptTests(unittest.TestCase):
    def test_print_script_prints_jxa_without_running_osascript(self):
        with mock.patch.object(ax_smoke.subprocess, "run",
                               side_effect=AssertionError("osascript ran")):
            code, out, err = run_main(["--print-script"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("System Events", out)
        self.assertIn("function run(argv)", out)
        self.assertIn("applicationProcesses", out)
        self.assertIn("AXRole", out)
        self.assertIn("AXChildren", out)

    def test_print_script_works_together_with_live_flag(self):
        with mock.patch.object(ax_smoke.subprocess, "run",
                               side_effect=AssertionError("osascript ran")):
            code, out, _ = run_main(
                ["--live", "--app", "TextEdit", "--print-script"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), ax_smoke._build_script().strip())

    def test_build_script_contains_no_user_values_or_spliced_source(self):
        script = ax_smoke._build_script()
        self.assertEqual(script, ax_smoke.JXA_SCRIPT)
        self.assertNotIn("TextEdit", script)
        for template in ("{app}", "{depth}", "{max_nodes}", "%s", "${"):
            self.assertNotIn(template, script)
        self.assertIn("args[0]", script)
        self.assertIn("args[1]", script)
        self.assertIn("args[2]", script)
        # JS source plausibility: balanced braces/parens, run() defined once.
        self.assertEqual(script.count("{"), script.count("}"))
        self.assertEqual(script.count("("), script.count(")"))
        self.assertEqual(script.count("function run(argv)"), 1)
        self.assertIn("JSON.stringify", script)

    def test_print_script_ignores_hostile_app_value(self):
        hostile = 'Bad"Name\'); throw new Error("pwn"); //'
        with mock.patch.object(ax_smoke.subprocess, "run",
                               side_effect=AssertionError("osascript ran")):
            code, out, _ = run_main(
                ["--live", "--app", hostile, "--print-script"])
        self.assertEqual(code, 0)
        self.assertNotIn("pwn", out)
        self.assertEqual(out.strip(), ax_smoke.JXA_SCRIPT.strip())

    def test_live_argv_is_a_list_and_keeps_user_values_out_of_source(self):
        hostile = 'App "quoted" $(rm -rf /) ; echo'
        argv = ax_smoke.live_argv(hostile, depth=5, max_nodes=40)
        self.assertIsInstance(argv, list)
        self.assertTrue(all(isinstance(part, str) for part in argv))
        self.assertEqual(argv[:4], ["osascript", "-l", "JavaScript", "-e"])
        self.assertEqual(argv[4], ax_smoke.JXA_SCRIPT)
        self.assertEqual(argv[5:], ["--", hostile, "5", "40"])
        self.assertNotIn(hostile, argv[4])


class LiveModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_live_off_macos_returns_2_with_clear_message(self):
        with mock.patch.object(ax_smoke.platform, "system", return_value="Windows"), \
                mock.patch.object(ax_smoke.subprocess, "run",
                                  side_effect=AssertionError("osascript ran")):
            code, out, err = run_main(["--live", "--app", "TextEdit"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("live AX requires macOS", err)
        self.assertIn("Windows", err)

    def test_live_off_macos_linux_also_returns_2(self):
        with mock.patch.object(ax_smoke.platform, "system", return_value="Linux"), \
                mock.patch.object(ax_smoke.subprocess, "run",
                                  side_effect=AssertionError("osascript ran")):
            code, _, err = run_main(["--live"])
        self.assertEqual(code, 2)
        self.assertIn("live AX requires macOS", err)

    def test_live_darwin_runs_osascript_parses_and_saves(self):
        save = Path(self.tmp.name) / "out" / "ax-dump.json"
        fake = completed(stdout=json.dumps(FIXTURE) + "\n")
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run",
                                  return_value=fake) as run:
            code, out, err = run_main(
                ["--live", "--app", "TextEdit", "--save", str(save),
                 "--limit", "3", "--depth", "5", "--max-nodes", "40"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv, ax_smoke.live_argv("TextEdit", 5, 40))
        self.assertIsInstance(argv, list)
        kwargs = run.call_args.kwargs
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs.get("timeout"), ax_smoke.LIVE_TIMEOUT_SECONDS)
        self.assertEqual(kwargs.get("capture_output"), True)
        self.assertIn("app: TextEdit", out)
        self.assertIn("saved", out)
        self.assertTrue(save.is_file())
        self.assertEqual(json.loads(save.read_text(encoding="utf-8")), FIXTURE)

    def test_live_darwin_returns_1_when_no_elements_parsed(self):
        empty = {"app": "TextEdit", "window": "TextEdit",
                 "AXRole": "AXApplication", "AXTitle": "TextEdit",
                 "AXChildren": []}
        fake = completed(stdout=json.dumps(empty))
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run", return_value=fake):
            code, out, err = run_main(["--live", "--app", "TextEdit"])
        self.assertEqual(code, 1)
        self.assertIn("app: TextEdit", out)
        self.assertIn("elements: 0", out)
        self.assertIn("no elements", err)

    def test_live_osascript_nonzero_exit_returns_1(self):
        fake = completed(stderr="execution error: Not authorized to send Apple events\n",
                         returncode=1)
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run", return_value=fake):
            code, out, err = run_main(["--live"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("live AX walk failed", err)
        self.assertIn("Not authorized", err)

    def test_live_osascript_timeout_returns_1(self):
        expired = subprocess.TimeoutExpired(cmd=["osascript"], timeout=90)
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run", side_effect=expired):
            code, _, err = run_main(["--live", "--app", "TextEdit"])
        self.assertEqual(code, 1)
        self.assertIn("timed out", err)

    def test_live_osascript_missing_returns_1(self):
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run",
                                  side_effect=FileNotFoundError("osascript")):
            code, _, err = run_main(["--live"])
        self.assertEqual(code, 1)
        self.assertIn("osascript not found", err)

    def test_live_non_json_output_returns_1(self):
        fake = completed(stdout="not json at all")
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run", return_value=fake):
            code, _, err = run_main(["--live"])
        self.assertEqual(code, 1)
        self.assertIn("not JSON", err)

    def test_live_malformed_dump_returns_1(self):
        bad = {"AXRole": "AXWindow", "AXChildren": "nope"}
        fake = completed(stdout=json.dumps(bad))
        with mock.patch.object(ax_smoke.platform, "system", return_value="Darwin"), \
                mock.patch.object(ax_smoke.subprocess, "run", return_value=fake):
            code, _, err = run_main(["--live"])
        self.assertEqual(code, 1)
        self.assertIn("malformed AX dump", err)


class AcceptanceFileTests(unittest.TestCase):
    def setUp(self):
        self.script = (ROOT / "scripts" / "macos_ax_acceptance.sh").read_text(
            encoding="utf-8")
        self.workflow = (
            ROOT / ".github" / "workflows" / "acceptance-macos.yml").read_text(
            encoding="utf-8")

    def test_shell_script_has_strict_mode_and_fixture(self):
        self.assertIn("set -euo pipefail", self.script)
        self.assertIn('make new document with properties {text:"Hello from AX fixture"}',
                      self.script)
        self.assertIn('tell application "TextEdit" to activate', self.script)
        self.assertIn("Hello from AX fixture", self.script)
        self.assertIn("PASS: live AX dump", self.script)
        self.assertIn("FAIL:", self.script)

    def test_shell_script_runs_live_smoke_and_cleans_up(self):
        self.assertIn("scripts/ax_smoke.py\" --live --app TextEdit", self.script)
        self.assertIn('--depth "${SAVVY_AX_DEPTH:-4}"', self.script)
        self.assertIn('--max-nodes "${SAVVY_AX_NODES:-200}"', self.script)
        self.assertIn('--save "$OUT_DIR/ax-dump.json"', self.script)
        self.assertIn("--limit 20", self.script)
        self.assertIn('tell application "TextEdit" to quit saving no',
                      self.script)
        self.assertIn("trap cleanup EXIT", self.script)
        self.assertIn("parse_ax_dump", self.script)
        self.assertIn("to_elements", self.script)
        self.assertIn("SystemExit(1)", self.script)

    def test_shell_script_is_parseable_bash_syntax_if_bash_available(self):
        bash = None
        for candidate in (Path("C:/Program Files/Git/bin/bash.exe"),
                          Path("C:/Program Files/Git/usr/bin/bash.exe")):
            if candidate.is_file():
                bash = str(candidate)
                break
        if bash is None:
            self.skipTest("bash not available on this host")
        proc = subprocess.run([bash, "-n", str(ROOT / "scripts" / "macos_ax_acceptance.sh")],
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_workflow_defines_macos_acceptance_job(self):
        self.assertIn("name: Savvy acceptance (macOS AX)", self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("branches: [main]", self.workflow)
        self.assertIn("runs-on: ${{ inputs.runner || 'macos-15-intel' }}",
                      self.workflow)
        self.assertIn("default: 'macos-15-intel'", self.workflow)
        self.assertIn("type: choice", self.workflow)
        self.assertIn("- macos-15\n", self.workflow)
        self.assertIn("timeout-minutes: 15", self.workflow)
        self.assertIn("actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4", self.workflow)
        self.assertIn('python3 -m savvy.live_gate --live --out "$RUNNER_TEMP/gate-out"',
                      self.workflow)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4", self.workflow)
        self.assertIn("if: always()", self.workflow)
        self.assertIn("setup-a11y", self.workflow)


if __name__ == "__main__":
    unittest.main()
