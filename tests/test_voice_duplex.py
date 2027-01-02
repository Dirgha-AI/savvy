"""Duplex voice shell tests: partials, barge-in, gate routing, bounds, receipts."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import Action  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_duplex import DuplexShell, run_duplex  # noqa: E402
from savvy.voice_realtime import (  # noqa: E402
    FakeDuplexTransport, resolve_provider,
)


class Approval:
    def __init__(self, granted=True):
        self.granted = granted


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, value=None):
        self.calls.append(value)
        return {"ok": True}


class ShellTests(unittest.TestCase):
    def shell(self, script, **kwargs):
        transport = FakeDuplexTransport(script)
        kwargs.setdefault("interpret", lambda text: Action(kind="click", text=text))
        kwargs.setdefault("act", Recorder())
        return DuplexShell(transport, **kwargs), transport, kwargs

    def test_partials_finals_and_gated_action(self):
        shell, transport, kwargs = self.shell([
            {"type": "partial", "text": "op"},
            {"type": "final", "text": "open settings"},
        ])
        result = shell.pump()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["partials"], ["op"])
        self.assertEqual(result["finals"], ["open settings"])
        self.assertEqual(result["actions"], [{"kind": "click", "status": "executed"}])
        self.assertEqual(kwargs["act"].calls[0].text, "open settings")

    def test_audio_plays_and_barge_in_stops_speaking(self):
        stop = Recorder()
        played = Recorder()
        shell, _transport, _kwargs = self.shell([
            {"type": "audio", "data": b"\x00\x01"},
            {"type": "partial", "text": "stop now"},
            {"type": "audio", "data": b"\x02\x03"},
            {"type": "final", "text": "next turn"},
            {"type": "audio", "data": b"\x04"},
        ], speak=played, stop_speaking=stop,
            interpret=lambda text: None)
        result = shell.pump()
        self.assertEqual(result["audio_bytes"], 5)
        self.assertEqual(result["barge_ins"], 1)
        self.assertEqual(result["dropped_audio"], 0)
        self.assertEqual([len(c) for c in played.calls], [2, 2, 1])
        self.assertEqual(len(stop.calls), 1)

    def test_barge_words_cover_natural_interruptions_and_final(self):
        for phrase in ("wait", "hold on", "no", "pause", "stop talking"):
            shell, _, _ = self.shell([
                {"type": "audio", "data": b"abc"},
                {"type": "partial", "text": phrase},
            ], speak=Recorder(), stop_speaking=Recorder(),
                interpret=lambda text: None)
            self.assertEqual(shell.pump()["barge_ins"], 1, phrase)
        shell, _, _ = self.shell([
            {"type": "audio", "data": b"abc"},
            {"type": "final", "text": "stop"},
        ], speak=Recorder(), stop_speaking=Recorder(),
            interpret=lambda text: None)
        self.assertEqual(shell.pump()["barge_ins"], 1)

    def test_stopwatch_and_silent_agent_do_not_barge(self):
        stop = Recorder()
        played = Recorder()
        shell, transport, _ = self.shell([
            {"type": "audio", "data": b"abc"},
            {"type": "final", "text": "Done"},
            {"type": "done"},
        ], speak=played, stop_speaking=stop, interpret=lambda text: None)
        shell.pump()
        self.assertFalse(shell._speaking)
        transport.script.extend([{"type": "partial", "text": "stopwatch for five minutes"},
                                 {"type": "partial", "text": "stop"}])
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 0)
        self.assertEqual(stop.calls, [])

    def test_new_reply_audio_before_final_plays_after_barge(self):
        played = Recorder()
        shell, _, _ = self.shell([
            {"type": "audio", "data": b"A" * 1000},
            {"type": "partial", "text": "stop"},
            {"type": "audio", "data": b"N" * 1000},
            {"type": "audio", "data": b"M" * 1000},
            {"type": "final", "text": "stop and open settings"},
            {"type": "audio", "data": b"O" * 1000},
        ], speak=played, stop_speaking=Recorder(),
            interpret=lambda text: None)
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 1)
        self.assertEqual(result["dropped_audio"], 0)
        self.assertEqual(result["audio_bytes"], 4000)
        self.assertEqual([len(c) for c in played.calls], [1000, 1000, 1000, 1000])

    def test_audio_from_the_interrupted_turn_is_dropped(self):
        played = Recorder()
        shell, _, _ = self.shell([
            {"type": "audio", "data": b"A" * 100, "turn": 1},
            {"type": "partial", "text": "stop", "turn": 1},
            {"type": "audio", "data": b"B" * 100, "turn": 1},
            {"type": "audio", "data": b"C" * 100, "turn": 2},
        ], speak=played, stop_speaking=Recorder(),
            interpret=lambda text: None)
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 1)
        self.assertEqual(result["dropped_audio"], 1)
        self.assertEqual(result["audio_bytes"], 200)

    def test_barge_in_tracks_planned_audio_without_speak_hook(self):
        stop = Recorder()
        shell, _, _ = self.shell([
            {"type": "audio", "data": b"abc"},
            {"type": "partial", "text": "stop"},
        ], speak=None, stop_speaking=stop, interpret=lambda text: None)
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 1)
        self.assertEqual(len(stop.calls), 1)

    def test_barge_in_state_persists_across_pumps(self):
        stop = Recorder()
        played = Recorder()
        shell, transport, _kwargs = self.shell([{"type": "audio", "data": b"ab"}],
                                               speak=played, stop_speaking=stop)
        self.assertEqual(shell.pump()["audio_bytes"], 2)
        transport.script.extend([{"type": "partial", "text": "cancel"}])
        second = shell.pump()
        self.assertEqual((second["barge_ins"], len(stop.calls)), (1, 1))

    def test_repeated_pumps_each_get_their_own_event_budget(self):
        shell, transport, _ = self.shell([{"type": "partial", "text": "a"},
                                          {"type": "partial", "text": "b"},
                                          {"type": "partial", "text": "c"}],
                                         max_events=3)
        self.assertEqual(shell.pump()["status"], "ok")
        transport.script.extend([{"type": "partial", "text": "d"},
                                 {"type": "partial", "text": "e"},
                                 {"type": "partial", "text": "f"}])
        second = shell.pump()
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["events"], 6)

    def test_repeated_pumps_each_get_their_own_audio_budget(self):
        chunk = b"a" * (2 * 1024 * 1024 + 512 * 1024)
        shell, transport, _ = self.shell([{"type": "audio", "data": chunk}],
                                         speak=Recorder(), interpret=lambda text: None)
        self.assertEqual(shell.pump()["status"], "ok")
        transport.script.append({"type": "audio", "data": chunk})
        second = shell.pump()
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["audio_bytes"], 2 * len(chunk))

    def test_response_done_clears_playback_state_without_barge(self):
        stop = Recorder()
        shell, _, _ = self.shell([
            {"type": "audio", "data": b"abc", "turn": "r1"},
            {"type": "response_done", "turn": "r1"},
            {"type": "speech_started"},
            {"type": "partial", "text": "stop"},
        ], speak=Recorder(), stop_speaking=stop, interpret=lambda text: None)
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 0)
        self.assertEqual(stop.calls, [])
        self.assertFalse(shell._speaking)

    def test_raising_interpreter_fails_closed_with_receipt(self):
        def boom(_text):
            raise ValueError("bad plan")

        shell, _, _ = self.shell([{"type": "final", "text": "go"}], interpret=boom)
        result = shell.pump()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["actions"][-1]["status"], "error")

    def test_credentials_blocked_and_confirm_needs_approval(self):
        blocked_shell, _, _ = self.shell(
            [{"type": "final", "text": "secret"}],
            interpret=lambda text: Action(kind="type", text="my password is hunter2"))
        blocked = blocked_shell.pump()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["actions"][-1]["status"], "blocked")

        confirm_shell, _, _ = self.shell(
            [{"type": "final", "text": "delete"}],
            interpret=lambda text: Action(kind="click", text="Delete Item Alpha"))
        refused = confirm_shell.pump()
        self.assertEqual(refused["status"], "needs_approval")
        self.assertEqual(refused["actions"][-1]["status"], "needs_approval")

        approved_shell, _, _ = self.shell(
            [{"type": "final", "text": "delete"}],
            interpret=lambda text: Action(kind="click", text="Delete Item Alpha"),
            approval=Approval())
        self.assertEqual(approved_shell.pump()["status"], "ok")

    def test_conversational_turns_and_bounds(self):
        shell, transport, _ = self.shell([{"type": "closed"}])
        shell.feed(b"frame")
        shell.say("hello")
        self.assertEqual(transport.sent_audio, [b"frame"])
        self.assertEqual(transport.sent_text, ["hello"])
        self.assertEqual(shell.pump()["status"], "ok")
        with self.assertRaises(ValueError):
            shell.feed(b"x" * (256 * 1024 + 1))
        with self.assertRaises(ValueError):
            shell.say("   ")
        limited, _, _ = self.shell([{"type": "partial", "text": "a"},
                                    {"type": "partial", "text": "b"},
                                    {"type": "partial", "text": "c"}],
                                   max_events=2)
        self.assertEqual(limited.pump()["status"], "budget_exceeded")

    def test_error_event_and_raising_dispatcher_fail_closed(self):
        shell, _, _ = self.shell([{"type": "error"}])
        self.assertEqual(shell.pump()["status"], "error")

        def boom(_action):
            raise RuntimeError("device gone")

        bad, _, _ = self.shell([{"type": "final", "text": "go"}], act=boom)
        self.assertEqual(bad.pump()["status"], "error")

    def test_receipts_are_hash_only_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            shell, _, _ = self.shell(
                [{"type": "partial", "text": "private words"},
                 {"type": "final", "text": "private words"}],
                receipts=ReceiptLog(path))
            shell.pump()
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("private words", text)
            ok, detail = verify(path)
            self.assertTrue(ok, detail)

    def test_run_duplex_refuses_unready_provider_and_closes(self):
        provider = resolve_provider("openai-realtime")
        called = []

        def factory(_provider):
            called.append(True)
            return FakeDuplexTransport([{"type": "closed"}])

        with self.assertRaises(VoiceBackendError):
            run_duplex(provider, factory, env={})
        self.assertEqual(called, [])
        result = run_duplex(provider, factory, env={"OPENAI_API_KEY": "k"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(called, [True])

    def test_run_duplex_accepts_a_provider_id_string(self):
        called = []

        def factory(_provider):
            called.append(_provider.provider_id)
            return FakeDuplexTransport([{"type": "closed"}])

        with self.assertRaises(VoiceBackendError):
            run_duplex("openai-realtime", factory, env={})
        self.assertEqual(called, [])
        result = run_duplex("openai-realtime", factory,
                            env={"OPENAI_API_KEY": "k"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(called, ["openai-realtime"])


if __name__ == "__main__":
    unittest.main()
