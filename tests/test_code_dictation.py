"""Code-dictation tests: fixture corpus, edit commands, latency budget.

No audio device, desktop, network or real clock: capture, STT, sink, clock and
sleep are injected fakes.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.code_dictation import (  # noqa: E402
    CodeDictationConfig,
    CodeDictationResult,
    CodeDictationSession,
    CodeDictationState,
    CodeFormatter,
    EditCommand,
    FormatError,
    PartialEvent,
    TextBuffer,
    apply_identifier_case,
    format_code_dictation,
    parse_edit_command,
)
from savvy.dictation import DictationMode  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "code_dictation_corpus.jsonl"


# -- fakes -------------------------------------------------------------------


class ManualClock:
    """Clock that only moves when a fake capture or test advances it."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TickingCapture:
    """Capture that advances the clock per chunk, like real capture time."""

    def __init__(self, chunks, clock, seconds_per_chunk: float = 0.1) -> None:
        self.chunks = [bytes(chunk) for chunk in chunks]
        self.clock = clock
        self.seconds_per_chunk = seconds_per_chunk
        self.reads = 0

    def read(self, nbytes: int) -> bytes:
        if not self.chunks:
            return b""
        self.clock.advance(self.seconds_per_chunk)
        self.reads += 1
        return self.chunks.pop(0)[:nbytes]


class FailingCapture:
    def read(self, nbytes: int) -> bytes:
        raise RuntimeError("boom")


class FakeSTT:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.calls = 0

    def transcribe_partial(self, audio: bytes) -> str:
        self.calls += 1
        return self.text


class RaisingSTT:
    def transcribe_partial(self, audio: bytes) -> str:
        raise RuntimeError("stt down")


class StateRecordingSTT(FakeSTT):
    """Records the session state visible at each transcription call."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.session = None
        self.states = []

    def transcribe_partial(self, audio: bytes) -> str:
        if self.session is not None:
            self.states.append(self.session.state)
        return super().transcribe_partial(audio)


class FakeSink:
    def __init__(self, result: str = "fake: wrote") -> None:
        self.result = result
        self.writes = []

    def write(self, text: str) -> str:
        self.writes.append(text)
        return self.result


class RecordingSleep:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_session(text="hello", chunks=(b"abcd",), mode=DictationMode.HOLD,
                 config=None, clock=None, buffer=None, sink=None, sleep=None,
                 stt=None, chunk_seconds=0.1):
    clock = clock if clock is not None else ManualClock()
    capture = TickingCapture(chunks, clock, chunk_seconds)
    stt = stt if stt is not None else FakeSTT(text)
    sink = sink if sink is not None else FakeSink()
    config = config if config is not None else CodeDictationConfig(mode=mode)
    session = CodeDictationSession(
        capture, stt, sink, config, clock=clock,
        sleep=sleep if sleep is not None else (lambda seconds: None),
        buffer=buffer,
    )
    return session, capture, stt, sink, clock


# -- formatter corpus --------------------------------------------------------


class CorpusTests(unittest.TestCase):
    def test_thirty_case_corpus_with_exact_expected_outputs(self):
        lines = [line for line in FIXTURES.read_text().splitlines() if line.strip()]
        cases = [json.loads(line) for line in lines]
        self.assertEqual(len(cases), 30)
        formatter = CodeFormatter()
        for case in cases:
            with self.subTest(case=case["name"]):
                self.assertEqual(formatter.format(case["spoken"]), case["expected"])

    def test_corpus_names_are_unique(self):
        cases = [json.loads(line) for line in FIXTURES.read_text().splitlines() if line.strip()]
        names = [case["name"] for case in cases]
        self.assertEqual(len(names), len(set(names)))


class FormatterTests(unittest.TestCase):
    def test_empty_input_formats_to_empty(self):
        self.assertEqual(format_code_dictation(""), "")
        self.assertEqual(format_code_dictation("   "), "")

    def test_unclosed_quote_fails_closed(self):
        for spoken in (
            "double quote hello",
            "single quote hello",
            "back tick hello",
        ):
            with self.subTest(spoken=spoken):
                with self.assertRaises(FormatError):
                    format_code_dictation(spoken)

    def test_case_marker_without_words_fails_closed(self):
        with self.assertRaises(FormatError):
            format_code_dictation("camel case")

    def test_conflicting_case_markers_fail_closed(self):
        with self.assertRaises(FormatError):
            format_code_dictation("camel case snake case foo")

    def test_unknown_identifier_case_fails_closed(self):
        with self.assertRaises(FormatError):
            apply_identifier_case(["foo"], "bogus")

    def test_quote_content_escapes_quote_char_and_backslash(self):
        self.assertEqual(format_code_dictation('double quote a"b double quote'), '"a\\"b"')
        self.assertEqual(format_code_dictation("double quote a\\b double quote"), '"a\\\\b"')

    def test_matching_opener_closes_only_with_its_own_phrase(self):
        # "single quote" inside a double-quoted literal is content, not a closer.
        self.assertEqual(
            format_code_dictation("double quote hi single quote there double quote"),
            '"hi single quote there"',
        )

    def test_default_helper_matches_formatter(self):
        spoken = "user name camel case"
        self.assertEqual(format_code_dictation(spoken), CodeFormatter().format(spoken))


# -- edit command parsing ----------------------------------------------------


class ParseEditCommandTests(unittest.TestCase):
    def test_delete_line_variants(self):
        for spoken in ("delete line", "delete the line", "delete current line",
                       "delete the current line", "Delete Line"):
            with self.subTest(spoken=spoken):
                self.assertEqual(parse_edit_command(spoken).kind, "delete_line")

    def test_select_comment_and_uncomment(self):
        self.assertEqual(parse_edit_command("select word").kind, "select_word")
        self.assertEqual(parse_edit_command("select the word").kind, "select_word")
        self.assertEqual(parse_edit_command("comment line").kind, "comment_line")
        self.assertEqual(parse_edit_command("comment the line").kind, "comment_line")
        self.assertEqual(parse_edit_command("uncomment line").kind, "uncomment_line")

    def test_go_to_line(self):
        command = parse_edit_command("go to line 3")
        self.assertEqual((command.kind, command.line), ("go_to_line", 3))
        self.assertEqual(parse_edit_command("goto line 12").line, 12)

    def test_replace_strips_matching_quotes(self):
        command = parse_edit_command("replace foo with bar")
        self.assertEqual((command.kind, command.old, command.new), ("replace", "foo", "bar"))
        command = parse_edit_command("replace 'foo' with \"bar baz\"")
        self.assertEqual((command.old, command.new), ("foo", "bar baz"))

    def test_rename_to_and_as(self):
        self.assertEqual(parse_edit_command("rename user to account").kind, "rename")
        command = parse_edit_command("rename user as account")
        self.assertEqual((command.old, command.new), ("user", "account"))

    def test_undo_and_redo(self):
        self.assertEqual(parse_edit_command("undo").kind, "undo")
        self.assertEqual(parse_edit_command("redo").kind, "redo")

    def test_ordinary_dictation_is_not_a_command(self):
        self.assertIsNone(parse_edit_command("user name camel case"))
        self.assertIsNone(parse_edit_command(""))
        self.assertIsNone(parse_edit_command("replace foo"))
        self.assertIsNone(parse_edit_command("go to line x"))


# -- text buffer and undo/redo ------------------------------------------------


class TextBufferTests(unittest.TestCase):
    def test_delete_line_then_undo_and_redo(self):
        buffer = TextBuffer("a\nb\nc")
        buffer.go_to_line(2)
        result = buffer.delete_line()
        self.assertTrue(result.applied)
        self.assertEqual(buffer.text, "a\nc")
        self.assertTrue(buffer.undo().applied)
        self.assertEqual(buffer.text, "a\nb\nc")
        self.assertTrue(buffer.redo().applied)
        self.assertEqual(buffer.text, "a\nc")

    def test_delete_last_line_without_trailing_newline(self):
        buffer = TextBuffer("a\nb")
        self.assertEqual(buffer.delete_line().line, 2)
        self.assertEqual(buffer.text, "a\n")

    def test_select_word_then_insert_replaces_selection(self):
        buffer = TextBuffer("hello world")
        buffer.go_to_line(1)
        result = buffer.select_word()
        self.assertEqual(result.selected, "hello")
        buffer.insert("bye")
        self.assertEqual(buffer.text, "bye world")

    def test_select_word_at_word_boundary_walks_back(self):
        buffer = TextBuffer("hello world")
        buffer.go_to_line(1)
        buffer.select_word()
        self.assertEqual(buffer.select_word().selected, "hello")

    def test_select_word_on_empty_buffer_fails(self):
        self.assertFalse(TextBuffer("").select_word().applied)

    def test_go_to_line_and_out_of_range_noop(self):
        buffer = TextBuffer("one\ntwo\nthree")
        self.assertEqual(buffer.go_to_line(2).line, 2)
        self.assertEqual(buffer.line_col, (2, 1))
        self.assertEqual(buffer.current_line, "two")
        self.assertFalse(buffer.go_to_line(0).applied)
        self.assertFalse(buffer.go_to_line(4).applied)
        self.assertEqual(buffer.line_col, (2, 1))

    def test_go_to_empty_final_line_after_trailing_newline(self):
        buffer = TextBuffer("a\n")
        self.assertEqual(buffer.line_count, 2)
        self.assertTrue(buffer.go_to_line(2).applied)
        self.assertEqual(buffer.cursor, 2)

    def test_comment_line_preserves_indent_and_round_trips(self):
        buffer = TextBuffer("    x = 1\n")
        buffer.go_to_line(1)
        self.assertTrue(buffer.comment_line().applied)
        self.assertEqual(buffer.text, "    # x = 1\n")
        self.assertTrue(buffer.uncomment_line().applied)
        self.assertEqual(buffer.text, "    x = 1\n")

    def test_comment_marker_follows_language(self):
        buffer = TextBuffer("let x = 1", language="javascript")
        buffer.go_to_line(1)
        buffer.comment_line()
        self.assertEqual(buffer.text, "// let x = 1")
        buffer.uncomment_line()
        self.assertEqual(buffer.text, "let x = 1")

    def test_commenting_an_already_commented_line_is_not_applied(self):
        buffer = TextBuffer("# done")
        buffer.go_to_line(1)
        result = buffer.comment_line()
        self.assertFalse(result.applied)
        self.assertFalse(buffer.can_undo)

    def test_replace_all_occurrences(self):
        buffer = TextBuffer("foo foo bar")
        result = buffer.replace("foo", "baz")
        self.assertEqual((result.count, buffer.text), (2, "baz baz bar"))

    def test_rename_respects_word_boundaries(self):
        buffer = TextBuffer("user username user")
        result = buffer.rename("user", "account")
        self.assertEqual(result.count, 2)
        self.assertEqual(buffer.text, "account username account")

    def test_failed_commands_leave_the_buffer_untouched(self):
        buffer = TextBuffer("hello")
        self.assertFalse(buffer.replace("missing", "x").applied)
        self.assertFalse(buffer.rename("missing", "x").applied)
        self.assertFalse(buffer.undo().applied)
        self.assertFalse(buffer.redo().applied)
        self.assertFalse(buffer.can_undo)
        self.assertEqual(buffer.text, "hello")

    def test_new_edit_clears_redo(self):
        buffer = TextBuffer("")
        buffer.insert("a")
        buffer.undo()
        self.assertTrue(buffer.can_redo)
        buffer.insert("b")
        self.assertFalse(buffer.can_redo)
        self.assertEqual(buffer.text, "b")

    def test_apply_parses_string_commands(self):
        buffer = TextBuffer("one\ntwo")
        result = buffer.apply("go to line 1")
        self.assertEqual((result.kind, buffer.line_col), ("go_to_line", (1, 1)))
        self.assertEqual(buffer.apply(EditCommand("replace", old="one", new="1")).kind, "replace")
        self.assertEqual(buffer.text, "1\ntwo")

    def test_apply_unknown_command_is_not_applied(self):
        result = TextBuffer("x").apply("make it pretty")
        self.assertEqual((result.kind, result.applied), ("unknown", False))

    def test_line_col_tracks_cursor_at_end(self):
        buffer = TextBuffer("ab\ncd")
        self.assertEqual(buffer.line_col, (2, 3))
        self.assertEqual(buffer.current_line, "cd")


# -- push-to-talk state machine and latency budget ---------------------------


class SessionStateTests(unittest.TestCase):
    def test_hold_starts_on_press_and_stops_on_release(self):
        session, _capture, _stt, sink, _clock = make_session("user name camel case")
        self.assertEqual(session.state, CodeDictationState.IDLE)
        self.assertIsNone(session.push_to_talk(True))
        self.assertEqual(session.state, CodeDictationState.LISTENING)
        self.assertTrue(session.active)
        result = session.push_to_talk(False)
        self.assertEqual(session.state, CodeDictationState.IDLE)
        self.assertFalse(session.active)
        self.assertEqual(result.text, "userName")
        self.assertEqual(sink.writes, ["userName"])

    def test_second_press_while_listening_is_a_noop(self):
        session, _capture, _stt, sink, _clock = make_session("hi")
        session.push_to_talk(True)
        session.push_to_talk(True)
        session.push_to_talk(False)
        self.assertEqual(sink.writes, ["hi"])

    def test_toggle_mode_flips_between_presses(self):
        session, _capture, _stt, sink, _clock = make_session("hi", mode=DictationMode.TOGGLE)
        self.assertIsNone(session.toggle())
        self.assertTrue(session.active)
        result = session.toggle()
        self.assertFalse(session.active)
        self.assertEqual(result.text, "hi")
        self.assertEqual(sink.writes, ["hi"])

    def test_push_to_talk_is_inert_in_toggle_mode(self):
        session, _capture, _stt, _sink, _clock = make_session(mode=DictationMode.TOGGLE)
        self.assertIsNone(session.push_to_talk(True))
        self.assertFalse(session.active)
        self.assertIsNone(session.toggle())

    def test_release_without_press_is_not_recording(self):
        session, _capture, _stt, sink, _clock = make_session()
        result = session.push_to_talk(False)
        self.assertEqual(result.refused_reason, "not recording")
        self.assertEqual(sink.writes, [])

    def test_processing_state_is_visible_during_final_transcription(self):
        stt = StateRecordingSTT("hi")
        session, _capture, _stt, _sink, _clock = make_session(stt=stt)
        stt.session = session
        session.push_to_talk(True)
        session.push_to_talk(False)
        self.assertEqual(stt.states[0], CodeDictationState.LISTENING)
        self.assertEqual(stt.states[-1], CodeDictationState.PROCESSING)


class LatencyBudgetTests(unittest.TestCase):
    def test_first_partial_under_budget_is_met(self):
        session, _capture, _stt, _sink, _clock = make_session(
            "hel", chunks=(b"a", b"b"))
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.first_partial_ms, 100.0)
        self.assertEqual(result.latency_budget_ms, 500.0)
        self.assertTrue(result.budget_met)
        self.assertEqual([event.latency_ms for event in result.partials], [100.0, 200.0])

    def test_first_partial_over_budget_is_not_met(self):
        session, _capture, _stt, _sink, _clock = make_session(
            "hel", chunks=(b"a",), chunk_seconds=0.6)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.first_partial_ms, 600.0)
        self.assertFalse(result.budget_met)

    def test_budget_is_strict_at_the_boundary(self):
        session, _capture, _stt, _sink, _clock = make_session(
            "hel", chunks=(b"a",), chunk_seconds=0.5)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.first_partial_ms, 500.0)
        self.assertFalse(result.budget_met)

    def test_custom_budget(self):
        session, _capture, _stt, _sink, _clock = make_session(
            "hel", chunks=(b"a",), chunk_seconds=0.2,
            config=CodeDictationConfig(first_partial_budget_ms=250.0))
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertTrue(result.budget_met)
        self.assertEqual(result.latency_budget_ms, 250.0)

    def test_no_partial_means_nothing_was_measured(self):
        session, _capture, _stt, _sink, _clock = make_session("hel", chunks=())
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertIsNone(result.first_partial_ms)
        self.assertFalse(result.budget_met)
        self.assertEqual(result.partials, [])

    def test_partial_listener_receives_events(self):
        events = []
        clock = ManualClock()
        session = CodeDictationSession(
            TickingCapture((b"a", b"b"), clock), FakeSTT("hel"), FakeSink(),
            clock=clock, on_partial=events.append,
        )
        session.push_to_talk(True)
        session.push_to_talk(False)
        self.assertEqual([event.text for event in events], ["hel", "hel"])
        self.assertIsInstance(events[0], PartialEvent)

    def test_raising_partial_listener_does_not_break_capture(self):
        def explode(event):
            raise RuntimeError("listener down")

        clock = ManualClock()
        sink = FakeSink()
        session = CodeDictationSession(
            TickingCapture((b"a",), clock), FakeSTT("hi"), sink,
            clock=clock, on_partial=explode,
        )
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.text, "hi")
        self.assertEqual(sink.writes, ["hi"])

    def test_max_seconds_caps_capture(self):
        session, capture, stt, _sink, _clock = make_session(
            "hel", chunks=tuple(b"a" for _ in range(5)), chunk_seconds=1.0,
            config=CodeDictationConfig(max_seconds=2.5))
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(capture.reads, 3)
        self.assertEqual(result.seconds, 2.5)
        self.assertEqual(stt.calls, 4)  # 3 partials + final

    def test_paste_delay_uses_injected_sleep(self):
        sleep = RecordingSleep()
        session, _capture, _stt, sink, _clock = make_session(
            "hi", sleep=sleep, config=CodeDictationConfig(paste_delay_ms=40))
        session.push_to_talk(True)
        session.push_to_talk(False)
        self.assertEqual(sleep.calls, [0.04])
        self.assertEqual(sink.writes, ["hi"])


# -- delivery, guarded sinks and receipts ------------------------------------


class SessionDeliveryTests(unittest.TestCase):
    def test_formatted_code_reaches_sink_and_buffer(self):
        buffer = TextBuffer("prefix: ")
        session, _capture, _stt, sink, _clock = make_session(
            "user name camel case", buffer=buffer)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(sink.writes, ["userName"])
        self.assertEqual(buffer.text, "prefix: userName")
        self.assertTrue(result.buffer_changed)

    def test_edit_command_mutates_buffer_without_sink(self):
        buffer = TextBuffer("a\nb\nc")
        buffer.go_to_line(2)
        session, _capture, _stt, sink, _clock = make_session("delete line", buffer=buffer)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.edit_kind, "delete_line")
        self.assertTrue(result.buffer_changed)
        self.assertEqual(buffer.text, "a\nc")
        self.assertEqual(sink.writes, [])
        self.assertTrue(result.sink_result.startswith("edit: "))

    def test_undo_reverts_a_session_edit(self):
        buffer = TextBuffer("a\nb")
        session, _capture, _stt, _sink, _clock = make_session("delete line", buffer=buffer)
        session.push_to_talk(True)
        session.push_to_talk(False)
        self.assertEqual(buffer.text, "a\n")
        session, _capture, _stt, _sink, _clock = make_session("undo", buffer=buffer)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.edit_kind, "undo")
        self.assertEqual(buffer.text, "a\nb")

    def test_format_error_is_refused_with_named_reason(self):
        buffer = TextBuffer("keep")
        session, _capture, _stt, sink, _clock = make_session(
            "double quote unclosed", buffer=buffer)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertTrue(result.refused_reason.startswith("format failed:"))
        self.assertTrue(result.refused)
        self.assertEqual(sink.writes, [])
        self.assertEqual(buffer.text, "keep")

    def test_sink_refusal_keeps_buffer_unchanged(self):
        buffer = TextBuffer("keep")
        sink = FakeSink(result="refused: credential text is never typed by an agent")
        session, _capture, _stt, _sink, _clock = make_session(
            "my password is hunter2", sink=sink, buffer=buffer)
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertTrue(result.refused)
        self.assertEqual(result.refused_reason, "credential text is never typed by an agent")
        self.assertEqual(buffer.text, "keep")

    def test_stt_failure_is_refused(self):
        session, _capture, _stt, _sink, _clock = make_session(stt=RaisingSTT())
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertTrue(result.refused_reason.startswith("stt failed: RuntimeError"))

    def test_capture_failure_is_refused(self):
        clock = ManualClock()
        session = CodeDictationSession(
            FailingCapture(), FakeSTT("hi"), FakeSink(), clock=clock,
        )
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual(result.refused_reason, "capture failed: RuntimeError: boom")

    def test_empty_transcript_never_reaches_sink(self):
        session, _capture, _stt, sink, _clock = make_session("   ")
        session.push_to_talk(True)
        result = session.push_to_talk(False)
        self.assertEqual((result.text, sink.writes), ("", []))
        self.assertEqual(result.refused_reason, "")

    def test_receipt_is_media_free_and_bounded(self):
        result = CodeDictationResult(
            text="x" * 500, raw_text="x" * 500, seconds=1.23456,
            sink_result="dry-run: would type 500 chars", first_partial_ms=123.456,
            latency_budget_ms=500.0, budget_met=True,
            partials=[PartialEvent("x", 10.0)], edit_kind="", buffer_changed=False,
        )
        receipt = result.to_receipt()
        self.assertEqual(receipt["chars"], 500)
        self.assertTrue(receipt["truncated"])
        self.assertEqual(len(receipt["text_preview"]), 200)
        self.assertEqual(receipt["first_partial_ms"], 123.456)
        self.assertEqual(receipt["partial_count"], 1)
        blob = json.dumps(receipt)
        self.assertNotIn("audio", blob)
        self.assertNotIn("x" * 201, blob)


if __name__ == "__main__":
    unittest.main()
