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

WIDTH = HEIGHT = 128
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def gray(value: int, *, second_block: bool = False) -> bytes:
    data = bytearray(bytes([value]) * (WIDTH * HEIGHT))
    if second_block:
        data[0] = 255
        data[64] = 255
    return bytes(data)


class SeqObserver:
    width = WIDTH
    height = HEIGHT

    def __init__(self, frames):
        self.frames = list(frames)
        self.calls = 0

    def observe(self):
        index = min(self.calls, len(self.frames) - 1)
        self.calls += 1
        frame = self.frames[index]
        return Observation(frame=frame, width=WIDTH, height=HEIGHT, changed=[],
                           elements=[], frame_sha256=hashlib.sha256(frame).hexdigest())


class CountingObserver:
    width, height = WIDTH, HEIGHT

    def __init__(self):
        self.calls = 0

    def observe(self):
        self.calls += 1
        frame = gray(self.calls % 256, second_block=(self.calls % 2 == 0))
        return Observation(frame=frame, width=WIDTH, height=HEIGHT, changed=[],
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
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def latest(self):
        return self._latest

    def wait_next(self, timeout=None):
        if not self.queue:
            return None
        self._latest = self.queue.pop(0)
        return self._latest


class FakeActuator:
    def __init__(self):
        self.calls = []

    def act(self, action, element, point, width=1080, height=2400, approved=False, **kwargs):
        self.calls.append(action)
        return ActOutcome(status="executed", action=action, command=action.kind,
                          receipt_hash="f" * 64, reason="dispatched")


class FakeOverlay:
    def __init__(self):
        self.verdicts = []

    def set_verdict(self, verdict, action=None):
        self.verdicts.append((verdict, action))


def fresh_event(seq, frame, timestamp=None):
    return FrameEvent(
        seq=seq, timestamp=time.monotonic() if timestamp is None else timestamp,
        frame=frame, changed_regions=() if seq == 1 else ((0, 0),),
        digest=hashlib.sha256(frame).hexdigest(), width=WIDTH, height=HEIGHT,
        elements=(Element(ref=1, source="pixel", role="screen", name="screen",
                          bounds=(0, 0, WIDTH, HEIGHT), enabled=True, score=1.0),))


class LoopbackFrameSourceTests(unittest.TestCase):
    def test_change_gated_emission(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(0), gray(0), gray(0), gray(255)]), fps=4.0,
            screen_diff_threshold=0, ring_size=4, clock=lambda: 10.0)
        first = source.poll_once()
        self.assertEqual(first.seq, 1)
        self.assertEqual(first.changed_regions, ())
        self.assertIsNone(source.poll_once())
        self.assertIsNone(source.poll_once())
        changed = source.poll_once()
        self.assertEqual(changed.seq, 2)
        self.assertIn((0, 0), changed.changed_regions)
        self.assertEqual(source.latest().seq, 2)

    def test_threshold_requires_more_than_threshold_blocks(self):
        base = gray(0)
        one = bytearray(base)
        one[0] = 255
        two = bytearray(one)
        two[64] = 255
        source = LoopbackFrameSource(
            SeqObserver([base, bytes(one), bytes(two)]), fps=4.0,
            screen_diff_threshold=1, clock=lambda: 1.0)
        self.assertIsNotNone(source.poll_once())
        self.assertIsNone(source.poll_once())
        emitted = source.poll_once()
        self.assertEqual(len(emitted.changed_regions), 2)

    def test_burst_coalesces_newest_frame_wins(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(0), gray(10), gray(20), gray(30)]), fps=4.0,
            screen_diff_threshold=0, clock=lambda: 1.0)
        for seq in range(1, 5):
            self.assertEqual(source.poll_once().seq, seq)
        self.assertEqual(source.wait_next(timeout=0.05).seq, 4)
        self.assertIsNone(source.wait_next(timeout=0.01))

    def test_ring_buffer_and_step_history_are_bounded(self):
        source = LoopbackFrameSource(
            SeqObserver([gray(i) for i in range(6)]), fps=4.0,
            screen_diff_threshold=0, ring_size=3, history_size=2, clock=lambda: 1.0)
        for _ in range(6):
            source.poll_once()
        self.assertEqual([e.seq for e in source.recent_frames()], [4, 5, 6])
        for i in range(4):
            source.record_step({"step": i})
        self.assertEqual([s["step"] for s in source.recent_steps()], [2, 3])

    def test_stop_drains_and_joins_within_budget(self):
        source = LoopbackFrameSource(CountingObserver(), fps=20.0)
        source.start()
        deadline = time.monotonic() + 2.0
        while source.latest() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(source.latest())
        started = time.monotonic()
        source.stop()
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(source.running)
        self.assertIsInstance(list(source.events()), list)
        self.assertLess(time.monotonic() - started, 0.5)  # list() drained promptly


class AudioTokensTests(unittest.TestCase):
    def test_bounded_text_only_no_audio_retention(self):
        tokens = AudioTokens(max_segments=2, max_chars=30, clock=lambda: 1.0)
        segment = tokens.add({"type": "transcript", "text": "open settings",
                              "audio": b"\x00\x01PCM-SECRET"}, timestamp=4.0)
        self.assertEqual(segment.text, "open settings")
        self.assertIsNone(tokens.add(b"\x00\x01raw-audio"))
        self.assertNotIn("PCM-SECRET", repr(tokens.segments()))
        self.assertFalse(hasattr(segment, "audio"))
        tokens.add("second message", timestamp=5.0)
        tokens.add("third message", timestamp=3.0)
        segments = tokens.segments()
        self.assertEqual([s.text for s in segments], ["second message", "third message"])
        self.assertEqual([s.timestamp for s in segments], sorted(s.timestamp for s in segments))
        self.assertGreaterEqual(segments[-1].timestamp, 5.0)
        self.assertLessEqual(sum(len(s.text) for s in segments), 30)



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
        stream = FakeStream([fresh_event(1, PNG), fresh_event(2, PNG)])
        observer = ExplodingObserver()
        tokens = AudioTokens(clock=lambda: 1.0)
        tokens.add("open settings", timestamp=1.0)
        transport = ScriptedTransport([
            click_reply(100, 100, "click settings"),
            "Thought: done.\nAction: finished(content='Opened settings')",
        ])
        loop = NativeLoop(
            receipts=self.receipts, transport=transport, model="ui-tars-1.5-7b",
            observer=observer, mode="dry-run", perception_stream=stream,
            audio_tokens=tokens)
        result = loop.run("Open settings")
        self.assertEqual(result.status, "done")
        self.assertEqual([step.status for step in result.steps], ["dry_run", "done"])
        self.assertEqual(observer.calls, 0)
        self.assertTrue(stream.started and stream.stopped)
        self.assertEqual(result.steps[0].observation_sha256,
                         hashlib.sha256(PNG).hexdigest())
        first_prompt = str(transport.calls[0][0]["content"])
        self.assertIn("Spoken input", first_prompt)
        self.assertIn("open settings", first_prompt)
        self.assertIn("stream.event", self._receipt_kinds())
        self.assertIn("native.done", self._receipt_kinds())
        raw = self.receipts_path.read_text()
        self.assertIn(hashlib.sha256(PNG).hexdigest(), raw)
        self.assertNotIn("iVBORw0KGgo", raw)

    def test_stale_stream_fails_closed_before_model(self):
        stream = FakeStream([
            fresh_event(1, PNG, timestamp=time.monotonic() - 5.0)])
        overlay = FakeOverlay()
        transport = ScriptedTransport([click_reply()])
        loop = NativeLoop(
            receipts=self.receipts, transport=transport, model="ui-tars-1.5-7b",
            observer=ExplodingObserver(), mode="dry-run",
            perception_stream=stream, staleness_budget=1.0, overlay=overlay)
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
            def complete(self, messages):
                stream._latest = FrameEvent(
                    seq=event.seq, timestamp=time.monotonic() - 5.0,
                    frame=event.frame, changed_regions=event.changed_regions,
                    digest=event.digest, width=WIDTH, height=HEIGHT)
                return click_reply()

        actuator, overlay = FakeActuator(), FakeOverlay()
        loop = NativeLoop(
            receipts=self.receipts, transport=AgingTransport(),
            model="ui-tars-1.5-7b", observer=ExplodingObserver(), mode="live",
            actuator=actuator, perception_stream=stream, staleness_budget=1.0,
            overlay=overlay)
        result = loop.run("click")
        self.assertEqual(result.status, "stream_stale")
        self.assertEqual(result.steps[0].status, "stream_stale")
        self.assertEqual(actuator.calls, [])
        self.assertEqual(overlay.verdicts[-1][0], "STREAM_STALE")
        self.assertIn("stream.stale", self._receipt_kinds())

    def test_recorded_stream_trace_replays_with_same_digests(self):
        def run_once(path):
            events = [fresh_event(1, PNG, timestamp=1.0),
                      fresh_event(2, PNG, timestamp=2.0)]
            loop = NativeLoop(
                receipts=ReceiptLog(path), model="ui-tars-1.5-7b",
                transport=ScriptedTransport([
                    click_reply(100, 100),
                    "Thought: done.\nAction: finished(content='ok')"]),
                observer=ExplodingObserver(), mode="dry-run",
                perception_stream=FakeStream(events), staleness_budget=10_000.0)
            return [(s.observation_sha256, s.status) for s in loop.run("click").steps]

        self.assertEqual(run_once(self.tmp / "a.jsonl"), run_once(self.tmp / "b.jsonl"))


if __name__ == "__main__":
    unittest.main()
