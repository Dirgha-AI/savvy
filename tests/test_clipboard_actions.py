"""Clipboard and notification action tests: gate, redaction, dry-run, OS commands."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.clipboard_actions import (  # noqa: E402
    EXECUTED, NEEDS_APPROVAL, PLANNED, REFUSED, BackendUnavailable,
    ClipboardActionError, ClipboardActionSession, ClipboardBackend, LiveRequiredError,
    OsClipboardBackend,
)
from savvy.clipboard_cli import main as clipboard_main  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeBackend(ClipboardBackend):
    def __init__(self, *, text: str = "hello", fail: bool = False):
        self.text, self.fail, self.calls = text, fail, []

    def read_text(self) -> str:
        self.calls.append(("read",))
        if self.fail:
            raise RuntimeError("backend exploded")
        return self.text

    def write_text(self, text: str) -> None:
        self.calls.append(("write", text))
        if self.fail:
            raise RuntimeError("backend exploded")
        self.text = text

    def notify(self, title: str, body: str, urgency: str = "normal") -> None:
        self.calls.append(("notify", title, body, urgency))
        if self.fail:
            raise RuntimeError("backend exploded")


def _proc(argv, code=0, out="", err=""):
    return subprocess.CompletedProcess(argv, code, stdout=out, stderr=err)


class DryRunTests(unittest.TestCase):
    def test_no_backend_is_planned_for_all_three(self):
        session = ClipboardActionSession()
        self.assertEqual(session.read_text().status, PLANNED)
        write = session.write_text("hello world")
        self.assertEqual((write.status, write.reason_code), (PLANNED, "dry_run"))
        note = session.notify("Build finished", "all green")
        self.assertEqual((note.status, note.reason_code), (PLANNED, "dry_run"))
        with self.assertRaises(ClipboardActionError):
            ClipboardActionSession(backend=object())


class ReadRedactionTests(unittest.TestCase):
    def test_read_redacts_and_receipts_hash_only(self):
        raw = "mail ada@example.com card 4111 1111 1111 1111 done"
        backend = FakeBackend(text=raw)
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "receipts.jsonl"
            session = ClipboardActionSession(backend=backend, receipts=ReceiptLog(log_path))
            result = session.read_text()
            self.assertEqual((result.status, result.reason_code), (EXECUTED, "ok"))
            self.assertTrue(result.verified)
            self.assertNotIn("ada@example.com", result.text)
            self.assertNotIn("4111 1111 1111 1111", result.text)
            self.assertIn("[EMAIL]", result.text)
            self.assertGreaterEqual(result.redactions, 2)
            self.assertEqual((result.text_len, len(result.text_sha256)),
                             (len(result.text), 64))
            self.assertNotEqual(result.text_sha256,
                                hashlib.sha256(raw.encode()).hexdigest())
            text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("ada@example.com", text)
            self.assertNotIn("4111", text)
            record = json.loads(text.splitlines()[0])
            self.assertEqual(record["kind"], "clipboard.action")
            self.assertEqual(record["payload"]["action_kind"], "read")
            self.assertEqual(record["payload"]["text_len"], len(result.text))
            self.assertTrue(verify(log_path)[0])

    def test_known_secret_value_is_scrubbed(self):
        session = ClipboardActionSession(backend=FakeBackend(text="token is hunter2"),
                                         secrets=["hunter2"])
        result = session.read_text()
        self.assertNotIn("hunter2", result.text)
        self.assertIn("[SECRET]", result.text)

    def test_read_backend_failure_refused(self):
        session = ClipboardActionSession(backend=FakeBackend(fail=True))
        result = session.read_text()
        self.assertEqual((result.status, result.reason_code), (REFUSED, "backend_error"))
        self.assertEqual(session.write_text("x").status, REFUSED)


class WriteGateTests(unittest.TestCase):
    def test_write_executes_allowed_text(self):
        backend = FakeBackend()
        result = ClipboardActionSession(backend=backend).write_text("hello clipboard")
        self.assertEqual((result.status, result.verified), (EXECUTED, True))
        self.assertEqual(backend.calls, [("write", "hello clipboard")])
        self.assertEqual((result.text, result.text_len), ("", len("hello clipboard")))

    def test_credential_text_blocked_without_dispatch(self):
        backend = FakeBackend()
        result = ClipboardActionSession(backend=backend).write_text("password=hunter2")
        self.assertEqual((result.status, result.reason_code), (REFUSED, "gate_blocked"))
        self.assertEqual(backend.calls, [])

    def test_confirm_needs_approval_then_executes(self):
        backend = FakeBackend()
        session = ClipboardActionSession(backend=backend)
        blocked = session.write_text("delete the report")
        self.assertEqual((blocked.status, blocked.reason_code), (NEEDS_APPROVAL, "approval_required"))
        self.assertEqual(backend.calls, [])
        ok = session.write_text("delete the report", approval_id="approval-1")
        self.assertEqual(ok.status, EXECUTED)
        self.assertEqual(backend.calls, [("write", "delete the report")])

    def test_empty_and_oversized_text_rejected(self):
        session = ClipboardActionSession()
        for bad in ("", "x" * 100_001, 123):
            with self.assertRaises(ClipboardActionError):
                session.write_text(bad)  # type: ignore[arg-type]


class NotifyTests(unittest.TestCase):
    def test_notify_executes_and_sanitizes(self):
        backend = FakeBackend()
        result = ClipboardActionSession(backend=backend).notify(
            "Done", "step\x00 2 ready", urgency="critical")
        self.assertEqual((result.status, result.kind), (EXECUTED, "notify"))
        self.assertEqual(backend.calls, [("notify", "Done", "step 2 ready", "critical")])

    def test_notify_redacts_sensitive_fields(self):
        backend = FakeBackend()
        result = ClipboardActionSession(backend=backend, secrets=["hunter2"]).notify(
            "Login", "token is hunter2, mail ada@example.com")
        self.assertEqual(result.status, EXECUTED)
        title, body = backend.calls[0][1], backend.calls[0][2]
        self.assertEqual((title, "hunter2" in body, "ada@example.com" in body),
                         ("Login", False, False))

    def test_notify_validation_and_dry_run(self):
        session = ClipboardActionSession()
        for bad in (("   ", ""), ("Title", "y" * 513), ("Title", 42)):
            with self.assertRaises(ClipboardActionError):
                session.notify(*bad)  # type: ignore[arg-type]
        with self.assertRaises(ClipboardActionError):
            session.notify("Title", urgency="urgent")
        self.assertEqual(session.notify("Title", "Body").status, PLANNED)


class OsBackendTests(unittest.TestCase):
    def test_live_disabled_and_unsupported_platform_fail_closed(self):
        with self.assertRaises(LiveRequiredError):
            OsClipboardBackend(platform="linux", env={}).read_text()
        backend = OsClipboardBackend(platform="plan9", env={"SAVVY_LIVE": "1"},
                                     runner=lambda argv, stdin_text=None: _proc(argv))
        with self.assertRaises(BackendUnavailable):
            backend.read_text()

    def test_linux_commands(self):
        seen = []

        def runner(argv, stdin_text=None):
            seen.append((list(argv), stdin_text))
            return _proc(argv, out="from clip" if "-o" in argv else "")

        backend = OsClipboardBackend(platform="linux", runner=runner, env={"SAVVY_LIVE": "1"})
        backend._tools = lambda name: (
            f"/usr/bin/{name}" if name in ("xclip", "notify-send") else None)
        self.assertEqual(backend.read_text(), "from clip")
        backend.write_text("on clip")
        backend.notify("Title", "Body", "normal")
        self.assertEqual(seen[0][0], ["/usr/bin/xclip", "-selection", "clipboard", "-o"])
        self.assertEqual(seen[1], (["/usr/bin/xclip", "-selection", "clipboard"], "on clip"))
        self.assertEqual(seen[2][0],
                         ["/usr/bin/notify-send", "-u", "normal", "--", "Title", "Body"])
        backend._tools = lambda name: f"/usr/bin/{name}" if name == "xclip" else None
        with self.assertRaises(BackendUnavailable):
            backend.notify("Title", "Body")

    def test_macos_and_windows_commands(self):
        for platform, read_out in (("darwin", "mac clip"), ("win32", "win clip")):
            seen = []

            def runner(argv, stdin_text=None):
                seen.append((list(argv), stdin_text))
                return _proc(argv, out=read_out)

            backend = OsClipboardBackend(platform=platform, runner=runner,
                                         env={"SAVVY_LIVE": "1"})
            self.assertEqual(backend.read_text(), read_out)
            backend.write_text("to clip")
            backend.notify("O'Brien", "line1\nline2")
            self.assertEqual(len(seen), 3)
            self.assertEqual(seen[1][1], "to clip")
            if platform == "darwin":
                self.assertEqual(seen[0][0], ["pbpaste"])
                self.assertEqual(seen[1][0], ["pbcopy"])
                self.assertEqual(seen[2][0][:2], ["osascript", "-e"])
            else:
                self.assertEqual(seen[0][0][0], "powershell")
                self.assertIn("Get-Clipboard", seen[0][0][-1])
                self.assertIn("Set-Clipboard", seen[1][0][-1])
                self.assertIn("O''Brien", seen[2][0][-1])

    def test_nonzero_exit_and_missing_tool_refused(self):
        backend = OsClipboardBackend(
            platform="macos", env={"SAVVY_LIVE": "1"},
            runner=lambda argv, stdin_text=None: _proc(argv, code=1, err="no display"))
        result = ClipboardActionSession(backend=backend).read_text()
        self.assertEqual((result.status, result.reason_code), (REFUSED, "backend_unavailable"))

        def missing(argv, stdin_text=None):
            raise FileNotFoundError(argv[0])

        with self.assertRaises(BackendUnavailable):
            OsClipboardBackend(platform="macos", runner=missing,
                               env={"SAVVY_LIVE": "1"}).read_text()


class CliTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = clipboard_main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_read_dry_run_json(self):
        code, out, _ = self._run(["read", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual((payload["status"], payload["kind"]), (PLANNED, "read"))

    def test_write_planned_with_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = str(Path(tmp) / "receipts.jsonl")
            code, out, _ = self._run(["write", "--text", "hello", "--receipts", log_path])
            self.assertEqual(code, 0)
            self.assertIn("planned", out)
            self.assertTrue(verify(log_path)[0])
            self.assertNotIn("hello", Path(log_path).read_text(encoding="utf-8"))

    def test_gate_outcomes_and_exit_codes(self):
        code, out, _ = self._run(["write", "--text", "password=hunter2"])
        self.assertEqual(code, 1)
        self.assertIn("refused", out)
        code, out, _ = self._run(["write", "--text", "delete the report"])
        self.assertEqual(code, 2)
        self.assertIn("needs_approval", out)

    def test_notify_planned_and_invalid(self):
        code, out, _ = self._run(["notify", "--title", "Hi", "--body", "there"])
        self.assertEqual((code, "notify: planned" in out), (0, True))
        code, _, err = self._run(["notify", "--title", "   "])
        self.assertEqual(code, 2)
        self.assertIn("clipboard_action_invalid", err)


if __name__ == "__main__":
    unittest.main()
