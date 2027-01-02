"""P-01: gated, lossless full-screen pixels reach the existing model input."""
import base64
import hashlib
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import observe
from savvy.drivers import screen, screen_win
from savvy.native_loop import NativeLoop, ScriptedTransport
from savvy.perception_stream import LoopbackFrameSource
from savvy.receipts import ReceiptLog
from tests.test_screen_live import FakeProc, bmp_bytes, png_bytes


RGB = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30])
PNG = png_bytes(2, 2, [[(255, 0, 0), (0, 255, 0)],
                       [(0, 0, 255), (10, 20, 30)]])


def result(gray=b"\x00\x01\x02\x03", png=PNG):
    return screen.CaptureResult(frame=gray, tool="fake", platform="linux",
                                width=2, height=2, png=png,
                                png_width=2 if png else 0,
                                png_height=2 if png else 0)


class BackendModelCaptureTests(TestCase):
    def test_png_encoder_lossless_and_validates_size(self):
        self.assertEqual(screen.png_to_rgb(screen.rgb_to_png(RGB, 2, 2)),
                         (2, 2, RGB))
        for width, height, pixels in ((0, 1, b""), (1, 1, b"\x00")):
            with self.assertRaises(screen.CaptureError):
                screen.rgb_to_png(pixels, width, height)

    def test_linux_preserves_native_pixels_and_window_ack(self):
        calls = []

        def runner(argv, timeout):
            calls.append(argv)
            return FakeProc(stdout=PNG)

        got = screen.capture_with(
                2, 2, platform="linux", env={"SAVVY_LIVE": "1"},
                capture_form="model-form", runner=runner,
                which=lambda tool: tool == "import")
        self.assertEqual(calls[0][-1], "png:-")
        self.assertNotIn("-resize", calls[0])
        self.assertEqual(got.png, PNG)
        self.assertEqual(screen.png_to_rgb(got.png), (2, 2, RGB))
        self.assertEqual(got.frame, screen.rgb_to_gray(RGB, 2, 2, 2, 2))
        self.assertEqual(got.capture_form, "model-form")
        self.assertNotIn("base64", repr(got.to_dict()))

    def test_macos_bmp_preserves_color_without_shell(self):
        data = bmp_bytes(2, 2, [[(255, 0, 0), (0, 255, 0)],
                                [(0, 0, 255), (10, 20, 30)]])

        def runner(argv, timeout):
            self.assertEqual(argv[0], "screencapture")
            Path(argv[-1]).write_bytes(data)
            return FakeProc()

        got = screen.capture_with(
            2, 2, platform="macos", env={"SAVVY_LIVE": "1"},
            capture_form="model-form", runner=runner, which=lambda tool: tool)
        self.assertEqual(got.png, PNG)
        self.assertEqual(got.frame, bytes([85, 85, 85, 20]))

    def test_windows_bgra_repairs_native_and_retains_gray(self):
        native = bytes([30, 20, 10, 200, 0, 255, 0, 255])  # BGRA
        gray = bytes([9])
        with mock.patch.object(screen_win, "capture_color",
                               return_value=(gray, native, 2, 1)):
            got = screen.capture_with(
                2, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                capture_form="model-form")
        self.assertEqual(got.frame, gray)
        self.assertEqual((got.png_width, got.png_height), (2, 1))
        self.assertEqual(screen.png_to_rgb(got.png), (2, 1, bytes([10, 20, 30, 0, 255, 0])))

    def test_windows_capture_color_is_strict_and_reuses_capture_process(self):
        bgra = bytes([255, 0, 0, 255])
        scripts = []

        def runner(script, env):
            scripts.append(script)
            return SimpleNamespace(returncode=0, stderr="", stdout=(
                base64.b64encode(bgra).decode("ascii") +
                "\nNATIVE 1x1\n" + base64.b64encode(bgra).decode("ascii") + "\n"))

        self.assertEqual(screen_win.capture_color(1, 1, runner=runner),
                         (bytes([85]), bgra, 1, 1))
        self.assertEqual(len(scripts), 1)
        self.assertIn("CopyFromScreen", scripts[0])
        self.assertNotIn("-NoProfile", scripts[0])
        self.assertIn("$native", scripts[0])
        bad = base64.b64encode(bgra).decode("ascii")
        for output in ("not-base64\n1x1\n" + bad, "AA==\n0x1\n" + bad,
                       "AA==\n2x1\n" + bad, "AA==\n1x1\n" + bad[:-2],
                       "AA==\n1x1\n" + bad[:-4]):
            with self.assertRaises(screen_win.CaptureError):
                screen_win.capture_color(1, 1, runner=lambda *_: SimpleNamespace(
                    returncode=0, stderr="", stdout=output))

        reduced = bytes([0, 0, 0, 255, 255, 0, 0, 255])
        self.assertEqual(screen_win.capture_color(2, 1, runner=lambda *_: SimpleNamespace(
            returncode=0, stderr="", stdout=(
                base64.b64encode(reduced).decode("ascii") +
                "\nNATIVE 1x1\n" + base64.b64encode(bgra).decode("ascii")))),
                        (bytes([0, 85]), bgra, 1, 1))

    def test_form_is_explicit_strict_and_never_bypasses_live_gate(self):
        calls = []

        def capture(*args, **kwargs):
            calls.append((args, kwargs))

        for platform, form in ((None, "unsupported"), ("linux", "model-form"),
                               ("linux", "text"), ("linux", "invalid"),
                               ("linux", "")):
            with self.assertRaises(screen.CaptureError):
                screen.capture_with(2, 2, platform=platform, env={},
                                    capture_form=form, runner=capture)
        with self.assertRaises(screen.CaptureError):
            screen.capture_with(2, 2, platform="linux", env={
                                "SAVVY_LIVE": "1", "SAVVY_CAPTURE_FORM": "unsupported"},
                                capture_form="env", runner=capture)
        self.assertEqual(calls, [])

    def test_observer_text_default_and_invalid_gray(self):
        with mock.patch.object(screen, "capture_live", return_value=b"1234") as capture:
            observer = observe.Observer(width=2, height=2)
            first = observer.observe(use_uia=False)
        capture.assert_called_once_with(2, 2, capture_form="env")
        self.assertEqual(first.capture_form, "text")
        self.assertIsNone(first.image_size)
        self.assertEqual(first.frame, b"1234")

        invalid = observe.Observer(width=2, height=2,
                                   capture=lambda *_: result(gray=b"bad"))
        got = invalid.observe(use_uia=False)
        self.assertIsNone(got.frame)
        self.assertIn("capture:", got.error)
        self.assertEqual(got.frame_sha256, "")

    def test_observer_keeps_gray_diff_but_sends_png_to_model(self):
        captures = iter((result(gray=b"\x00\x00\x00\x00"),
                         result(gray=b"\x20\x00\x00\x00",
                                png=screen.rgb_to_png(bytes(range(12)), 2, 2))))
        observer = observe.Observer(width=2, height=2, capture=lambda *_: next(captures))
        first = observer.observe(use_uia=False)
        self.assertEqual(observer.last_frame, b"\x00\x00\x00\x00")
        self.assertEqual(first.image, PNG)
        self.assertEqual(first.frame_sha256, screen.hashlib.sha256(PNG).hexdigest())

        with tempfile.TemporaryDirectory() as path, mock.patch.object(observe, "BLOCK", 1):
            receipts = ReceiptLog(Path(path) / "receipts.jsonl")
            transport = ScriptedTransport(["Action: finished()"])
            loop = NativeLoop(observer=observer, transport=transport,
                              model="ui-tars-1.5-7b", mode="dry-run", receipts=receipts)
            outcome = loop.run("inspect the screen", max_steps=1)
        self.assertEqual(outcome.status, "done")
        parts = next(message["content"] for message in transport.calls[0]
                     if message["role"] == "user")
        image = next(part for part in parts if part["type"] == "image_url")
        prefix, encoded = image["image_url"]["url"].split(",", 1)
        self.assertEqual(prefix, "data:image/png;base64")
        self.assertEqual(base64.b64decode(encoded), observer.last_observation.image)
        self.assertEqual(first.frame_sha256, hashlib.sha256(PNG).hexdigest())
        self.assertNotEqual(first.frame_sha256, hashlib.sha256(first.frame).hexdigest())
        # Gray diffing detects the block independently of the distinct PNG;
        # metadata and transport both reference that actual model image.
        self.assertEqual(observer.last_observation.changed, [(0, 0)])
        self.assertEqual(observer.last_observation.frame_sha256,
                         hashlib.sha256(observer.last_observation.image).hexdigest())
        self.assertNotEqual(observer.last_observation.frame_sha256, first.frame_sha256)

    def test_observer_never_emits_invalid_png_metadata(self):
        for broken in (result(png=b"not a PNG"), result(png=b""),
                       screen.CaptureResult(frame=b"\0\0\0\0", tool="fake",
                        platform="linux", width=2, height=2, png=PNG)):
            got = observe.Observer(width=2, height=2,
                                   capture=lambda *_: broken).observe(use_uia=False)
            self.assertIsNone(got.frame)
            self.assertIsNone(got.image_size)
            self.assertFalse(got.frame_sha256)
            self.assertIn("capture:", got.error)

    def test_observer_masks_native_color_exclusions_and_does_not_persist_pixels(self):
        observer = observe.Observer(
            width=2, height=2,
            exclude=((-20, -20, 2, 2), (20, 20, 2, 2), (0, 0, 1, 1)),
            capture=lambda *_: result())
        obs = observer.observe(use_uia=False)
        self.assertIsNone(obs.error)
        self.assertEqual(screen.png_to_rgb(obs.image),
                         (2, 2, bytes([0, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30])))

    def test_masking_failure_cannot_emit_the_original_png(self):
        observer = observe.Observer(width=2, height=2, exclude=((0, 0, 1, 1),),
                                    capture=lambda *_: result())
        with mock.patch("savvy.drivers.screen.rgb_to_png",
                        side_effect=screen.CaptureError("encoding failed")):
            obs = observer.observe(use_uia=False)
        self.assertIsNone(obs.frame)
        self.assertIsNone(obs.image)
        self.assertIsNone(obs.image_size)
        self.assertFalse(obs.frame_sha256)
        self.assertEqual(obs.capture_form, "text")

    def test_stream_diffs_gray_pixels_and_preserves_model_image(self):
        captures = iter((result(gray=b"\x00" * 4), result(gray=b"\x64\x00\x00\x00")))
        observer = observe.Observer(width=2, height=2, capture=lambda *_: next(captures))
        stream = LoopbackFrameSource(observer, block=1)
        first = stream.poll_once()
        second = stream.poll_once()
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(second.changed_regions, ((0, 0),))
        self.assertEqual(second.frame, b"\x64\x00\x00\x00")
        self.assertEqual(second.image, PNG)
        self.assertEqual(second.image_size, (2, 2))
        obs = NativeLoop(observer=observer, transport=ScriptedTransport([]),
                         model="ui-tars-1.5-7b", mode="dry-run",
                      receipts=mock.Mock())._observation_from_event(second)
        self.assertEqual(obs.image, PNG)
        self.assertEqual(obs.frame, second.frame)
        self.assertEqual(obs.frame_sha256, hashlib.sha256(PNG).hexdigest())
        self.assertEqual(obs.frame_sha256, hashlib.sha256(obs.image).hexdigest())
        self.assertEqual(obs.frame_sha256, second.digest)
        self.assertNotIn("image", second.to_receipt_dict())


if __name__ == "__main__":
    main()
