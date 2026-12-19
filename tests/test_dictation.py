"""Dictation tests: injected fakes only, no audio device, no real desktop."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.dictation import (  # noqa: E402
    ClipboardSink,
    DictationConfig,
    DictationMode,
    DictationResult,
    DictationSession,
    DryRunSink,
    UiaTypeSink,
    looks_like_password_field,
    refusal_reason,
)


class FakeClock:
    """Monotonic-ish clock; advances ``step`` on every call."""

    def __init__(self, step: float = 0.0) -> None:
        self.now = 100.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


class FakeCapture:
    def __init__(self, chunks=()) -> None:
        self.chunks = [bytes(c) for c in chunks]
        self.requested: list[int] = []

    def read(self, nbytes: int) -> bytes:
        self.requested.append(nbytes)
        if not self.chunks:
            return b""
        return self.chunks.pop(0)[:nbytes]

    def close(self) -> None:
        pass


class FakeSTT:
    def __init__(self, text: str) -> None:
        self.text = text
        self.audio: list[bytes] = []

    def transcribe_partial(self, audio: bytes) -> str:
        self.audio.append(audio)
        return self.text


class FakeSink:
    def __init__(self, result: str = "fake: wrote") -> None:
        self.result = result
        self.writes: list[str] = []

    def write(self, text: str) -> str:
        self.writes.append(text)
        return self.result


class FakeTransport:
    def __init__(self, focused: dict | None = None, ok: bool = True) -> None:
        self.focused = focused
        self.ok = ok
        self.typed: list[tuple[int, str]] = []

    def focused_element(self) -> dict | None:
        return self.focused

    def type_text(self, ref: int, text: str) -> bool:
        self.typed.append((ref, text))
        return self.ok


class FakeRunner:
    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[tuple[list[str], int, str]] = []

    def run(self, argv: list[str], timeout_s: int, stdin_text: str = "") -> tuple[int, str, str]:
        self.calls.append((list(argv), timeout_s, stdin_text))
        return self.exit_code, self.stdout, self.stderr


def make_session(text="hello world", chunks=(b"abcd", b"efgh"), mode=DictationMode.HOLD,
                 sink=None, max_seconds=60.0, clock=None):
    stt = FakeSTT(text)
    sink = sink if sink is not None else FakeSink()
    session = DictationSession(
        FakeCapture(chunks), stt, sink,
        DictationConfig(mode=mode, max_seconds=max_seconds),
        clock=clock if clock is not None else FakeClock(),
    )
    return session, stt, sink


class HoldToggleTests(unittest.TestCase):
    def test_hold_starts_on_press_and_stops_on_release(self):
        session, _stt, sink = make_session()
        self.assertFalse(session.active)
        self.assertIsNone(session.push_to_talk(True))
        self.assertTrue(session.active)
        result = session.push_to_talk(False)
        self.assertFalse(session.active)
        self.assertIsInstance(result, DictationResult)
        self.assertEqual(result.text, "hello world")
        self.assertEqual(sink.writes, ["hello world"])

    def test_toggle_flips(self):
        session, _stt, sink = make_session(mode=DictationMode.TOGGLE)
        self.assertIsNone(session.toggle())
        self.assertTrue(session.active)
        result = session.toggle()
        self.assertFalse(session.active)
        self.assertEqual(result.text, "hello world")
        self.assertEqual(sink.writes, ["hello world"])

    def test_push_to_talk_is_inert_in_toggle_mode(self):
        session, _stt, _sink = make_session(mode=DictationMode.TOGGLE)
        self.assertIsNone(session.push_to_talk(True))
        self.assertFalse(session.active)

    def test_release_without_press_is_not_recording(self):
        session, _stt, sink = make_session()
        result = session.push_to_talk(False)
        self.assertEqual(result.refused_reason, "not recording")
        self.assertEqual(sink.writes, [])


class BoundAndTranscriptTests(unittest.TestCase):
    def test_max_seconds_caps_capture(self):
        chunks = tuple(b"0123456789" for _ in range(20))
        session, stt, _sink = make_session(chunks=chunks, max_seconds=2.5,
                                          clock=FakeClock(step=1.0))
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        # Two reads fit under 2.5 s; the third elapsed check trips the cap.
        self.assertEqual(stt.audio, [b"0123456789" * 2])
        self.assertEqual(result.seconds, 2.5)
        self.assertTrue(session._capped)

    def test_empty_transcript_never_reaches_the_sink(self):
        session, _stt, sink = make_session(text="   ")
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.text, "")
        self.assertEqual(sink.writes, [])
        self.assertEqual(result.refused_reason, "")

    def test_normal_text_calls_sink_once(self):
        session, _stt, sink = make_session(text="  hello there  ")
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(sink.writes, ["hello there"])
        self.assertEqual(result.sink_result, "fake: wrote")
        self.assertFalse(result.refused)


class ReceiptTests(unittest.TestCase):
    def test_receipt_has_no_audio_and_truncates_long_text(self):
        result = DictationResult(text="x" * 500, seconds=1.23456,
                                 sink_result="dry-run: would type 500 chars")
        receipt = result.to_receipt()
        self.assertEqual(len(receipt["text_preview"]), 200)
        self.assertEqual(receipt["chars"], 500)
        self.assertTrue(receipt["truncated"])
        blob = json.dumps(receipt)
        self.assertNotIn("audio", blob)
        self.assertNotIn("x" * 201, blob)

    def test_short_text_is_not_marked_truncated(self):
        receipt = DictationResult(text="hi").to_receipt()
        self.assertEqual(receipt["text_preview"], "hi")
        self.assertFalse(receipt["truncated"])


class DryRunSinkTests(unittest.TestCase):
    def test_records_and_announces_without_typing(self):
        sink = DryRunSink()
        out = io.StringIO()
        with redirect_stdout(out):
            result = sink.write("hello")
        self.assertEqual(sink.writes, ["hello"])
        self.assertIn("would type: hello", out.getvalue())
        self.assertIn("5", result)


class ClipboardSinkTests(unittest.TestCase):
    def test_copies_through_clip_with_the_text_on_stdin(self):
        runner = FakeRunner(exit_code=0)
        result = ClipboardSink(runner).write("copy me")
        self.assertEqual(runner.calls, [(["clip"], 10, "copy me")])
        self.assertEqual(result, "clipboard: copied 7 chars")

    def test_clip_failure_is_refused(self):
        runner = FakeRunner(exit_code=1, stderr="no clipboard")
        result = ClipboardSink(runner).write("hello")
        self.assertTrue(result.startswith("refused: "))
        self.assertIn("no clipboard", result)

    def test_credential_text_is_never_copied(self):
        runner = FakeRunner()
        result = ClipboardSink(runner).write("my password is hunter2")
        self.assertEqual(refusal_reason(result), "credential text is never typed by an agent")
        self.assertEqual(runner.calls, [])


class UiaTypeSinkTests(unittest.TestCase):
    def test_password_field_is_refused_with_a_named_reason(self):
        transport = FakeTransport({"ref": 1, "role": "Edit", "name": "Password", "enabled": True})
        result = UiaTypeSink(transport).write("hunter2")
        self.assertEqual(result, "refused: focused control is a password/secure field")
        self.assertEqual(transport.typed, [])

    def test_is_password_flag_is_refused(self):
        transport = FakeTransport({"ref": 2, "role": "Edit", "name": "", "is_password": True})
        result = UiaTypeSink(transport).write("hello")
        self.assertTrue(result.startswith("refused: "))
        self.assertEqual(transport.typed, [])

    def test_destructive_text_is_refused(self):
        transport = FakeTransport({"ref": 3, "role": "Edit", "name": "Search", "enabled": True})
        result = UiaTypeSink(transport).write("delete all files")
        self.assertTrue(result.startswith("refused: "))
        self.assertIn("destructive", result)
        self.assertEqual(transport.typed, [])

    def test_credential_text_is_blocked_by_the_gate(self):
        transport = FakeTransport({"ref": 4, "role": "Edit", "name": "Search", "enabled": True})
        result = UiaTypeSink(transport).write("the otp is 123456")
        self.assertEqual(refusal_reason(result), "credential text is never typed by an agent")
        self.assertEqual(transport.typed, [])

    def test_non_editable_focus_is_refused(self):
        transport = FakeTransport({"ref": 5, "role": "Button", "name": "OK", "enabled": True})
        result = UiaTypeSink(transport).write("hello")
        self.assertEqual(result, "refused: focused element is not an editable control (Button)")
        self.assertEqual(transport.typed, [])

    def test_normal_text_is_typed_once(self):
        transport = FakeTransport({"ref": 7, "role": "Edit", "name": "Search", "enabled": True})
        result = UiaTypeSink(transport).write("hello there")
        self.assertEqual(transport.typed, [(7, "hello there")])
        self.assertEqual(result, "uia: typed 11 chars into Edit #7")

    def test_transport_failure_is_refused(self):
        transport = FakeTransport({"ref": 8, "role": "Edit", "name": "Search"}, ok=False)
        result = UiaTypeSink(transport).write("hello")
        self.assertTrue(result.startswith("refused: "))
        self.assertEqual(refusal_reason(result), "uia could not type into the focused element")

    def test_no_focused_element_is_refused(self):
        transport = FakeTransport(None)
        self.assertEqual(UiaTypeSink(transport).write("hello"), "refused: no focused element")
        self.assertEqual(transport.typed, [])

    def test_password_lookalike_matrix(self):
        self.assertTrue(looks_like_password_field({"role": "Edit", "name": "Enter PIN"}))
        self.assertTrue(looks_like_password_field({"role": "PasswordBox", "name": ""}))
        self.assertFalse(looks_like_password_field({"role": "Edit", "name": "Search"}))


if __name__ == "__main__":
    unittest.main()
