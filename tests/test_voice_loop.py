"""Voice-loop tests: dependency-injected fakes, no audio, no models."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SRC = Path(__file__).resolve().parents[1] / "src"

from savvy.decider import RulesDecider  # noqa: E402
from savvy.session import SessionMachine, SessionState  # noqa: E402
from savvy.voice_loop import (  # noqa: E402
    BARGE,
    IGNORE,
    WAIT,
    BargeInConfig,
    BargeInMonitor,
    NullSTT,
    NullTTS,
    VoiceLoop,
)


class FakeSTT:
    def __init__(self, text: str) -> None:
        self.text = text
        self.audio: list[bytes] = []

    def transcribe_partial(self, audio: bytes) -> str:
        self.audio.append(audio)
        return self.text


class FakeTTS:
    def __init__(self) -> None:
        self.spoken: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.spoken.append(text)
        return f"AUDIO({text})".encode()


class FakePlanner:
    def __init__(self, reply: str = "Opening your mail now.", error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.intents: list[str] = []

    def plan(self, intent: str) -> str:
        self.intents.append(intent)
        if self.error is not None:
            raise self.error
        return self.reply


def listening_session() -> SessionMachine:
    session = SessionMachine()
    for event in ("session.start", "notice.ack", "consent.granted"):
        session.transition(event)
    return session


def make_loop(text: str = "hey savvy open my mail", planner=None, tts=None):
    stt = FakeSTT(text)
    tts = tts if tts is not None else FakeTTS()
    planner = planner if planner is not None else FakePlanner()
    spoken: list[tuple[str, bytes]] = []
    session = listening_session()
    loop = VoiceLoop(
        stt, tts, planner, RulesDecider(), session,
        on_speak=lambda reply, audio: spoken.append((reply, audio)),
    )
    return loop, stt, tts, planner, spoken


class VoiceLoopTests(unittest.TestCase):
    def test_wake_word_drives_full_happy_path(self):
        loop, stt, tts, planner, spoken = make_loop()
        reply = loop.feed_partial(b"pcm-1")
        self.assertEqual(reply, "Opening your mail now.")
        self.assertEqual(stt.audio, [b"pcm-1"])
        self.assertEqual(planner.intents, ["hey savvy open my mail"])
        self.assertEqual(tts.spoken, [reply])
        self.assertEqual(spoken, [(reply, b"AUDIO(Opening your mail now.)")])
        self.assertEqual(loop.session.state, SessionState.ACTING)
        self.assertEqual(loop.errors, 0)

    def test_non_addressed_speech_does_nothing(self):
        loop, _, tts, planner, spoken = make_loop(text="just thinking out loud")
        self.assertIsNone(loop.feed_partial(b"pcm-2"))
        self.assertEqual(loop.session.state, SessionState.LISTENING)
        self.assertEqual(planner.intents, [])
        self.assertEqual(tts.spoken, [])
        self.assertEqual(spoken, [])
        self.assertEqual(loop.errors, 0)

    def test_barge_in_supersedes_during_acting(self):
        loop, *_ = make_loop()
        loop.feed_partial(b"pcm-1")  # LISTENING -> PLANNING -> ACTING
        self.assertEqual(loop.session.state, SessionState.ACTING)
        self.assertTrue(loop.barge_in())
        self.assertEqual(loop.session.state, SessionState.LISTENING)
        self.assertEqual(loop.session.superseded_count, 1)

    def test_barge_in_is_noop_when_listening(self):
        loop, *_ = make_loop()
        self.assertFalse(loop.barge_in())
        self.assertEqual(loop.session.state, SessionState.LISTENING)
        self.assertEqual(loop.session.superseded_count, 0)

    def test_raising_planner_leaves_state_unchanged(self):
        planner = FakePlanner(error=RuntimeError("model down"))
        loop, _, tts, _, spoken = make_loop(planner=planner)
        self.assertIsNone(loop.feed_partial(b"pcm-1"))
        self.assertEqual(loop.session.state, SessionState.LISTENING)
        self.assertEqual(loop.errors, 1)
        self.assertEqual(tts.spoken, [])
        self.assertEqual(spoken, [])

    def test_raising_tts_leaves_state_unchanged(self):
        class BrokenTTS:
            def synthesize(self, text: str) -> bytes:
                raise RuntimeError("speaker unplugged")

        loop, *_ = make_loop(tts=BrokenTTS())
        self.assertIsNone(loop.feed_partial(b"pcm-1"))
        self.assertEqual(loop.session.state, SessionState.LISTENING)
        self.assertEqual(loop.errors, 1)

    def test_barge_in_never_raises(self):
        loop, *_ = make_loop()
        loop.session = None  # anything that raises on .state must be swallowed
        self.assertFalse(loop.barge_in())

    def test_null_defaults_fail_closed(self):
        with self.assertRaises(RuntimeError):
            NullSTT().transcribe_partial(b"")
        with self.assertRaises(RuntimeError):
            NullTTS().synthesize("hello")
        loop = VoiceLoop()
        self.assertIsNone(loop.feed_partial(b""))
        self.assertEqual(loop.errors, 1)
        self.assertEqual(loop.session.state, SessionState.IDLE)

    def test_import_does_not_pull_media_modules(self):
        banned = ("faster_whisper", "torch")
        code = (
            "import sys\n"
            "import savvy.voice_loop\n"
            f"print(','.join(n for n in {banned!r} if n in sys.modules))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "eagerly imported media modules found")


class BargeInMonitorTests(unittest.TestCase):
    def test_partial_before_tts_is_ignored(self):
        monitor = BargeInMonitor()
        self.assertEqual(monitor.feed_partial("hey savvy", 1000), IGNORE)
        self.assertEqual(monitor.barge_count, 0)

    def test_partial_inside_grace_is_ignored(self):
        monitor = BargeInMonitor(BargeInConfig(grace_ms=200))
        monitor.on_tts_start(1000)
        self.assertEqual(monitor.feed_partial("hey savvy", 1100), IGNORE)
        self.assertEqual(monitor.feed_partial("hey savvy", 1200), BARGE)

    def test_short_partial_waits(self):
        monitor = BargeInMonitor(BargeInConfig(min_partial_chars=3))
        monitor.on_tts_start(0)
        self.assertEqual(monitor.feed_partial("hi", 500), WAIT)
        self.assertEqual(monitor.barge_count, 0)

    def test_energy_below_threshold_waits(self):
        monitor = BargeInMonitor(BargeInConfig(energy_threshold=0.5))
        monitor.on_tts_start(0)
        self.assertEqual(monitor.feed_partial("hey savvy", 500, energy=0.5), WAIT)
        self.assertEqual(monitor.feed_partial("hey savvy", 500, energy=0.6), BARGE)

    def test_disabled_config_never_barges(self):
        monitor = BargeInMonitor(BargeInConfig(enabled=False))
        monitor.on_tts_start(0)
        self.assertEqual(monitor.feed_partial("hey savvy", 500), IGNORE)
        monitor.on_barge()
        self.assertEqual(monitor.barge_count, 0)
        self.assertFalse(monitor.cancel_pending())

    def test_on_barge_records_cause_and_stops_playback(self):
        monitor = BargeInMonitor()
        monitor.on_tts_start(0)
        self.assertEqual(monitor.feed_partial("stop please", 500), BARGE)
        monitor.on_barge()
        self.assertEqual(monitor.barge_count, 1)
        self.assertEqual(monitor.last_cause, "stop please")
        self.assertFalse(monitor.playing)
        self.assertTrue(monitor.cancel_pending())
        self.assertEqual(monitor.feed_partial("stop please", 600), IGNORE)

    def test_on_barge_without_playback_is_noop(self):
        monitor = BargeInMonitor()
        monitor.on_barge()
        self.assertEqual(monitor.barge_count, 0)
        self.assertFalse(monitor.cancel_pending())

    def test_tts_stop_ends_playback_without_barge(self):
        monitor = BargeInMonitor()
        monitor.on_tts_start(0)
        monitor.on_tts_stop()
        self.assertFalse(monitor.playing)
        self.assertEqual(monitor.feed_partial("hey savvy", 500), IGNORE)
        self.assertFalse(monitor.cancel_pending())


class VoiceLoopBargeInTests(unittest.TestCase):
    def make_loop(self, config=None):
        stops: list[str] = []
        loop = VoiceLoop(
            FakeSTT("hey savvy open my mail"),
            FakeTTS(),
            FakePlanner(),
            RulesDecider(),
            listening_session(),
            stop=lambda: stops.append("stop"),
            barge_config=config,
        )
        return loop, stops

    def test_full_partial_barges_and_stops_once(self):
        loop, stops = self.make_loop()
        loop.tts_started(0)
        self.assertEqual(loop.on_partial("stop talking", 500), BARGE)
        self.assertEqual(stops, ["stop"])
        self.assertEqual(loop.barge.barge_count, 1)
        self.assertEqual(loop.on_partial("stop talking", 600), IGNORE)
        self.assertEqual(stops, ["stop"])

    def test_barge_drops_queued_utterances(self):
        loop, stops = self.make_loop()
        loop.enqueue("first")
        loop.enqueue("second")
        self.assertEqual(loop.queued, ["first", "second"])
        loop.tts_started(0)
        loop.on_partial("enough", 500)
        self.assertEqual(loop.queued, [])
        self.assertEqual(stops, ["stop"])

    def test_waiting_partial_keeps_queue(self):
        loop, stops = self.make_loop()
        loop.enqueue("first")
        loop.tts_started(0)
        self.assertEqual(loop.on_partial("hi", 500), WAIT)
        self.assertEqual(loop.queued, ["first"])
        self.assertEqual(stops, [])

    def test_final_transcript_after_barge_is_processed(self):
        loop, _ = self.make_loop()
        loop.tts_started(0)
        loop.on_partial("hold on", 500)
        loop.tts_stopped()
        reply = loop.feed_partial(b"pcm-1")
        self.assertEqual(reply, "Opening your mail now.")
        self.assertEqual(loop.session.state, SessionState.ACTING)
        self.assertEqual(loop.errors, 0)

    def test_barge_never_touches_session_state(self):
        loop, _ = self.make_loop()
        loop.feed_partial(b"pcm-1")  # LISTENING -> PLANNING -> ACTING
        self.assertEqual(loop.session.state, SessionState.ACTING)
        loop.tts_started(0)
        loop.on_partial("wait a second", 500)
        self.assertEqual(loop.session.state, SessionState.ACTING)
        self.assertEqual(loop.session.superseded_count, 0)

    def test_stop_hook_failure_is_counted_not_raised(self):
        loop = VoiceLoop(
            FakeSTT(""), FakeTTS(), FakePlanner(), RulesDecider(), listening_session(),
            stop=lambda: (_ for _ in ()).throw(RuntimeError("speaker gone")),
        )
        loop.tts_started(0)
        self.assertEqual(loop.on_partial("stop talking", 500), BARGE)
        self.assertEqual(loop.errors, 1)

    def test_default_stop_hook_does_nothing(self):
        loop = VoiceLoop(FakeSTT(""), FakeTTS(), FakePlanner(), RulesDecider(), listening_session())
        loop.tts_started(0)
        self.assertEqual(loop.on_partial("stop talking", 500), BARGE)
        self.assertEqual(loop.errors, 0)


if __name__ == "__main__":
    unittest.main()
