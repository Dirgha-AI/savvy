"""Windows UIA/browser acceptance: smoke CLI, fixture files and workflow.

No real Windows automation: the live paths are mocked or skipped off Windows.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import uia_smoke  # noqa: E402
import windows_browser_acceptance as browser_acc  # noqa: E402
import windows_uia_acceptance as uia_acc  # noqa: E402
from savvy.drivers import uia  # noqa: E402

DUMP = [
    {"ref": 1, "role": "Window", "name": "Savvy UIA Acceptance Fixture",
     "bounds": [10, 10, 440, 260], "enabled": True, "offscreen": False},
    {"ref": 2, "role": "Pane", "name": "Press Me",
     "bounds": [26, 106, 120, 30], "enabled": True, "offscreen": False},
]


class UiaSmokeTests(unittest.TestCase):
    def _dump(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dump.json"
            path.write_text(text, encoding="utf-8")
            return uia_smoke.main(["--dump-file", str(path), "--limit", "5"])

    def test_offline_dump_file_reports_elements(self):
        self.assertEqual(self._dump(json.dumps(DUMP)), 0)

    def test_banner_prefixed_dump_still_parses(self):
        self.assertEqual(self._dump("Windows PowerShell\n" + json.dumps(DUMP)), 0)

    def test_missing_dump_file_returns_1(self):
        self.assertEqual(uia_smoke.main(["--dump-file", "/nonexistent/d.json"]), 1)

    def test_malformed_dump_file_returns_1(self):
        self.assertEqual(self._dump("not json at all"), 1)

    def test_live_off_windows_returns_2(self):
        with mock.patch.object(uia_smoke.platform, "system", return_value="Linux"):
            self.assertEqual(uia_smoke.main(["--live"]), 2)

    def test_print_script_and_report(self):
        self.assertEqual(uia_smoke.main(["--print-script"]), 0)
        report = uia_smoke.format_report(uia.parse_dump(json.dumps(DUMP)), 5)
        self.assertIn("elements: 2", report)
        self.assertIn("Press Me", report)


class DriverDumpTextTests(unittest.TestCase):
    def test_dump_text_is_empty_off_windows(self):
        with mock.patch.object(uia.platform, "system", return_value="Linux"):
            self.assertEqual(uia.dump_text(), "")

    def test_dump_text_fails_closed_on_nonzero_exit(self):
        failed = mock.Mock(returncode=1, stdout="[]")
        with mock.patch.object(uia.platform, "system", return_value="Windows"), \
                mock.patch.object(uia.subprocess, "run", return_value=failed):
            self.assertEqual(uia.dump_text(), "")

    def test_dump_text_returns_windows_stdout(self):
        ok = mock.Mock(returncode=0, stdout=json.dumps(DUMP))
        with mock.patch.object(uia.platform, "system", return_value="Windows"), \
                mock.patch.object(uia.subprocess, "run", return_value=ok):
            self.assertEqual(len(uia.dump_tree()), 2)


class UiaAcceptanceTests(unittest.TestCase):
    def test_full_expected_controls(self):
        elements = uia.parse_dump(json.dumps([
            {"role": "Window", "name": "Savvy UIA Acceptance Fixture",
             "bounds": [10, 10, 440, 260]},
            {"role": "Pane", "name": "Hello from Windows UIA",
             "bounds": [26, 26, 120, 17]},
            {"role": "Pane", "name": "Press Me", "bounds": [26, 106, 120, 30]},
            {"role": "Pane", "name": "A checkbox", "bounds": [26, 150, 104, 24]},
            {"role": "Pane", "name": "Press Me", "bounds": [900, 900, 60, 20]},
        ]))
        self.assertEqual(uia_acc._missing(elements), [])

    def test_controls_outside_the_fixture_window_do_not_count(self):
        elements = uia.parse_dump(json.dumps([
            {"role": "Window", "name": "Savvy UIA Acceptance Fixture",
             "bounds": [10, 10, 100, 100]},
            {"role": "Pane", "name": "Press Me", "bounds": [900, 900, 60, 20]},
        ]))
        self.assertEqual(uia_acc._missing(elements),
                         ["Hello from Windows UIA", "Press Me", "A checkbox"])
        self.assertIn("fixture window", uia_acc._click_button([]))

    def test_live_off_windows_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(uia_acc.platform, "system", return_value="Linux"):
            self.assertEqual(uia_acc.main(["--out", tmp]), 2)

    def test_click_uses_button_center(self):
        elements = uia.parse_dump(json.dumps(DUMP))
        seen = {}

        class FakeInput:
            def click(self, x, y, button):
                seen["click"] = (x, y, button)

        import types
        fake_mod = types.ModuleType("savvy.os_input_win")
        fake_mod.load_windows_native = lambda: FakeInput()
        with mock.patch.dict(sys.modules, {"savvy.os_input_win": fake_mod}):
            self.assertEqual(uia_acc._click_button(elements), "")
        self.assertEqual(seen["click"], (86, 121, "left"))


class BrowserAcceptanceTests(unittest.TestCase):
    def test_fixture_html_has_names_the_script_drives(self):
        html = browser_acc.FIXTURE_HTML
        for marker in ('aria-label="Savvy name"', 'aria-label="Press Me"', "clicked:"):
            self.assertIn(marker, html)

    def test_find_matches_role_and_name(self):
        elements = [
            {"ref": 1, "role": "textbox", "name": "Savvy name", "value": ""},
            {"ref": 2, "role": "button", "name": "Press Me", "value": ""},
        ]
        self.assertEqual(browser_acc._find(elements, "savvy name", "textbox")["ref"], 1)
        self.assertEqual(browser_acc._find(elements, "Press Me", "button")["ref"], 2)
        self.assertIsNone(browser_acc._find(elements, "Press Me", "textbox"))

    def test_find_chrome_override_must_exist(self):
        self.assertIsNone(browser_acc.find_chrome("/nonexistent/chrome"))
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "chrome"
            binary.write_text("", encoding="utf-8")
            self.assertEqual(browser_acc.find_chrome(str(binary)), str(binary))


class WindowsAcceptanceFilesTests(unittest.TestCase):
    def setUp(self):
        self.fixture = (ROOT / "scripts" / "windows_uia_fixture.ps1").read_text(
            encoding="utf-8")
        self.workflow = (ROOT / ".github" / "workflows" /
                         "acceptance-windows.yml").read_text(encoding="utf-8")

    def test_fixture_defines_deterministic_controls(self):
        for name in ("Savvy UIA Acceptance Fixture", "Hello from Windows UIA",
                     "Press Me", "A checkbox", "Button clicked"):
            self.assertIn(name, self.fixture)
        self.assertIn("System.Windows.Forms", self.fixture)

    def test_workflow_defines_windows_acceptance_job(self):
        for needle in ("name: Savvy acceptance (Windows UIA + Chrome)",
                       "workflow_dispatch:", "branches: [main]",
                       "runs-on: windows-latest", "timeout-minutes: 15",
                       "python scripts/windows_uia_acceptance.py --out uia-out",
                       "python scripts/windows_browser_acceptance.py --out browser-out",
                       "if: always()"):
            self.assertIn(needle, self.workflow)
        self.assertIn("actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4",
                      self.workflow)


if __name__ == "__main__":
    unittest.main()
