"""Tests for savvy.adaptive_zoom: adaptive two-pass zoom + click verifier (stdlib only)."""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.adaptive_zoom import (  # noqa: E402
    AdaptiveZoomGrounder,
    PillowImageOps,
    ZoomPolicy,
    crop_window,
    image_size,
    inf_norm,
    map_crop_to_full,
    map_full_to_crop,
    parse_yes_no,
    round_to,
    zoom_trigger,
)
from savvy.native_loop import NativeLoop, ScriptedTransport, StaticObserver  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


def fake_png(w: int, h: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + int(w).to_bytes(4, "big") + int(h).to_bytes(4, "big")
            + b"\x08\x02\x00\x00\x00" + b"\x00" * 4)


def fake_jpeg(w: int, h: int) -> bytes:
    sof = (b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08"
           + int(h).to_bytes(2, "big") + int(w).to_bytes(2, "big")
           + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01")
    return b"\xff\xd8" + sof + b"\xff\xd9"


class FakeImageOps:
    """Deterministic stdlib ImageOps: records calls, returns fake PNGs."""

    def __init__(self):
        self.crops = []
        self.marks = []

    def size(self, image_bytes):
        return image_size(image_bytes)

    def crop(self, image_bytes, box, max_pixels):
        self.crops.append((tuple(box), int(max_pixels)))
        w, h = box[2] - box[0], box[3] - box[1]
        scale = math.sqrt(max_pixels / float(w * h))
        tw = max(32, round_to(w * scale))
        th = max(32, round_to(h * scale))
        while tw * th > max_pixels:
            if tw >= th:
                tw -= 32
            else:
                th -= 32
        return fake_png(tw, th)

    def mark(self, image_bytes, point_norm, radius):
        self.marks.append((tuple(point_norm), float(radius)))
        return image_bytes


class ScriptedZoomTransport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages):
        self.calls.append(messages)
        if not self.replies:
            raise AssertionError("scripted zoom transport exhausted")
        return self.replies.pop(0)


class CropMathTests(unittest.TestCase):
    def test_crop_window_center_and_edges(self):
        self.assertEqual(crop_window(0.5, 0.5, 4.0, 3840, 2160), (1440, 808, 2400, 1352))
        self.assertEqual(crop_window(0.0, 0.0, 4.0, 3840, 2160), (0, 0, 960, 544))
        self.assertEqual(crop_window(1.0, 1.0, 4.0, 3840, 2160), (2880, 1616, 3840, 2160))
        self.assertEqual(crop_window(0.5, 0.5, 1.0, 1280, 800), (0, 0, 1280, 800))

    def test_crop_window_rejects_bad_inputs(self):
        with self.assertRaises(ValueError):
            crop_window(0.5, 0.5, 0.5, 100, 100)
        with self.assertRaises(ValueError):
            crop_window(0.5, 0.5, 4.0, 0, 100)

    def test_map_round_trip(self):
        box = crop_window(0.5, 0.5, 4.0, 3840, 2160)
        for point in ((0.5, 0.5), (0.4, 0.6), (0.55, 0.45)):
            crop_pt = map_full_to_crop(point, box, 3840, 2160)
            back = map_crop_to_full(crop_pt, box, 3840, 2160)
            self.assertAlmostEqual(back[0], point[0], places=6)
            self.assertAlmostEqual(back[1], point[1], places=6)

    def test_map_crop_to_full_known_value(self):
        box = (1440, 808, 2400, 1352)
        fx, fy = map_crop_to_full((0.6, 0.4), box, 3840, 2160)
        self.assertAlmostEqual(fx, (1440 + 0.6 * 960) / 3840, places=6)
        self.assertAlmostEqual(fy, (808 + 0.4 * 544) / 2160, places=6)

    def test_inf_norm(self):
        self.assertAlmostEqual(inf_norm((0.5, 0.5), (0.55, 0.45)), 0.05)


class ParseTests(unittest.TestCase):
    def test_parse_yes_no_strict(self):
        for raw in ("yes", "Yes", "YES.", "yes, that is the button", "`yes`", "y"):
            self.assertIs(parse_yes_no(raw), True, raw)
        for raw in ("no", "No.", "NO", "no, it is not", "n"):
            self.assertIs(parse_yes_no(raw), False, raw)
        for raw in ("", "maybe", "nope", "not sure", "yes/no", None, 1):
            self.assertIsNone(parse_yes_no(raw), raw)

    def test_image_size_png_and_jpeg(self):
        self.assertEqual(image_size(fake_png(3840, 2160)), (3840, 2160))
        self.assertEqual(image_size(fake_jpeg(1920, 1080)), (1920, 1080))

    def test_image_size_jpeg_with_app0_segment(self):
        app0 = (b"\xff\xe0" + (16).to_bytes(2, "big")
                + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        sof = (b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08"
               + (1080).to_bytes(2, "big") + (1920).to_bytes(2, "big")
               + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01")
        self.assertEqual(image_size(b"\xff\xd8" + app0 + sof + b"\xff\xd9"),
                         (1920, 1080))
        with self.assertRaises(ValueError):
            image_size(b"not an image")


class TriggerTests(unittest.TestCase):
    def test_high_resolution_triggers(self):
        trig = zoom_trigger(3840, 2160)
        self.assertTrue(trig.triggered)
        self.assertIn("high-resolution screen", trig.reason)

    def test_low_resolution_large_target_high_confidence_does_not_trigger(self):
        trig = zoom_trigger(1280, 800, element_bounds=(0, 0, 1280, 800), confidence=0.9)
        self.assertFalse(trig.triggered)
        self.assertEqual(trig.reason, "no zoom trigger")

    def test_small_element_triggers(self):
        trig = zoom_trigger(1280, 800, element_bounds=(100, 100, 24, 24), confidence=0.9)
        self.assertTrue(trig.triggered)
        self.assertIn("small target element", trig.reason)

    def test_low_confidence_triggers(self):
        trig = zoom_trigger(1280, 800, confidence=0.3)
        self.assertTrue(trig.triggered)
        self.assertIn("low first-pass confidence", trig.reason)

    def test_unparsed_first_pass_triggers(self):
        trig = zoom_trigger(1280, 800, parse_ok=False, confidence=0.9)
        self.assertTrue(trig.triggered)
        self.assertIn("first pass unparsed", trig.reason)

    def test_disabled_policy_never_triggers(self):
        trig = zoom_trigger(3840, 2160, parse_ok=False,
                            policy=ZoomPolicy(enabled=False))
        self.assertFalse(trig.triggered)

    def test_policy_validation(self):
        with self.assertRaises(ValueError):
            ZoomPolicy(zoom=0.5)
        with self.assertRaises(ValueError):
            ZoomPolicy(agree_tolerance=1.5)
        with self.assertRaises(ValueError):
            ZoomPolicy(marker_radius=0.0)


class GrounderTests(unittest.TestCase):
    MODEL = "Qwen/Qwen3-VL-8B-Instruct"

    def _grounder(self, replies, policy=None):
        transport = ScriptedZoomTransport(replies)
        ops = FakeImageOps()
        grounder = AdaptiveZoomGrounder(transport, model_id=self.MODEL,
                                        policy=policy or ZoomPolicy(), image_ops=ops)
        return grounder, transport, ops

    def test_no_trigger_keeps_pass1_without_calls(self):
        grounder, transport, ops = self._grounder([])
        out = grounder.ground("save", fake_png(1280, 800), 1280, 800,
                              pass1_point=(0.5, 0.5), risk="read")
        self.assertFalse(out.triggered)
        self.assertEqual(out.source, "pass1")
        self.assertEqual(out.point_norm, (0.5, 0.5))
        self.assertFalse(out.fail_closed)
        self.assertEqual(transport.calls, [])
        self.assertEqual(ops.crops, [])

    def test_read_zoom_accepts_pass2(self):
        grounder, transport, ops = self._grounder(['{"point_2d": [600, 400]}'])
        out = grounder.ground("save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="read")
        self.assertTrue(out.triggered)
        self.assertEqual(out.source, "pass2")
        self.assertAlmostEqual(out.point_norm[0], (1440 + 0.6 * 960) / 3840, places=6)
        self.assertAlmostEqual(out.point_norm[1], (808 + 0.4 * 544) / 2160, places=6)
        self.assertIs(out.agreed, True)
        self.assertFalse(out.fail_closed)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(ops.crops), 1)
        self.assertEqual(ops.marks, [])

    def test_read_pass2_unparsed_falls_back_to_pass1(self):
        grounder, _transport, _ops = self._grounder(["not a point"])
        out = grounder.ground("save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="read")
        self.assertEqual(out.source, "pass1")
        self.assertEqual(out.point_norm, (0.5, 0.5))
        self.assertFalse(out.fail_closed)

    def test_ground_asks_pass1_when_not_supplied(self):
        replies = ['{"point_2d": [500, 500]}', '{"point_2d": [510, 500]}']
        grounder, transport, _ops = self._grounder(replies)
        out = grounder.ground("save", fake_png(3840, 2160), 3840, 2160, risk="read")
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(out.source, "pass2")
        self.assertAlmostEqual(out.pass1_point[0], 0.5, places=3)
        self.assertIs(out.agreed, True)

    def test_risky_agree_and_verified_yes_accepts_pass2(self):
        replies = ['{"point_2d": [510, 500]}', "yes"]
        grounder, transport, ops = self._grounder(replies)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="write")
        self.assertFalse(out.fail_closed)
        self.assertIs(out.verified, True)
        self.assertEqual(out.source, "pass2")
        self.assertAlmostEqual(out.point_norm[0], (1440 + 0.51 * 960) / 3840, places=6)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(ops.marks), 1)
        marker_point, _radius = ops.marks[0]
        self.assertAlmostEqual(marker_point[0], 0.51, places=6)
        self.assertAlmostEqual(marker_point[1], 0.5, places=6)

    def test_risky_disagreement_fails_closed_without_verifier(self):
        replies = ['{"point_2d": [800, 500]}']
        grounder, transport, ops = self._grounder(replies)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="write")
        self.assertTrue(out.fail_closed)
        self.assertIsNone(out.point_norm)
        self.assertIs(out.agreed, False)
        self.assertIsNone(out.verified)
        self.assertIn("disagree", out.reason)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(ops.marks, [])

    def test_risky_verifier_no_fails_closed(self):
        replies = ['{"point_2d": [510, 500]}', "no"]
        grounder, _transport, _ops = self._grounder(replies)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="spend")
        self.assertTrue(out.fail_closed)
        self.assertIsNone(out.point_norm)
        self.assertIs(out.verified, False)
        self.assertIn("answered no", out.reason)

    def test_risky_verifier_unparseable_fails_closed(self):
        replies = ['{"point_2d": [510, 500]}', "maybe"]
        grounder, _transport, _ops = self._grounder(replies)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="destructive")
        self.assertTrue(out.fail_closed)
        self.assertIsNone(out.point_norm)
        self.assertIsNone(out.verified)
        self.assertIn("unparseable", out.reason)

    def test_risky_without_zoom_trigger_still_verifies_on_full_frame(self):
        grounder, transport, ops = self._grounder(["yes"])
        out = grounder.ground("click save", fake_png(1280, 800), 1280, 800,
                              element_bounds=(0, 0, 1280, 800), confidence=0.9,
                              pass1_point=(0.5, 0.5), risk="write")
        self.assertFalse(out.triggered)
        self.assertFalse(out.fail_closed)
        self.assertIs(out.verified, True)
        self.assertEqual(out.source, "pass1")
        self.assertEqual(out.point_norm, (0.5, 0.5))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(ops.crops, [])
        self.assertEqual(ops.marks, [((0.5, 0.5), ZoomPolicy().marker_radius)])

    def test_risky_pass2_unparsed_verifier_yes_accepts_pass1(self):
        replies = ["garbage", "yes"]
        grounder, _transport, _ops = self._grounder(replies)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="write")
        self.assertFalse(out.fail_closed)
        self.assertIs(out.verified, True)
        self.assertEqual(out.source, "pass1")
        self.assertEqual(out.point_norm, (0.5, 0.5))

    def test_no_frame_skips_zoom_and_fails_closed_for_risky(self):
        grounder, transport, _ops = self._grounder([])
        out = grounder.ground("save", None, 3840, 2160, pass1_point=(0.5, 0.5), risk="read")
        self.assertFalse(out.triggered)
        self.assertIn("no frame to crop", out.trigger_reason)
        self.assertEqual(out.source, "pass1")
        self.assertEqual(transport.calls, [])
        out = grounder.ground("save", None, 3840, 2160, pass1_point=(0.5, 0.5), risk="write")
        self.assertTrue(out.fail_closed)
        self.assertIsNone(out.point_norm)
        self.assertIn("no image to verify", out.reason)

    def test_risky_verifier_transport_error_fails_closed(self):
        class BoomTransport:
            def __init__(self):
                self.calls = 0

            def complete(self, messages):
                self.calls += 1
                if self.calls == 1:
                    return '{"point_2d": [510, 500]}'
                raise RuntimeError("endpoint down")

        ops = FakeImageOps()
        grounder = AdaptiveZoomGrounder(BoomTransport(), model_id=self.MODEL,
                                        policy=ZoomPolicy(), image_ops=ops)
        out = grounder.ground("click save", fake_png(3840, 2160), 3840, 2160,
                              pass1_point=(0.5, 0.5), risk="write")
        self.assertTrue(out.fail_closed)
        self.assertIsNone(out.point_norm)
        self.assertIn("transport error", out.reason)

    def test_ground_rejects_bad_arguments(self):
        grounder, _transport, _ops = self._grounder([])
        with self.assertRaises(ValueError):
            grounder.ground("  ", fake_png(100, 100), 100, 100)
        with self.assertRaises(ValueError):
            grounder.ground("save", fake_png(100, 100), 0, 100)


class PillowOpsTests(unittest.TestCase):
    def test_pillow_crop_and_mark(self):
        try:
            from PIL import Image
        except Exception:
            self.skipTest("Pillow not installed")
        import io

        img = Image.new("RGB", (400, 300), (20, 40, 60))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
        ops = PillowImageOps()
        self.assertEqual(ops.size(data), (400, 300))
        cropped = ops.crop(data, (100, 75, 300, 225), 200 * 150)
        self.assertEqual(ops.size(cropped), (200, 150))
        marked = ops.mark(cropped, (0.5, 0.5), 0.05)
        self.assertEqual(ops.size(marked), (200, 150))
        self.assertTrue(marked.startswith(b"\x89PNG"))


class NativeLoopZoomTests(unittest.TestCase):
    MODEL = "Qwen/Qwen3-VL-8B-Instruct"
    CLICK = ("Thought: click save.\n"
             "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')")
    DONE = "Thought: done.\nAction: finished()"

    def _loop(self, replies, width=3840, height=2160, policy=None):
        tmp = tempfile.mkdtemp(prefix="savvy-zoom-")
        receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
        transport = ScriptedTransport(replies)
        observer = StaticObserver(width=width, height=height,
                                  frame=fake_png(width, height))
        loop = NativeLoop(receipts=receipts, transport=transport, model=self.MODEL,
                          observer=observer, mode="dry-run",
                          zoom_policy=policy or ZoomPolicy(), image_ops=FakeImageOps())
        return loop, receipts

    def test_zoom_refines_point_and_verifies_click(self):
        loop, receipts = self._loop([
            self.CLICK, '{"point_2d": [510, 500]}', "yes", self.DONE])
        result = loop.run("click save")
        self.assertEqual(result.status, "done")
        first = result.steps[0]
        self.assertEqual(first.status, "dry_run")
        self.assertIsNotNone(first.zoom)
        self.assertTrue(first.zoom["verified"])
        self.assertEqual(first.zoom["source"], "pass2")
        self.assertAlmostEqual(first.action.point[0], (1440 + 0.51 * 960) / 3840, places=6)
        kinds = [json.loads(line)["kind"]
                 for line in Path(receipts.path).read_text().splitlines() if line.strip()]
        self.assertIn("native.zoom", kinds)
        ok, _chain = verify(receipts.path)
        self.assertTrue(ok)

    def test_zoom_disagreement_stops_and_asks_user(self):
        loop, receipts = self._loop([self.CLICK, '{"point_2d": [800, 500]}'])
        result = loop.run("click save")
        self.assertEqual(result.status, "needs_approval")
        self.assertIn("ask the user", result.reason)
        first = result.steps[0]
        self.assertEqual(first.status, "needs_approval")
        self.assertTrue(first.zoom["fail_closed"])
        ok, _chain = verify(receipts.path)
        self.assertTrue(ok)

    def test_zoom_verifier_no_stops_and_asks_user(self):
        loop, _receipts = self._loop([self.CLICK, '{"point_2d": [510, 500]}', "no"])
        result = loop.run("click save")
        self.assertEqual(result.status, "needs_approval")
        self.assertIs(result.steps[0].zoom["verified"], False)

    def test_low_res_screen_verifies_without_crop(self):
        loop, _receipts = self._loop([self.CLICK, "yes", self.DONE],
                                     width=1280, height=800)
        result = loop.run("click save")
        self.assertEqual(result.status, "done")
        first = result.steps[0]
        self.assertFalse(first.zoom["triggered"])
        self.assertTrue(first.zoom["verified"])
        self.assertEqual(first.zoom["source"], "pass1")
        self.assertEqual(first.action.point, (0.5, 0.5))

    def test_read_action_zooms_without_verifier(self):
        hover = ("Thought: hover the icon.\n"
                 "Action: hover(x=500, y=500)")
        loop, _receipts = self._loop([hover, '{"point_2d": [600, 400]}', self.DONE])
        result = loop.run("hover the icon")
        self.assertEqual(result.status, "done")
        first = result.steps[0]
        self.assertEqual(first.zoom["source"], "pass2")
        self.assertIsNone(first.zoom["verified"])
        self.assertFalse(first.zoom["fail_closed"])

    def test_missing_frame_risky_click_fails_closed(self):
        tmp = tempfile.mkdtemp(prefix="savvy-zoom-")
        receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
        loop = NativeLoop(
            receipts=receipts, transport=ScriptedTransport([self.CLICK]),
            model=self.MODEL,
            observer=StaticObserver(width=3840, height=2160, frame=None),
            mode="dry-run", zoom_policy=ZoomPolicy(), image_ops=FakeImageOps())
        result = loop.run("click save")
        self.assertEqual(result.status, "needs_approval")
        first = result.steps[0]
        self.assertEqual(first.status, "needs_approval")
        self.assertTrue(first.zoom["fail_closed"])
        self.assertIn("no image to verify", first.zoom["reason"])
        ok, _chain = verify(receipts.path)
        self.assertTrue(ok)

    def test_missing_frame_read_action_unchanged(self):
        hover = ("Thought: hover the icon.\n"
                 "Action: hover(x=500, y=500)")
        tmp = tempfile.mkdtemp(prefix="savvy-zoom-")
        receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
        loop = NativeLoop(
            receipts=receipts, transport=ScriptedTransport([hover, self.DONE]),
            model=self.MODEL,
            observer=StaticObserver(width=3840, height=2160, frame=None),
            mode="dry-run", zoom_policy=ZoomPolicy(), image_ops=FakeImageOps())
        result = loop.run("hover the icon")
        self.assertEqual(result.status, "done")
        first = result.steps[0]
        self.assertFalse(first.zoom["fail_closed"])
        self.assertEqual(first.action.point, (0.5, 0.5))

    def test_zoom_disabled_keeps_original_behaviour(self):
        loop, _receipts = self._loop([self.CLICK, self.DONE],
                                     policy=ZoomPolicy(enabled=False))
        result = loop.run("click save")
        self.assertEqual(result.status, "done")
        self.assertIsNone(result.steps[0].zoom)
        self.assertEqual(result.steps[0].action.point, (0.5, 0.5))


class NativeCliZoomTests(unittest.TestCase):
    CLICK = ("Thought: click save.\n"
             "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')")
    DONE = "Thought: done.\nAction: finished()"

    def test_cli_zoom_with_frame(self):
        import contextlib
        import io

        try:
            import PIL  # noqa: F401
        except Exception:
            self.skipTest("Pillow not installed")
        from savvy import native_cli

        import io as _io

        from PIL import Image

        tmp = Path(tempfile.mkdtemp(prefix="savvy-zoom-cli-"))
        frame = tmp / "shot.png"
        buf = _io.BytesIO()
        Image.new("RGB", (1920, 1080), (30, 60, 90)).save(buf, format="PNG")
        frame.write_bytes(buf.getvalue())
        script = tmp / "script.jsonl"
        script.write_text("\n".join(json.dumps(r) for r in [
            self.CLICK, '{"point_2d": [510, 500]}', "yes", self.DONE]) + "\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = native_cli.cmd_run([
                "--instruction", "click save", "--script", str(script),
                "--model", "qwen3-vl-8b",
                "--frame", str(frame), "--zoom", "--json",
                "--receipts", str(tmp / "receipts.jsonl")])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "done")
        self.assertTrue(payload["steps"][0]["zoom"]["verified"])
        self.assertEqual(payload["steps"][0]["zoom"]["source"], "pass2")

    def test_cli_zoom_usage_errors(self):
        import contextlib
        import io

        from savvy import native_cli

        tmp = Path(tempfile.mkdtemp(prefix="savvy-zoom-cli-"))
        script = tmp / "script.jsonl"
        script.write_text(json.dumps(self.DONE) + "\n")
        for argv in (
            ["--instruction", "x", "--script", str(script), "--zoom-factor", "0.5"],
            ["--instruction", "x", "--script", str(script), "--frame", str(tmp / "missing.png")],
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = native_cli.cmd_run(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
