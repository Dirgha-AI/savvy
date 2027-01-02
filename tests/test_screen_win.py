"""Screen capture driver tests: gray conversion, capture errors, diffing.

No PowerShell is ever spawned: capture_raw takes an injectable runner, and
FakeRunner answers with Base64 of hand-built BGRA bytes.
"""
import base64
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.screen_win import (  # noqa: E402
    CaptureError, ScreenCapture, _PS_SCRIPT, bgra_to_gray, capture_changed,
    capture_raw, capture_raw_detailed,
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
                 stdout=None, stderr="", source=None, actual_id=None):
        self.pixel = pixel
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.source = source
        self.actual_id = actual_id
        self.calls = []

    def __call__(self, script, env):
        self.calls.append((script, dict(env)))
        if self.stdout is not None:
            out = self.stdout
        else:
            width = int(env["SAVVY_CAP_W"])
            height = int(env["SAVVY_CAP_H"])
            payload = base64.b64encode(
                _bgra(width, height, self.pixel)).decode("ascii")
            source = self.source or (0, 0, width, height)
            selected = env["SAVVY_CAP_DISPLAY"]
            actual_id = self.actual_id or (
                "virtual" if selected == "virtual" else
                "display-primary" if selected == "primary" else selected)
            header = {"display_id": actual_id, "x": source[0], "y": source[1],
                      "width": source[2], "height": source[3]}
            out = "SAVVY-CAPTURE-V1 " + json.dumps(header) + "\n" + payload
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
        self.assertEqual(env["SAVVY_CAP_DISPLAY"], "primary")
        self.assertIn("SAVVY_CAP_W", script)
        self.assertIn("SystemInformation]::VirtualScreen", script)
        self.assertIn("DeviceName -ieq $display", script)

    def test_legacy_valid_bare_base64_still_captures(self):
        bgra = _bgra(2, 1, lambda _x, _y: (30, 20, 10, 255))
        raw = "\n" + base64.b64encode(bgra).decode("ascii") + "\n"
        runner = FakeRunner(stdout=raw)
        self.assertEqual(capture_raw(2, 1, runner=runner), bytes((20, 20)))
        self.assertEqual(runner.calls[0][1]["SAVVY_CAP_DISPLAY"], "primary")

    def test_virtual_capture_returns_actual_geometry(self):
        runner = FakeRunner(source=(-1920, 100, 3840, 1080))
        captured = capture_raw_detailed(4, 2, runner=runner, display_id="VIRTUAL")
        self.assertEqual(len(captured.frame), 8)
        self.assertEqual(captured.display_id, "virtual")
        self.assertEqual(captured.source, Rect(-1920, 100, 3840, 1080))
        self.assertEqual(runner.calls[0][1]["SAVVY_CAP_DISPLAY"], "virtual")

    def test_named_display_is_an_environment_only_selection(self):
        display_id = '\\\\.\\DISPLAY2; throw "not executed"'
        runner = FakeRunner(source=(-1280, 0, 1280, 1024))
        captured = capture_raw_detailed(2, 2, runner=runner, display_id=display_id)
        self.assertEqual(captured.display_id, display_id)
        _script, env = runner.calls[0]
        self.assertEqual(env["SAVVY_CAP_DISPLAY"], display_id)
        self.assertNotIn("not executed", _PS_SCRIPT)

    def test_invalid_display_id_fails_before_running(self):
        runner = FakeRunner()
        for display_id in ("", " \t", "bad\x00id", 2):
            with self.subTest(display_id=display_id):
                with self.assertRaises(CaptureError):
                    capture_raw(2, 2, runner=runner, display_id=display_id)
        self.assertEqual(runner.calls, [])

    def test_detailed_capture_requires_valid_geometry(self):
        raw = base64.b64encode(b"\x00" * 16).decode("ascii")
        with self.assertRaises(CaptureError):
            capture_raw_detailed(2, 2, runner=FakeRunner(stdout=raw))
        for header in ('{"display_id": "x", "x": 0}', '"wrong"'):
            with self.subTest(header=header):
                stdout = "SAVVY-CAPTURE-V1 " + header + "\n" + raw
                with self.assertRaises(CaptureError):
                    capture_raw_detailed(2, 2, runner=FakeRunner(stdout=stdout))
        wrong_display = json.dumps({
            "display_id": "display-primary", "x": 0, "y": 0,
            "width": 2, "height": 2,
        })
        with self.assertRaises(CaptureError):
            capture_raw_detailed(2, 2, display_id="display-secondary",
                                 runner=FakeRunner(
                                     stdout="SAVVY-CAPTURE-V1 " + wrong_display + "\n" + raw))
        with self.assertRaises(CaptureError):
            capture_raw_detailed(2, 2, display_id="primary",
                                 runner=FakeRunner(actual_id="virtual"))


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

    def test_stateful_capture_forwards_display_selection(self):
        seen = []

        def selected(width, height, *, display_id):
            seen.append(display_id)
            return b"\x00" * (width * height)

        cap = ScreenCapture(2, 2, capture_fn=selected, display_id="right")
        self.assertEqual(cap.frame(), b"\x00" * 4)
        self.assertEqual(seen, ["right"])


if __name__ == "__main__":
    unittest.main()
