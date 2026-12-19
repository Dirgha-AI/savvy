"""Screen capture driver tests: gray conversion, capture errors, diffing.

No PowerShell is ever spawned: capture_raw takes an injectable runner, and
FakeRunner answers with Base64 of hand-built BGRA bytes.
"""
import base64
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.screen_win import (  # noqa: E402
    CaptureError, ScreenCapture, _PS_SCRIPT, bgra_to_gray, capture_changed,
    capture_raw,
)
from savvy.perception import Rect  # noqa: E402


def _bgra(width, height, pixel):
    """Row-major BGRA bytes for a width x height frame from pixel(x, y)."""
    out = bytearray()
    for y in range(height):
        for x in range(width):
            b, g, r, a = pixel(x, y)
            out += bytes((b, g, r, a))
    return bytes(out)


class FakeRunner:
    """Stand-in for subprocess.run: Base64 BGRA for the requested size.

    ``pixel(x, y)`` returns (b, g, r, a). Pass ``stdout`` to override the
    payload verbatim (bad Base64, wrong length) and ``returncode``/``stderr``
    to simulate a dead PowerShell.
    """

    def __init__(self, pixel=lambda x, y: (0, 0, 0, 255), returncode=0,
                 stdout=None, stderr=""):
        self.pixel = pixel
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls = []

    def __call__(self, script, env):
        self.calls.append((script, dict(env)))
        if self.stdout is not None:
            out = self.stdout
        else:
            width = int(env["SAVVY_CAP_W"])
            height = int(env["SAVVY_CAP_H"])
            out = base64.b64encode(_bgra(width, height, self.pixel)).decode("ascii")
        return SimpleNamespace(returncode=self.returncode, stdout=out,
                               stderr=self.stderr)


class GrayConversionTests(unittest.TestCase):
    def test_exact_values(self):
        bgra = bytes((
            0, 0, 0, 255,        # black
            255, 255, 255, 255,  # white
            255, 0, 0, 255,      # pure B -> 85
            10, 20, 30, 255,     # -> 20
        ))
        self.assertEqual(bgra_to_gray(bgra, 2, 2), bytes((0, 255, 85, 20)))

    def test_alpha_is_ignored_and_order_independent(self):
        self.assertEqual(bgra_to_gray(bytes((30, 20, 10, 0)), 1, 1),
                         bgra_to_gray(bytes((10, 20, 30, 255)), 1, 1))

    def test_wrong_length_raises(self):
        with self.assertRaises(CaptureError):
            bgra_to_gray(b"\x00" * 3, 1, 1)


class CaptureRawTests(unittest.TestCase):
    def test_gray_frame_and_dimensions(self):
        # Pixel (x, y) has B = 3 * (3x + y), so gray = 3x + y exactly.
        runner = FakeRunner(pixel=lambda x, y: (3 * (3 * x + y), 0, 0, 255))
        frame = capture_raw(4, 3, runner=runner)
        self.assertEqual(len(frame), 12)
        self.assertEqual(frame[0], 0)
        self.assertEqual(frame[1], 3)   # (1, 0)
        self.assertEqual(frame[4], 1)   # (0, 1)
        self.assertEqual(frame[11], 11)  # (3, 2)

    def test_size_passed_through_environment(self):
        runner = FakeRunner()
        capture_raw(7, 5, runner=runner)
        script, env = runner.calls[0]
        self.assertIs(script, _PS_SCRIPT)
        self.assertEqual(env["SAVVY_CAP_W"], "7")
        self.assertEqual(env["SAVVY_CAP_H"], "5")

    def test_nonzero_exit_raises(self):
        runner = FakeRunner(returncode=1, stderr="boom")
        with self.assertRaises(CaptureError) as ctx:
            capture_raw(2, 2, runner=runner)
        self.assertIn("1", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_bad_base64_raises(self):
        runner = FakeRunner(stdout="not base64!!!")
        with self.assertRaises(CaptureError):
            capture_raw(2, 2, runner=runner)

    def test_wrong_length_raises(self):
        runner = FakeRunner(stdout=base64.b64encode(b"\x00" * 15).decode("ascii"))
        with self.assertRaises(CaptureError):
            capture_raw(2, 2, runner=runner)  # 2*2*4 = 16 expected

    def test_runner_that_cannot_start_raises(self):
        def broken(script, env):
            raise OSError("powershell missing")
        with self.assertRaises(CaptureError):
            capture_raw(2, 2, runner=broken)

    def test_invalid_size_raises_before_running(self):
        runner = FakeRunner()
        with self.assertRaises(CaptureError):
            capture_raw(0, 2, runner=runner)
        self.assertEqual(runner.calls, [])


class CaptureChangedTests(unittest.TestCase):
    def test_changed_blocks_reported(self):
        runner = FakeRunner(pixel=lambda x, y: (255, 255, 255, 255))
        prev = b"\x00" * (128 * 128)
        frame, regions = capture_changed(prev, 128, 128, block=64, runner=runner)
        self.assertEqual(len(frame), 128 * 128)
        self.assertEqual(regions, [(0, 0), (64, 0), (0, 64), (64, 64)])

    def test_unchanged_frame_reports_nothing(self):
        runner = FakeRunner()
        prev = b"\x00" * (128 * 128)
        _, regions = capture_changed(prev, 128, 128, block=64, runner=runner)
        self.assertEqual(regions, [])

    def test_exclusion_drops_covered_blocks(self):
        runner = FakeRunner(pixel=lambda x, y: (255, 255, 255, 255))
        prev = b"\x00" * (128 * 128)
        _, regions = capture_changed(prev, 128, 128, block=64,
                                     exclude=(Rect(0, 0, 64, 64),), runner=runner)
        self.assertEqual(regions, [(64, 0), (0, 64), (64, 64)])


class ScreenCaptureTests(unittest.TestCase):
    def test_baseline_then_change(self):
        frames = iter((b"\x00" * 16, b"\xff" * 16))
        cap = ScreenCapture(4, 4, block=4, capture_fn=lambda w, h: next(frames))
        self.assertEqual(cap.changed_regions(), [])  # first frame is baseline
        self.assertEqual(cap.last_frame, b"\x00" * 16)
        self.assertIsNone(cap.last_error)
        self.assertEqual(cap.changed_regions(), [(0, 0)])
        self.assertEqual(cap.last_frame, b"\xff" * 16)

    def test_frame_stores_latest(self):
        cap = ScreenCapture(2, 2, capture_fn=lambda w, h: b"\x01" * 4)
        self.assertEqual(cap.frame(), b"\x01" * 4)
        self.assertEqual(cap.last_frame, b"\x01" * 4)

    def test_capture_error_fails_closed(self):
        def dead(width, height):
            raise CaptureError("powershell died")
        cap = ScreenCapture(4, 4, block=4, capture_fn=dead)
        self.assertEqual(cap.changed_regions(), [])
        self.assertIn("powershell died", cap.last_error)
        self.assertIsNone(cap.last_frame)
        self.assertIsNone(cap.frame())
        self.assertIn("powershell died", cap.last_error)

    def test_unexpected_exception_fails_closed(self):
        def explode(width, height):
            raise RuntimeError("surprise")
        cap = ScreenCapture(4, 4, block=4, capture_fn=explode)
        self.assertEqual(cap.changed_regions(), [])
        self.assertIn("RuntimeError", cap.last_error)

    def test_exclusion_and_error_message_after_bad_frame(self):
        cap = ScreenCapture(4, 4, block=4, exclude=(Rect(0, 0, 4, 4),),
                            capture_fn=lambda w, h: b"\x00" * 16)
        cap.frame()
        cap._capture_fn = lambda w, h: b"\xff" * 16
        self.assertEqual(cap.changed_regions(), [])  # changed, but excluded
        self.assertEqual(cap.last_frame, b"\xff" * 16)


if __name__ == "__main__":
    unittest.main()
