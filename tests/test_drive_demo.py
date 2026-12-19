"""drive_demo tests: no real input, no Notepad, no PowerShell.

A fake executor records what the Actuator dispatches; the marker builder and
the read-back verifier are pure functions; the dry-run wiring proves nothing
is sent. The UIA executor is exercised with an injected ``type_fn`` so no
window is ever touched.
"""
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import drive_demo  # noqa: E402
from savvy.actuator import Actuator  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.identity_gate import (  # noqa: E402
    ElementKey, FreshEvidence, IdentityGate, TargetContext, WindowIdentity,
)
from savvy.locate import Element  # noqa: E402
from savvy.readback import (  # noqa: E402
    ReadBackSnapshot, WriteReadBack,
)
from savvy.receipts import ReceiptLog  # noqa: E402

MARKER = "savvy drive test 20261218-143001"


class FakeExecutor:
    """Records dispatched commands; never touches a device."""

    def __init__(self):
        self.calls = []

    def run(self, command):
        self.calls.append(command)
        return "ok"


class MarkerTests(unittest.TestCase):
    def test_marker_is_prefixed_and_timestamped(self):
        marker = drive_demo.build_marker(datetime(2026, 12, 18, 14, 30, 1))
        self.assertEqual(marker, MARKER)

    def test_default_marker_carries_the_prefix(self):
        self.assertTrue(drive_demo.build_marker().startswith(drive_demo.MARKER_PREFIX))


class VerifyTests(unittest.TestCase):
    def test_matching_text_is_accepted(self):
        ok, why = drive_demo.verify_marker(f"line one\r\n{MARKER}\r\n", MARKER)
        self.assertTrue(ok, why)

    def test_non_matching_text_is_rejected(self):
        ok, why = drive_demo.verify_marker("something else entirely", MARKER)
        self.assertFalse(ok)
        self.assertIn("not found", why)

    def test_empty_marker_is_rejected(self):
        ok, why = drive_demo.verify_marker("anything", "   ")
        self.assertFalse(ok)
        self.assertIn("empty marker", why)

    def test_none_observed_is_rejected(self):
        ok, _ = drive_demo.verify_marker(None, MARKER)
        self.assertFalse(ok)


class CommandTests(unittest.TestCase):
    def test_actuator_type_command_round_trips_to_text(self):
        self.assertEqual(
            drive_demo.typed_text_from_command(f"input text '{MARKER}'"), MARKER)

    def test_single_quote_is_unescaped(self):
        self.assertEqual(
            drive_demo.typed_text_from_command("input text 'it'\\''s'"), "it's")

    def test_non_type_command_is_refused(self):
        with self.assertRaises(ValueError):
            drive_demo.typed_text_from_command("input tap 10 20")


class DriveWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.receipts = ReceiptLog(Path(self._tmp.name) / "receipts.jsonl")
        self.executor = FakeExecutor()

    def actuator(self, mode):
        return Actuator(self.receipts, mode=mode, executor=self.executor)

    def _live_plugs(self):
        window = WindowIdentity(app_id="notepad", pid=1234,
                                window_id="win-1", origin="desktop")
        el = Element(ref=2, source="uia", role="Document", name="Text Editor",
                     bounds=(0, 0, 800, 600), enabled=True, score=1.0,
                     stable_id="notepad-doc", value="")

        class Provider:
            def snapshot(self, *, timeout_ms=500):
                return FreshEvidence(
                    window=window, elements=(el,), frame_sha256="f2",
                    observation_seq=2, captured_at_ms=1050)

        class Probe:
            def __init__(self):
                self.calls = 0

            def capture(self, action, element):
                self.calls += 1
                return ReadBackSnapshot(
                    window_key="win-1",
                    frame_sha256="f1" if self.calls == 1 else "f2",
                    target_present=True, target_enabled=True,
                    target_value="" if self.calls == 1 else action.text,
                    captured_at_ms=1000 + self.calls)

        class Clock:
            def now_ms(self):
                return 0

        class Sleeper:
            def sleep_ms(self, ms):
                pass

        probe = Probe()
        readback = WriteReadBack(probe, clock=Clock(), sleeper=Sleeper())
        gate = IdentityGate(Provider())
        planned = TargetContext(
            window=window,
            element=ElementKey(role=el.role, name=el.name,
                               stable_id=el.stable_id, bounds=el.bounds,
                               source=el.source),
            frame_sha256="f1", observation_seq=1, captured_at_ms=1000)
        actuator = Actuator(
            self.receipts, mode=ActuationMode.DRIVE, executor=self.executor,
            identity_gate=gate, readback=readback)
        return actuator, planned

    def test_drive_mode_dispatches_the_marker_once(self):
        actuator, planned = self._live_plugs()
        outcome = drive_demo.send_marker(actuator, MARKER,
                                         planned_context=planned)
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(self.executor.calls, [f"input text '{MARKER}'"])

    def test_dry_run_performs_no_calls(self):
        outcome = drive_demo.send_marker(self.actuator(ActuationMode.DRY_RUN), MARKER)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(self.executor.calls, [])

    def test_blocked_action_never_reaches_the_executor(self):
        outcome = drive_demo.send_marker(self.actuator(ActuationMode.DRIVE), "rm -rf /")
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.executor.calls, [])

    def test_uia_executor_parses_and_types_the_rendered_text(self):
        typed = []
        executor = drive_demo.UiaExecutor(
            pid=1234, type_fn=lambda pid, text: typed.append((pid, text)) or "OK")
        result = executor.run(f"input text '{MARKER}'")
        self.assertEqual(result, "OK")
        self.assertEqual(typed, [(1234, MARKER)])
        self.assertEqual(executor.commands, [f"input text '{MARKER}'"])

    def test_uia_executor_refuses_a_foreign_command(self):
        typed = []
        executor = drive_demo.UiaExecutor(
            pid=1234, type_fn=lambda pid, text: typed.append(text) or "OK")
        with self.assertRaises(ValueError):
            executor.run("input keyevent 4")
        self.assertEqual(typed, [])


class ParseHelpersTests(unittest.TestCase):
    def test_last_json_line_tolerates_a_banner(self):
        out = 'WARNING: something\n{"window": "Untitled - Notepad", "text": "hi"}\n'
        self.assertEqual(drive_demo._last_json_line(out),
                         '{"window": "Untitled - Notepad", "text": "hi"}')

    def test_last_json_line_returns_none_without_json(self):
        self.assertIsNone(drive_demo._last_json_line("ERROR no window"))

    def test_notepad_elements_filters_unrelated_rows(self):
        tree = [
            {"ref": 1, "role": "Window", "name": "Untitled - Notepad"},
            {"ref": 2, "role": "Document", "name": "Text Editor"},
            {"ref": 3, "role": "Button", "name": "Save"},
        ]
        self.assertEqual([el["ref"] for el in drive_demo.notepad_elements(tree)], [1, 2])


if __name__ == "__main__":
    unittest.main()
