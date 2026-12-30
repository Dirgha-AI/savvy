"""Tests for savvy.perception_stream and the stream-driven native loop."""
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.native_loop import NativeLoop, ScriptedTransport  # noqa: E402
from savvy.observe import Observation  # noqa: E402
from savvy.perception_stream import (  # noqa: E402
    AudioTokens,
    FrameEvent,
    LoopbackFrameSource,
)
from savvy.receipts import ReceiptLog  # noqa: E402

WIDTH = 128
HEIGHT = 128
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def gray(value: int, *, second_block: bool = False) -> bytes:
    data = bytearray(bytes([value]) * (WIDTH * HEIGHT))
    if second_block:
        data[0] = 255
        data[64] = 255
    return bytes(data)


class SeqObserver:
    """Return a scripted frame sequence; repeats the last frame when exhausted."""

    width = WIDTH
    height = HEIGHT

    def __init__(self, frames):
        self.frames = list(frames)
        self.calls = 0

    def observe(self):
        index = min(self.calls, len(self.frames) - 1)
        self.calls += 1
        frame = self.frames[index]
        return Observation(
            frame=frame, width=WIDTH, height=HEIGHT, changed=[],
            elements=[], frame_sha256=hashlib.sha256(frame).hexdigest())


class CountingObserver:
    """Emit a different frame every call so every poll is a change."""

    width = WIDTH
    height = HEIGHT

    def __init__(self):
        self.calls = 0

    def observe(self):
        self.calls += 1
        value = self.calls % 256
        frame = gray(value, second_block=(self.calls % 2 == 0))
        return Observation(
            frame=frame, width=WIDTH, height=HEIGHT, changed=[],
            elements=[], frame_sha256=hashlib.sha256(frame).hexdigest())


class ExplodingObserver:
    width = WIDTH
    height = HEIGHT

    def __init__(self):
        self.calls = 0

    def observe(self):
        self.calls += 1
        raise AssertionError("screenshot observer must not be used with a stream")


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


class FakeStream:
    def __init__(self, events):
        self.queue = list(events)
        self._latest = None
        self.started = False
        self.stopped = False
        self.latest_calls = 0

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def latest(self):
        self.latest_calls += 1
        return self._latest

    def wait_next(self, timeout=None):
        if not self.queue:
            return None
        event = self.queue.pop(0)
        self._latest = event
        return event

    def events(self):
        while self.queue:
            event = self.queue.pop(0)
            self._latest = event
            yield event


class FakeActuator:
    def __init__(self):
        self.calls = []

    def act(self, action, element, point, width=1080, height=2400,
            approved=False, **kwargs):
        self.calls.append(action)
        return ActOutcome(status="executed", action=action,
                          command=f"{action.kind} {action.target}".strip(),
                          receipt_hash="f" * 64, reason="dispatched")


class FakeOverlay:
    def __init__(self):
        self.verdicts = []

    def set_verdict(self, verdict, action=None):
        self.verdicts.append((verdict, action))


def fresh_event(seq, frame, width=128, height=128, timestamp=None):
    return FrameEvent(
        seq=seq,
        timestamp=time.monotonic() if timestamp is None else timestamp,
        frame=frame,
        changed_regions=() if seq == 1 else ((0, 0),),
        digest=hashlib.sha256(frame).hexdigest(),
        width=width,
        height=height,
        elements=(Element(ref=1, source="pixel", role="screen", name="screen",
                          bounds=(0, 0, width, height), enabled=True,
                          score=1.0),),
    )


class LoopbackFrameSourceTests(unittest.TestCase):
    def test_change_gated_emission(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(0), gray(0), gray(0), gray(255)]),
            fps=4.0, screen_diff_threshold=0, ring_size=4,
            clock=lambda: 10.0)
        first = source.poll_once()
        self.assertIsNotNone(first)
        self.assertEqual(first.seq, 1)
        self.assertEqual(first.changed_regions, ())
        self.assertIsNone(source.poll_once())
        self.assertIsNone(source.poll_once())
        changed = source.poll_once()
        self.assertIsNotNone(changed)
        self.assertEqual(changed.seq, 2)
        self.assertIn((0, 0), changed.changed_regions)
        self.assertEqual(source.latest().seq, 2)

    def test_threshold_requires_more_than_threshold_blocks(self):
        base = gray(0)
        one_block = bytearray(base)
        one_block[0] = 255
        two_blocks = bytearray(one_block)
        two_blocks[64] = 255
        source = LoopbackFrameSource(
            SeqObserver([base, bytes(one_block), bytes(two_blocks)]),
            fps=4.0, screen_diff_threshold=1, clock=lambda: 1.0)
        self.assertIsNotNone(source.poll_once())
        single_block = source.poll_once()
        self.assertIsNone(single_block)
        two_blocks = source.poll_once()
        self.assertIsNotNone(two_blocks)
        self.assertEqual(len(two_blocks.changed_regions), 2)

    def test_unchanged_poll_refreshes_liveness_timestamp(self):
        now = {"t": 1.0}
        source = LoopbackFrameSource(
            SeqObserver([gray(0)]), fps=4.0,
            clock=lambda: now["t"])
        first = source.poll_once()
        self.assertEqual(first.timestamp, 1.0)
        now["t"] = 3.0
        self.assertIsNone(source.poll_once())
        self.assertEqual(source.latest().timestamp, 3.0)
        self.assertEqual(source.latest().seq, 1)

    def test_burst_coalesces_newest_frame_wins(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(0), gray(10), gray(20), gray(30)]),
            fps=4.0, screen_diff_threshold=0, clock=lambda: 1.0)
        self.assertEqual(source.poll_once().seq, 1)
        self.assertEqual(source.poll_once().seq, 2)
        self.assertEqual(source.poll_once().seq, 3)
        self.assertEqual(source.poll_once().seq, 4)
        newest = source.wait_next(timeout=0.05)
        self.assertEqual(newest.seq, 4)
        self.assertIsNone(source.wait_next(timeout=0.01))

    def test_ring_buffer_and_step_history_are_bounded(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(i) for i in range(6)]),
            fps=4.0, screen_diff_threshold=0, ring_size=3,
            history_size=2, clock=lambda: 1.0)
        for _ in range(6):
            source.poll_once()
        recent = source.recent_frames()
        self.assertEqual([event.seq for event in recent], [4, 5, 6])
        for i in range(4):
            source.record_step({"step": i})
        steps = source.recent_steps()
        self.assertEqual([step["step"] for step in steps], [2, 3])

    def test_fps_floor_is_one(self):
        source = LoopbackFrameSource(SeqObserver([gray(0)]), fps=0.1)
        self.assertEqual(source.fps, 1.0)
        self.assertEqual(source.interval, 1.0)

    def test_stop_drains_and_joins_within_budget(self):
        source = LoopbackFrameSource(CountingObserver(), fps=20.0)
        source.start()
        deadline = time.monotonic() + 2.0
        while source.latest() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(source.latest())
        started = time.monotonic()
        source.stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        self.assertFalse(source.running)
        drained = list(source.events())
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsInstance(drained, list)


class AudioTokensTests(unittest.TestCase):
    def test_bounded_text_only_no_audio_retention(self):
        tokens = AudioTokens(max_segments=2, max_chars=30, clock=lambda: 1.0)
        segment = tokens.add(
            {"type": "transcript", "text": "open settings",
             "audio": b"\x00\x01PCM-SECRET"},
            timestamp=4.0)
        self.assertEqual(segment.text, "open settings")
        self.assertIsNone(tokens.add(b"\x00\x01raw-audio"))
        self.assertNotIn("PCM-SECRET", repr(tokens.segments()))
        self.assertFalse(hasattr(segment, "audio"))
        tokens.add("second message", timestamp=5.0)
        tokens.add("third message", timestamp=3.0)
        segments = tokens.segments()
        self.assertEqual(len(segments), 2)
        self.assertEqual([s.text for s in segments],
                         ["second message", "third message"])
        timestamps = [s.timestamp for s in segments]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertGreaterEqual(segments[-1].timestamp, 5.0)
        self.assertLessEqual(sum(len(s.text) for s in segments), 30)

    def test_context_text_is_bounded_and_empty_without_segments(self):
        tokens = AudioTokens(max_chars=10)
        self.assertEqual(tokens.context_text(), "")
        tokens.add("a very long transcript segment", timestamp=2.0)
        text = tokens.context_text()
        self.assertIn("[2.00]", text)
        self.assertLessEqual(len(tokens.segments()[0].text), 10)
        self.assertEqual(len(tokens), 1)


class StreamLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts_path = self.tmp / "receipts.jsonl"
        self.receipts = ReceiptLog(self.receipts_path)

    def _receipt_kinds(self):
        return [json.loads(line)["kind"]
                for line in self.receipts_path.read_text().splitlines()]

    def test_stream_drives_steps_without_screenshot_observer(self):
        stream = FakeStream([
            fresh_event(1, PNG),
            fresh_event(2, PNG),
        ])
        observer = ExplodingObserver()
        tokens = AudioTokens(clock=lambda: 1.0)
        tokens.add("open settings", timestamp=1.0)
        transport = ScriptedTransport([
            click_reply(100, 100, "click settings"),
            "Thought: done.\nAction: finished(content='Opened settings')",
        ])
        loop = NativeLoop(
            receipts=self.receipts, transport=transport,
            model="ui-tars-1.5-7b", observer=observer, mode="dry-run",
            perception_stream=stream, audio_tokens=tokens)
        result = loop.run("Open settings")
        self.assertEqual(result.status, "done")
        self.assertEqual([step.status for step in result.steps],
                         ["dry_run", "done"])
        self.assertEqual(observer.calls, 0)
        self.assertTrue(stream.started)
        self.assertTrue(stream.stopped)
        self.assertEqual(result.steps[0].observation_sha256,
                         hashlib.sha256(PNG).hexdigest())
        self.assertIn("Spoken input", str(transport.calls[0][0]["content"]))
        self.assertIn("open settings", str(transport.calls[0][0]["content"]))
        kinds = self._receipt_kinds()
        self.assertIn("stream.event", kinds)
        self.assertIn("native.done", kinds)
        raw = self.receipts_path.read_text()
        self.assertIn(hashlib.sha256(PNG).hexdigest(), raw)
        self.assertNotIn("iVBORw0KGgo", raw)

    def test_stale_stream_fails_closed_before_model(self):
        stale = fresh_event(1, PNG, timestamp=time.monotonic() - 5.0)
        stream = FakeStream([stale])
        overlay = FakeOverlay()
        transport = ScriptedTransport([click_reply()])
        loop = NativeLoop(
            receipts=self.receipts, transport=transport,
            model="ui-tars-1.5-7b", observer=ExplodingObserver(),
            mode="dry-run", perception_stream=stream,
            staleness_budget=1.0, overlay=overlay)
        result = loop.run("click")
        self.assertEqual(result.status, "stream_stale")
        self.assertEqual(transport.calls, [])
        self.assertTrue(stream.stopped)
        self.assertEqual(overlay.verdicts[0][0], "STREAM_STALE")
        self.assertIn("stream.stale", self._receipt_kinds())

    def test_stale_before_dispatch_records_step_and_blocks_action(self):
        event = fresh_event(1, PNG)
        stream = FakeStream([event])

        class AgingTransport:
            def __init__(self):
                self.calls = 0

            def complete(self, messages):
                self.calls += 1
                stream._latest = FrameEvent(
                    seq=event.seq,
                    timestamp=time.monotonic() - 5.0,
                    frame=event.frame,
                    changed_regions=event.changed_regions,
                    digest=event.digest,
                    width=event.width,
                    height=event.height)
                return click_reply()

        transport = AgingTransport()
        actuator = FakeActuator()
        overlay = FakeOverlay()
        loop = NativeLoop(
            receipts=self.receipts, transport=transport,
            model="ui-tars-1.5-7b", observer=ExplodingObserver(),
            mode="live", actuator=actuator, perception_stream=stream,
            staleness_budget=1.0, overlay=overlay)
        result = loop.run("click")
        self.assertEqual(result.status, "stream_stale")
        self.assertEqual(result.steps[0].status, "stream_stale")
        self.assertEqual(actuator.calls, [])
        self.assertEqual(overlay.verdicts[-1][0], "STREAM_STALE")
        self.assertIn("stream.stale", self._receipt_kinds())

    def test_recorded_stream_trace_replays_with_same_digests(self):
        def run_once(path):
            receipts = ReceiptLog(path)
            transport = ScriptedTransport([
                click_reply(100, 100),
                "Thought: done.\nAction: finished(content='ok')",
            ])
            loop = NativeLoop(
                receipts=receipts, transport=transport,
                model="ui-tars-1.5-7b", observer=ExplodingObserver(),
                mode="dry-run",
                perception_stream=FakeStream([
                    fresh_event(1, PNG, timestamp=1.0),
                    fresh_event(2, PNG, timestamp=2.0),
                ]),
                staleness_budget=10_000.0)
            return loop.run("click").steps

        steps_a = run_once(self.tmp / "a.jsonl")
        steps_b = run_once(self.tmp / "b.jsonl")
        self.assertEqual([s.observation_sha256 for s in steps_a],
                         [s.observation_sha256 for s in steps_b])
        self.assertEqual([s.status for s in steps_a],
                         [s.status for s in steps_b])


if __name__ == "__main__":
    unittest.main()
