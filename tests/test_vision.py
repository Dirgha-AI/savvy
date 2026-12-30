"""Hermetic P-06 tests: icon/OCR parsing, set-of-marks, and NativeLoop wiring."""
import base64
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import VisionObserver  # noqa: E402
from savvy.vision import ScreenParser, SetOfMarks, SoMPolicy, VisionElement  # noqa: E402
from savvy.native_actions import parse_native_action  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop, ScriptedTransport, StaticObserver, StepRecord, build_native_messages,
)
from savvy.model_profiles import get_profile  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402


def png(width=200, height=100):
    # Header is enough for the stdlib size reader; real pixel painting is optional.
    return (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + int(width).to_bytes(4, "big") + int(height).to_bytes(4, "big")
            + b"\x08\x02\x00\x00\x00" + b"\x00" * 4)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Detect:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def read(self, frame):
        self.calls += 1
        return self.rows


class Icons(Detect):
    def detect(self, frame):
        self.calls += 1
        return self.rows


class RawObserver(StaticObserver):
    def __init__(self, frame, **kwargs):
        super().__init__(width=200, height=100, frame=frame, **kwargs)


class ImagePlug:
    def __init__(self):
        self.calls = []

    def mark(self, frame, elements):
        self.calls.append((frame, tuple(elements)))
        return frame + b"boxed"


class ParserTests(unittest.TestCase):
    def test_ocr_and_icons_fused_and_sorted(self):
        ocr = Detect([
            {"text": "Trash", "bounds": [20, 70, 30, 80]},
            {"text": "Save", "bounds": [11, 11, 49, 29], "confidence": 0.8}])
        icons = Icons([{"label": "button", "bounds": [10, 10, 50, 30], "confidence": 0.7}])
        parsed = ScreenParser(icons=icons, ocr=ocr).parse(
            png(), 200, 100, frame_sha256=sha(png()))
        self.assertEqual([(e.id, e.bounds, e.sources) for e in parsed.elements], [
            ("e1", (10, 10, 50, 30), ("icon",)), ("e2", (20, 70, 30, 80), ("ocr",))])
        self.assertEqual(parsed.candidate_count, 3)
        self.assertEqual(parsed.dropped_count, 1)
        self.assertEqual(parsed.elements[0].center, (30, 20))
        self.assertEqual(parsed.elements[0].xywh, (10, 10, 41, 21))

    def test_input_order_does_not_change_ids(self):
        rows = [{"text": "a", "bounds": [40, 0, 50, 10]},
                {"text": "b", "bounds": [1, 1, 20, 10]}]
        a = ScreenParser(ocr=Detect(rows)).parse(png(), 200, 100, frame_sha256=sha(png()))
        b = ScreenParser(ocr=Detect(list(reversed(rows)))).parse(
            png(), 200, 100, frame_sha256=sha(png()))
        self.assertEqual(a.elements, b.elements)

    def test_invalid_engine_contracts_fall_to_caller_not_empty_screen(self):
        bad = [{"bounds": [1, 2]}, {"bounds": [1, 2, 0, 3], "text": "x"},
               {"bounds": [1, 2, 3, 4], "text": "x", "extra": 1},
               {"bounds": [1, 2, 3, 4], "text": "x", "confidence": 2},
               {"bounds": [1, 2, 3, 4], "text": "x", "confidence": True},
               {"bounds": [True, 2, 3, 4], "text": "x"},
               {"bounds": [0, 0, 2**54, 4], "text": "x"},
               {"bounds": [1, 2, 3, 4], "text": "x\n"}, "not a mapping", {}]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                ScreenParser(ocr=Detect([value])).parse(png(), 200, 100, frame_sha256=sha(png()))
        with self.assertRaises(ValueError):
            ScreenParser(ocr=Detect(None)).parse(png(), 200, 100, frame_sha256=sha(png()))

    def test_missing_engine_is_not_an_empty_detection(self):
        with self.assertRaises(ValueError):
            ScreenParser()
        with self.assertRaises(ValueError):
            ScreenParser(ocr=None, allow_legacy_text=True).parse(
                png(), 200, 100, frame_sha256=sha(png()))

    def test_dropped_boxes_and_timing_are_bounded(self):
        parser = ScreenParser(ocr=Detect([
            {"text": "zero", "bounds": [3, 3, 3, 3]},
            {"text": "outside", "bounds": [201, 20, 300, 40]},
            {"text": "ok", "bounds": [2, 2, 4, 4]}]))
        parsed = parser.parse(png(), 200, 100, frame_sha256=sha(png()),
                              timings_ms={"icon": 0, "ocr": 1.5})
        self.assertEqual(parsed.dropped_count, 2)
        self.assertEqual(parsed.engine_timings_ms, {"icon": 0.0, "ocr": 1.5})
        for bad in ({"other": 1}, {"ocr": -1}, {"ocr": True}, {"ocr": 600001}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parser.parse(png(), 200, 100, frame_sha256=sha(png()), timings_ms=bad)

    def test_legacy_caption_hook_is_bounded_and_explicit(self):
        parser = ScreenParser(ocr=Detect([]), allow_legacy_text=True)
        parsed = parser.parse(png(), 200, 100, frame_sha256=sha(png()),
                              legacy_text="10,20: Field" + "\n" * 100,
                              screen_origin=(2, 3))
        self.assertEqual(len(parsed.elements), 1)
        self.assertEqual(parsed.elements[0].bounds, (12, 11, 41, 23))
        with self.assertRaises(ValueError):
            parser.parse(png(), 200, 100, frame_sha256=sha(png()), legacy_text="x" * 4097)
        parser = ScreenParser(ocr=Detect([]))
        with self.assertRaises(ValueError):
            parser.parse(png(), 200, 100, frame_sha256=sha(png()), legacy_text="1,1: x")


class MarkTests(unittest.TestCase):
    def setUp(self):
        with self.assertRaises(ValueError):
            ScreenParser(ocr=Detect([])).parse(png(), 200, 100, frame_sha256="bad")
        self.parsed = ScreenParser(ocr=Detect([
            {"text": "Field 'quoted'", "bounds": [2, 2, 14, 19]},
            {"label": "save", "bounds": [50, 70, 70, 90]},
        ])).parse(png(), 200, 100, frame_sha256=sha(png()))

    def test_prompt_image_pair_and_source_binding(self):
        plug = ImagePlug()
        marks = SetOfMarks(plug).render(self.parsed, png(), hash_fn=sha)
        self.assertEqual(marks.source_frame_sha256, sha(png()))
        self.assertEqual(marks.image_sha256, sha(png() + b"boxed"))
        self.assertEqual(marks.elements, tuple(self.parsed.elements))
        self.assertIn("bounds=(2, 2, 14, 19)", marks.prompt)
        self.assertNotIn("point=(x,y)", marks.prompt)
        self.assertIn("unverified", marks.prompt)
        self.assertEqual(len(plug.calls), 1)
        with self.assertRaises(ValueError):
            SetOfMarks(plug).render(self.parsed, b"different", hash_fn=sha)
        with self.assertRaises(ValueError):
            marks = SetOfMarks(plug).render(self.parsed, png(), hash_fn=lambda _: "f" * 64)

    def test_display_cap_keeps_prompt_image_and_action_ids_identical(self):
        from savvy.vision import ScreenParse
        elements = tuple(VisionElement(f"e{i}", (1, 1, 2, 2), ("ocr",), text=str(i))
                         for i in range(1, 61))
        parsed = ScreenParse(self.parsed.frame_sha256, 200, 100, elements, 60, 0)
        plug = ImagePlug()
        policy = SoMPolicy(maximum_elements=20, maximum_shown=10)
        marked = SetOfMarks(plug, policy=policy).render(parsed, png(), hash_fn=sha)
        self.assertEqual(marked.elements, elements[:10])
        self.assertEqual(plug.calls[0][1], elements[:10])
        self.assertIn("e10 ", marked.prompt)
        self.assertNotIn("e11 ", marked.prompt)

    def test_separator_stays_unnumberable_and_deterministic(self):
        policy = SoMPolicy(separator_probability=1, seed=17)
        elements = [VisionElement("e1", (1, 1, 2, 4), ("ocr",)),
                    VisionElement("e2", (10, 10, 12, 14), ("ocr",))]
        parsed = ScreenParser(ocr=Detect([])).parse(png(), 200, 100, frame_sha256=sha(png()))
        parsed = type(parsed)(parsed.frame_sha256, 200, 100, tuple(elements), 2, 0)
        marks = SetOfMarks(ImagePlug(), policy=policy).render(parsed, png(), hash_fn=sha)
        self.assertEqual(marks.prompt.count(policy.separator_line), 1)
        self.assertNotIn("element=", marks.prompt)
        self.assertEqual(marks, SetOfMarks(ImagePlug(), policy=policy).render(
            parsed, png(), hash_fn=sha))

    def test_same_frame_mark_resolution_and_containment(self):
        for value in ("click(element='e1')", "click('e1')",
                      "click(start_box='<|box_start|>(20,100)<|box_end|>', element='e1')"):
            with self.subTest(value=value):
                action = parse_native_action(value, width=200, height=100, marks=self.parsed.elements)
                self.assertEqual(action.element, "e1")
                px = action.point[0] * 200
                py = action.point[1] * 100
                self.assertTrue(2 <= px <= 14, px)
                self.assertTrue(2 <= py <= 19, py)
        for value in ("click(element='e404')", "click(element='e-1')",
                      "click(element='e1', start_box='(900,100)')",
                      "click(element='e1', extra='anything')", "double_click(element='e404')"):
            self.assertIsNone(parse_native_action(value, width=200, height=100,
                                                  marks=self.parsed.elements), value)

    def test_positional_coordinates_cannot_be_ignored(self):
        action = parse_native_action("click(15,25,element='e1')", width=200, height=100,
                                    marks=self.parsed.elements)
        self.assertEqual(action.point, (0.015, 0.025))
        for bad in ("click(500,500,element='e1')", "click(1,2,element='e1')",
                    "click(20,25,15,20,element='e1')",
                    "click(x=15,15,element='e1')",
                    "click(start_box='(15,25)',15,25,element='e1')"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_native_action(bad, width=200, height=100,
                                                      marks=self.parsed.elements))

    def test_quoted_legacy_points_and_duplicate_mark_arguments(self):
        for value, point in (("click('154,154')", (0.154, 0.154)),
                             ("click('(154,214)')", (0.154, 0.214)),
                             ("click('<point>500 600</point>')", (0.5, 0.6))):
            for kwargs in ({}, {"marks": self.parsed.elements}):
                with self.subTest(value=value, kwargs=list(kwargs)):
                    action = parse_native_action(value, **kwargs)
                    self.assertEqual(action.point, point)
        for value in ("click(element='e404',element='e1')",
                      "click(element='e1',mark='e1')"):
            with self.subTest(value=value):
                self.assertIsNone(parse_native_action(value, width=200, height=100,
                                                      marks=self.parsed.elements))

    def test_old_point_parsing_unchanged(self):
        action = parse_native_action("click(start_box='(500,600)')", width=200, height=100)
        self.assertEqual((action.point, action.element), ((0.5, 0.6), ""))


class NativeLoopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def make_observer(self, frame=None):
        return VisionObserver(
            RawObserver(png() if frame is None else frame),
            icons=Icons([{"label": "save", "bounds": [20, 20, 39, 39]}]),
            ocr=Detect([{"text": "Save", "bounds": [20, 20, 40, 40]}]),
            image_plug=ImagePlug())

    def test_opt_in_loop_sends_same_marked_pixels_and_ids(self):
        observer = self.make_observer()
        transport = ScriptedTransport(["Action: click(element='e1')", "Action: finished()"])
        with tempfile.TemporaryDirectory() as temp:
            receipts = ReceiptLog(Path(temp) / "receipts.jsonl")
            loop = NativeLoop(receipts=receipts, transport=transport,
                              observer=observer, model="ui-tars-1.5-7b")
            result = loop.run("Save", trace_path=Path(temp) / "trace.jsonl")
            self.assertEqual(result.status, "done")
            content = transport.calls[0][-1]["content"]
            self.assertIn("bounds=(20, 20, 39, 39)", content[1]["text"])
            self.assertIn(base64.b64encode(png() + b"boxed").decode(), json.dumps(content))
            self.assertNotEqual(content[0]["image_url"]["url"],
                                "data:image/png;base64," + base64.b64encode(png()).decode())
            self.assertEqual(result.steps[0].observation_sha256, sha(png()))
            self.assertNotEqual(result.steps[0].vision_sha256, sha(png()))
            self.assertNotIn("Save", Path(temp, "receipts.jsonl").read_text())
            # Buried OCR, not a screenshot or a11y table, can drive a dry-run.
            self.assertEqual(result.steps[0].action.point, (0.15, 0.3))
            self.assertEqual(result.steps[0].action.element_bounds, (20, 20, 39, 39))
            self.assertEqual(len(observer.observe().elements), 1)

    def test_per_frame_history_and_eviction_bound_marks(self):
        observer = self.make_observer()
        transport = ScriptedTransport([
            "Action: click(element='e1')", "Action: click(element='e1')",
            "Action: finished()"])
        loop = NativeLoop(receipts=ReceiptLog(self.temp / "history-receipts.jsonl"),
                          transport=transport, observer=observer,
                          model="ui-tars-1.5-7b", max_observations=2)
        result = loop.run("Save")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].action.element, "e1")
        # Current and historical pairs carry matching annotated pixels and IDs.
        self.assertNotEqual(transport.calls[0], transport.calls[1])
        history = json.dumps(transport.calls[1][1:4])
        self.assertIn("bounds=(20, 20, 39, 39)", history)
        self.assertIn(base64.b64encode(png() + b"boxed").decode(), history)
        self.assertEqual(len(observer.som.image_plug.calls), 3)
        self.assertEqual(result.steps[0].frame, None)
        self.assertIsNone(result.steps[0].vision)
        self.assertEqual(result.steps[0].observation_prompt, "")
        step = StepRecord(1, frame=png(), vision=loop.observer.observe().vision)
        step.observation_prompt = step.vision.prompt
        messages = build_native_messages("task", [step], get_profile("ui-tars-1.5-7b"),
                                         current_frame=b"", max_observations=0)
        self.assertEqual(step.frame, None)
        self.assertIsNone(step.vision)
        self.assertFalse(any("bounds=" in str(message) for message in messages))

    def test_defaults_and_activation_failures_stay_fail_closed(self):
        ordinary = NativeLoop(receipts=None, transport=ScriptedTransport(["Action: finished()"]),
                              observer=RawObserver(png()), model="ui-tars-1.5-7b")
        self.assertIsNone(ordinary._observe().vision)
        with self.assertRaises(ValueError):
            VisionObserver(RawObserver(png()), image_plug=ImagePlug())
        broken = VisionObserver(RawObserver(b"\x89PNG\r\n\x1a\n"),
                                ocr=Detect([]), image_plug=ImagePlug())
        transport = ScriptedTransport(["Action: click(start_box='(100,100)')"])
        with tempfile.TemporaryDirectory() as temp:
            loop = NativeLoop(receipts=ReceiptLog(Path(temp) / "r.jsonl"),
                              transport=transport, observer=broken,
                              mode="dry-run", model="ui-tars-1.5-7b")
            result = loop.run("click")
        self.assertEqual(result.status, "observe_failed")
        self.assertEqual(transport.calls, [])

    def test_capture_adapter_and_dimension_mismatch(self):
        class Capture:
            def capture(self):
                return type("Frame", (), {"frame": png(), "width": 200, "height": 100})()
        result = VisionObserver(Capture(), ocr=Detect([]), image_plug=ImagePlug()).observe()
        self.assertEqual(result.vision.elements, ())
        mismatched = StaticObserver(width=201, height=100, frame=png())
        with self.assertRaises(ValueError):
            VisionObserver(mismatched, ocr=Detect([]), image_plug=ImagePlug()).observe()
        with self.assertRaises(ValueError):
            VisionObserver(RawObserver(png()), ocr=Detect([]), image_plug=None)


if __name__ == "__main__":
    unittest.main()
