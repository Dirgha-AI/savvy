"""Offline voice loop tests: deterministic fakes, injected clock, no audio,
no network, no models."""
import array
import os
import re
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_offline import (  # noqa: E402
    LOCAL_ADAPTERS,
    EnergyVAD,
    LoopState,
    NullStreamingSTT,
    NullTTS,
    OfflineLoopConfig,
    OfflineVoiceLoop,
    load_local_adapter,
    local_voice_available,
)

SRC = Path(__file__).resolve().parents[1] / "src"
MODULE = SRC / "savvy" / "voice_offline.py"
BANNED_MODULES = (
    "socket", "ssl", "http.client", "urllib.request", "requests", "httpx",
    "aiohttp", "websocket", "openai", "anthropic", "litellm",
)
HEAVY_MODULES = (
    "faster_whisper", "openwakeword", "transformers", "torch", "piper",
    "sherpa_onnx", "sounddevice", "savvy.voice_local",
)
FORBIDDEN_IMPORTS = {
    "socket", "ssl", "urllib", "http", "requests", "httpx", "aiohttp",
    "websocket", "openai", "anthropic", "litellm",
}


class FakeClock:
    def __init__(self, start_ms: int = 0) -> None:
        self.ms = start_ms

    def now_ms(self) -> int:
        return self.ms

    def advance(self, ms: int) -> None:
        self.ms += ms


class FakeWake:
    def __init__(self, trigger: bytes = b"wake") -> None:
        self.trigger = trigger
        self.frames = 0

    def detect(self, frame: bytes) -> bool:
        self.frames += 1
        return frame == self.trigger


class FakeVAD:
    def is_speech(self, frame: bytes) -> bool:
        return frame.startswith(b"speech")


class FakeStreamingSTT:
    def __init__(self, delay_frames: int = 1, text: str = "open my mail") -> None:
        self.delay_frames = delay_frames
        self.text = text
        self.fed = 0
        self.resets = 0
        self.finalized = 0

    def feed(self, frame: bytes) -> str:
        self.fed += 1
        return self.text if self.fed >= self.delay_frames else ""

    def finalize(self) -> str:
        self.finalized += 1
        return self.text if self.fed else ""

    def reset(self) -> None:
        self.resets += 1
        self.fed = 0


class FakeTTS:
    def __init__(self) -> None:
        self.spoken: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.spoken.append(text)
        return f"AUDIO({text})".encode()


class FakePlayer:
    def __init__(self, stay_playing: bool = False) -> None:
        self.stay_playing = stay_playing
        self.played: list[bytes] = []
        self.stops = 0
        self.playing = False

    def play(self, audio: bytes) -> None:
        self.played.append(audio)
        self.playing = self.stay_playing

    def stop(self) -> None:
        self.stops += 1
        self.playing = False

    def is_playing(self) -> bool:
        return self.playing

    def finish(self) -> None:
        self.playing = False


class FakePlanner:
    def __init__(self, reply: str = "Done.") -> None:
        self.reply = reply
        self.intents: list[str] = []

    def plan(self, intent: str) -> str:
        self.intents.append(intent)
        return self.reply


def make_loop(
    config=None,
    cancel_action=None,
    stay_playing=False,
    planner=None,
    stt_text="open my mail",
):
    clock = FakeClock()
    player = FakePlayer(stay_playing=stay_playing)
    stt = FakeStreamingSTT(text=stt_text)
    tts = FakeTTS()
    planner = planner if planner is not None else FakePlanner()
    loop = OfflineVoiceLoop(
        wake=FakeWake(),
        vad=FakeVAD(),
        stt=stt,
        tts=tts,
        player=player,
        planner=planner,
        clock=clock,
        cancel_action=cancel_action,
        config=config,
    )
    return loop, clock, player, stt, tts, planner


def run_utterance(loop, clock):
    """wake -> one speech frame -> two silence frames (ends in SPEAKING)."""
    loop.feed(b"wake")
    clock.advance(20)
    loop.feed(b"speech one")
    clock.advance(20)
    loop.feed(b"silence")
    clock.advance(20)
    loop.feed(b"silence")


class HappyPathTests(unittest.TestCase):
    def test_wake_speech_and_read_back(self):
        loop, clock, player, stt, tts, planner = make_loop()
        self.assertEqual(loop.feed(b"wake"), LoopState.LISTENING)
        clock.advance(20)
        self.assertEqual(loop.feed(b"speech one"), LoopState.LISTENING)
        clock.advance(20)
        loop.feed(b"silence")
        clock.advance(20)
        self.assertEqual(loop.feed(b"silence"), LoopState.SPEAKING)
        self.assertEqual(planner.intents, ["open my mail"])
        self.assertEqual(tts.spoken, ["Done."])
        self.assertEqual(player.played, [b"AUDIO(Done.)"])
        self.assertEqual(loop.turns, 1)
        self.assertEqual(loop.errors, 0)
        self.assertIsNone(loop.last_error)

    def test_playback_end_returns_to_idle(self):
        loop, _, player, *_ = make_loop()
        run_utterance(loop, FakeClock())
        self.assertEqual(loop.state, LoopState.SPEAKING)
        player.finish()
        self.assertEqual(loop.feed(b"tick"), LoopState.IDLE)

    def test_wake_not_required_keeps_listening(self):
        loop, _, player, *_ = make_loop(config=OfflineLoopConfig(wake_required=False))
        self.assertEqual(loop.feed(b"speech one"), LoopState.LISTENING)
        self.assertEqual(loop.state, LoopState.LISTENING)
        player.finish()

    def test_silence_without_speech_returns_to_idle(self):
        loop, clock, *_ = make_loop()
        loop.feed(b"wake")
        clock.advance(20)
        loop.feed(b"silence")
        clock.advance(20)
        self.assertEqual(loop.feed(b"silence"), LoopState.IDLE)
        self.assertEqual(loop.errors, 0)


class BargeInTests(unittest.TestCase):
    def test_barge_in_cancels_read_back_and_action(self):
        cancelled: list[str] = []
        loop, clock, player, stt, tts, _ = make_loop(
            cancel_action=lambda: cancelled.append("cancel"), stay_playing=True
        )
        run_utterance(loop, clock)
        self.assertEqual(loop.state, LoopState.SPEAKING)
        self.assertTrue(player.is_playing())
        loop.enqueue("queued reply")
        clock.advance(200)  # past the grace window
        self.assertEqual(loop.feed(b"speech stop"), LoopState.INTERRUPTED)
        self.assertEqual(player.stops, 1)
        self.assertEqual(cancelled, ["cancel"])
        self.assertEqual(loop.queued, [])
        self.assertEqual(loop.barge_ins, 1)
        self.assertEqual(loop.errors, 0)

    def test_short_partial_does_not_barge(self):
        loop, clock, player, *_ = make_loop(
            config=OfflineLoopConfig(barge_min_chars=5), stay_playing=True, stt_text="ok"
        )
        run_utterance(loop, clock)
        clock.advance(200)
        self.assertEqual(loop.feed(b"speech stop"), LoopState.SPEAKING)
        self.assertEqual(player.stops, 0)
        self.assertEqual(loop.barge_ins, 0)

    def test_partial_inside_grace_does_not_barge(self):
        loop, clock, player, *_ = make_loop(stay_playing=True)
        run_utterance(loop, clock)
        clock.advance(50)  # grace is 150 ms
        self.assertEqual(loop.feed(b"speech stop"), LoopState.SPEAKING)
        self.assertEqual(player.stops, 0)
        clock.advance(200)
        self.assertEqual(loop.feed(b"speech stop"), LoopState.INTERRUPTED)
        self.assertEqual(player.stops, 1)

    def test_barge_during_action_cancels_and_suppresses_read_back(self):
        cancelled: list[str] = []

        class ReentrantPlanner:
            def __init__(self) -> None:
                self.loop = None
                self.state_seen = None

            def plan(self, intent: str) -> str:
                self.state_seen = self.loop.state
                self.loop.interrupt("never mind")
                return "should not be spoken"

        planner = ReentrantPlanner()
        loop, clock, player, stt, tts, _ = make_loop(
            cancel_action=lambda: cancelled.append("cancel"), planner=planner
        )
        planner.loop = loop
        run_utterance(loop, clock)
        self.assertEqual(planner.state_seen, LoopState.THINKING)
        self.assertEqual(loop.state, LoopState.INTERRUPTED)
        self.assertEqual(cancelled, ["cancel"])
        self.assertEqual(tts.spoken, [])
        self.assertEqual(player.played, [])
        self.assertEqual(loop.barge_ins, 1)

    def test_interrupt_is_noop_when_nothing_is_running(self):
        loop = OfflineVoiceLoop()
        self.assertFalse(loop.interrupt())
        self.assertEqual(loop.state, LoopState.IDLE)
        self.assertEqual(loop.barge_ins, 0)

    def test_interrupt_hook_failures_are_counted_not_raised(self):
        def broken():
            raise RuntimeError("executor gone")

        loop, clock, player, *_ = make_loop(cancel_action=broken, stay_playing=True)
        run_utterance(loop, clock)
        clock.advance(200)
        self.assertEqual(loop.feed(b"speech stop"), LoopState.INTERRUPTED)
        self.assertEqual(loop.errors, 1)
        self.assertIn("executor gone", loop.last_error)


class LatencyTests(unittest.TestCase):
    def test_p50_first_partial_under_500ms(self):
        clock = FakeClock()
        loop = OfflineVoiceLoop(
            wake=FakeWake(),
            vad=FakeVAD(),
            stt=FakeStreamingSTT(),
            tts=FakeTTS(),
            player=FakePlayer(),
            planner=FakePlanner(),
            clock=clock,
        )
        delays = [3, 5, 7, 9, 11] * 5  # 25 turns, median delay 7
        for delay in delays:
            loop.stt.delay_frames = delay
            clock.advance(20)
            loop.feed(b"wake")
            for _ in range(delay):
                clock.advance(20)
                loop.feed(b"speech")
            clock.advance(20)
            loop.feed(b"silence")
            clock.advance(20)
            loop.feed(b"silence")
            clock.advance(20)
            loop.feed(b"tick")  # SPEAKING -> IDLE (player completes instantly)

        expected = [(delay - 1) * 20 for delay in delays]
        self.assertEqual(loop.latency_samples_ms, expected)
        self.assertEqual(loop.p50_first_partial_ms, 120.0)
        self.assertLess(loop.p50_first_partial_ms, 500.0)

    def test_no_samples_means_no_median(self):
        loop = OfflineVoiceLoop()
        self.assertIsNone(loop.p50_first_partial_ms)
        self.assertEqual(loop.latency_samples_ms, [])

    def test_a_turn_past_max_turn_aborts_to_idle(self):
        clock = FakeClock()
        loop = OfflineVoiceLoop(
            wake=FakeWake(),
            vad=FakeVAD(),
            stt=FakeStreamingSTT(),
            tts=FakeTTS(),
            player=FakePlayer(),
            planner=FakePlanner(),
            clock=clock,
            config=OfflineLoopConfig(max_turn_ms=1000),
        )
        loop.feed(b"wake")
        clock.advance(1001)
        self.assertEqual(loop.feed(b"silence"), LoopState.IDLE)
        self.assertEqual(loop.errors, 0)


class StateMachineTests(unittest.TestCase):
    def test_state_machine_visits_every_state(self):
        loop, clock, player, *_ = make_loop(stay_playing=True)
        run_utterance(loop, clock)
        self.assertEqual(
            loop.state_history,
            [
                LoopState.IDLE,
                LoopState.LISTENING,
                LoopState.THINKING,
                LoopState.SPEAKING,
            ],
        )
        clock.advance(200)
        loop.feed(b"speech stop")
        self.assertEqual(
            loop.state_history,
            [
                LoopState.IDLE,
                LoopState.LISTENING,
                LoopState.THINKING,
                LoopState.SPEAKING,
                LoopState.INTERRUPTED,
            ],
        )
        clock.advance(20)
        loop.feed(b"silence")
        self.assertEqual(loop.state_history[-1], LoopState.LISTENING)
        self.assertEqual(loop.state, LoopState.LISTENING)

    def test_history_is_a_copy(self):
        loop = OfflineVoiceLoop()
        loop.state_history.append(LoopState.SPEAKING)
        self.assertEqual(loop.state_history, [LoopState.IDLE])


class UnavailableTests(unittest.TestCase):
    def test_default_backends_are_honestly_unavailable(self):
        loop = OfflineVoiceLoop()
        self.assertEqual(loop.feed(b"anything"), LoopState.IDLE)
        self.assertEqual(loop.errors, 1)
        self.assertIn("wake-word", loop.last_error)
        self.assertEqual(loop.state_history, [LoopState.IDLE])

    def test_missing_stt_surfaces_the_install_hint(self):
        loop = OfflineVoiceLoop(
            vad=EnergyVAD(threshold=0), config=OfflineLoopConfig(wake_required=False)
        )
        loop.feed(b"\x01\x00")
        self.assertEqual(loop.errors, 1)
        self.assertIn("streaming STT", loop.last_error)
        self.assertIn("dirgha-savvy[voice-local]", loop.last_error)

    def test_null_backends_raise_with_hints(self):
        with self.assertRaises(VoiceBackendError) as caught:
            NullStreamingSTT().feed(b"")
        self.assertIn("dirgha-savvy[voice-local]", str(caught.exception))
        with self.assertRaises(VoiceBackendError) as caught:
            NullTTS().synthesize("hello")
        self.assertIn("inject a synthesizer", str(caught.exception))

    def test_energy_vad_detects_loud_and_ignores_silence(self):
        vad = EnergyVAD(threshold=500)
        loud = array.array("h", [1000, -1200, 900]).tobytes()
        quiet = array.array("h", [10, -20, 30]).tobytes()
        self.assertTrue(vad.is_speech(loud))
        self.assertFalse(vad.is_speech(quiet))
        self.assertFalse(vad.is_speech(b""))
        self.assertFalse(vad.is_speech(b"\x01"))  # odd trailing byte ignored
        with self.assertRaises(ValueError):
            EnergyVAD(threshold=-1)


class LocalAdapterTests(unittest.TestCase):
    def test_catalog_only_names_local_modules(self):
        self.assertEqual({entry[0] for entry in LOCAL_ADAPTERS.values()}, {"savvy.voice_local"})

    def test_unknown_adapter_lists_choices(self):
        with self.assertRaises(VoiceBackendError) as caught:
            load_local_adapter("vad", "magic")
        self.assertIn("unknown local adapter", str(caught.exception))
        self.assertIn("stt/faster-whisper", str(caught.exception))

    def test_availability_is_a_bool_map(self):
        report = local_voice_available()
        self.assertEqual(
            set(report), {"faster_whisper", "openwakeword", "transformers", "piper"}
        )
        self.assertTrue(all(isinstance(value, bool) for value in report.values()))

    def test_local_adapter_keeps_the_licence_guard(self):
        with self.assertRaises(ValueError):
            load_local_adapter("tts", "phonon-31m", model_id="gradium/phonon-40m-multilingual")


class NoNetworkTests(unittest.TestCase):
    def test_full_turn_opens_no_socket(self):
        loop, clock, player, *_ = make_loop(stay_playing=True)

        def refuse(*args, **kwargs):
            raise AssertionError("network call attempted")

        with mock.patch.object(socket, "socket", refuse), mock.patch.object(
            socket, "create_connection", refuse
        ), mock.patch.object(socket, "getaddrinfo", refuse):
            run_utterance(loop, clock)
            clock.advance(200)
            loop.feed(b"speech stop")
            clock.advance(20)
            loop.feed(b"silence")
            loop.close()
        self.assertEqual(loop.errors, 0)

    def test_module_source_imports_no_network_client(self):
        source = MODULE.read_text(encoding="utf-8")
        mods = {
            match.group(1).split(".")[0]
            for match in re.finditer(
                r"^\s*(?:import|from)\s+([a-zA-Z_][\w.]*)", source, re.MULTILINE
            )
        }
        self.assertEqual(mods & FORBIDDEN_IMPORTS, set())
        self.assertNotIn("urlopen", source)

    def test_import_adds_no_network_or_media_modules(self):
        code = (
            "import sys\n"
            "before = set(sys.modules)\n"
            "import savvy.voice_offline\n"
            f"banned = {list(BANNED_MODULES + HEAVY_MODULES)!r}\n"
            "new = set(sys.modules) - before\n"
            "print(','.join(sorted(n for n in banned if n in new)))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "eagerly imported modules found")

    def test_local_adapter_imports_are_lazy(self):
        code = (
            "import sys\n"
            "from savvy.voice_offline import load_local_adapter\n"
            "adapter = load_local_adapter('stt', 'faster-whisper')\n"
            "print(type(adapter).__name__)\n"
            "print(','.join(n for n in ('faster_whisper', 'torch') if n in sys.modules))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["FasterWhisperSTT", ""])


class CleanupTests(unittest.TestCase):
    def test_close_stops_playback_and_is_idempotent(self):
        loop, clock, player, stt, *_ = make_loop(stay_playing=True)
        run_utterance(loop, clock)
        self.assertEqual(loop.state, LoopState.SPEAKING)
        self.assertTrue(player.is_playing())
        loop.enqueue("later")
        loop.close()
        self.assertTrue(loop.closed)
        self.assertFalse(player.is_playing())
        self.assertEqual(player.stops, 1)
        self.assertEqual(loop.queued, [])
        self.assertEqual(loop.state, LoopState.IDLE)
        stops = player.stops
        loop.close()
        self.assertEqual(player.stops, stops)
        with self.assertRaises(RuntimeError):
            loop.feed(b"wake")

    def test_close_swallows_player_failure(self):
        class BrokenPlayer(FakePlayer):
            def stop(self) -> None:
                raise RuntimeError("speaker gone")

        loop = OfflineVoiceLoop(player=BrokenPlayer(stay_playing=True))
        loop.player.play(b"audio")
        loop.close()  # never raises
        self.assertTrue(loop.closed)

    def test_context_manager_closes(self):
        with OfflineVoiceLoop() as loop:
            self.assertFalse(loop.closed)
        self.assertTrue(loop.closed)


if __name__ == "__main__":
    unittest.main()
