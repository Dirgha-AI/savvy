"""GTK fixture offline checks (no display, no gi needed).

On this Windows host gi is absent; the fixture must fail soft with exit code 2
and a clear message rather than crashing. The import is blocked explicitly via
sys.modules so the test never depends on the package being uninstalled.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import gtk_fixture  # noqa: E402


class GtkFixtureTests(unittest.TestCase):
    def test_constants_are_the_accessible_names_checked_by_acceptance(self):
        self.assertEqual(gtk_fixture.WINDOW_TITLE, "AT-SPI Acceptance Fixture")
        self.assertEqual(gtk_fixture.LABEL_TEXT, "Hello from AT-SPI")
        self.assertEqual(gtk_fixture.BUTTON_TEXT, "Press Me")
        self.assertEqual(gtk_fixture.CHECK_TEXT, "A checkbox")

    def test_missing_gi_returns_two_with_message(self):
        import io
        from contextlib import redirect_stderr

        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"gi": None}), redirect_stderr(buf):
            self.assertEqual(gtk_fixture.main(["--seconds", "0"]), 2)
        self.assertIn("gtk fixture unavailable", buf.getvalue())

    def test_missing_gtk_version_returns_two(self):
        import io
        from contextlib import redirect_stderr

        class FakeGi:
            @staticmethod
            def require_version(name, version):
                raise ValueError("Namespace Gtk not available")

        buf = io.StringIO()
        fake = type("m", (), {"require_version": FakeGi.require_version})
        with mock.patch.dict(sys.modules, {"gi": fake}), redirect_stderr(buf):
            self.assertEqual(gtk_fixture.main(["--seconds", "0"]), 2)
        self.assertIn("gtk fixture unavailable", buf.getvalue())

    def test_help_exits_zero_before_importing_gi(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"gi": None}), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                gtk_fixture.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("AT-SPI smoke", buf.getvalue())

    def test_acceptance_script_checks_expected_controls(self):
        script = (ROOT / "scripts" / "linux_atspi_acceptance.sh").read_text(encoding="utf-8")
        for needle in (
            "dbus-run-session",
            "Xvfb",
            "at-spi-bus-launcher",
            "gtk_fixture.py",
            "atspi_smoke.py",
            "--live --save",
            "AT-SPI Acceptance Fixture",
            "PASS: live AT-SPI dump",
        ):
            self.assertIn(needle, script)


if __name__ == "__main__":
    unittest.main()
