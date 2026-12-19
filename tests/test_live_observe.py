"""live_observe tests: injected fakes only -- no screen, no PowerShell, no subprocess.

build_observation takes the capture and UIA callables, so every test here
composes fakes; format_text/format_json are pure renderers, and main() is
exercised with build_observation patched. Nothing touches the OS.
"""
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import live_observe  # noqa: E402

W = H = 64


def frame(fill=0):
    return bytes([fill]) * (W * H)


def uia(role, name, bounds=None, enabled=True, offscreen=False, ref=1):
    return {"ref": ref, "role": role, "name": name, "bounds": bounds,
            "enabled": enabled, "offscreen": offscreen}


def boom_capture(w, h):
    raise OSError("no screen")


def observation(capture_ok=True, elements=None):
    return live_observe.build_observation(
        capture=(lambda w, h: frame()) if capture_ok else boom_capture,
        uia=lambda: list(elements if elements is not None
                         else [uia("Button", "Save", [0, 0, 100, 40])]),
        width=W, height=H)


class BuildObservationTests(unittest.TestCase):
    def test_fake_capture_and_uia_fuse_into_one_observation(self):
        obs = live_observe.build_observation(
            capture=lambda w, h: frame(),
            uia=lambda: [uia("Button", "Save", [0, 0, 100, 40]),
                         uia("Edit", "Search", [0, 60, 200, 30], ref=2)],
            width=W, height=H)
        self.assertEqual((obs.width, obs.height), (W, H))
        self.assertEqual(len(obs.frame), W * H)
        self.assertEqual([e.name for e in obs.elements], ["Save", "Search"])
        self.assertIsNone(obs.error)

    def test_capture_failure_is_recorded_but_uia_elements_survive(self):
        obs = live_observe.build_observation(
            capture=boom_capture, uia=lambda: [uia("Button", "Save")],
            width=W, height=H)
        self.assertIsNone(obs.frame)
        self.assertIn("capture", obs.error)
        self.assertIn("no screen", obs.error)
        self.assertEqual([e.name for e in obs.elements], ["Save"])

    def test_uia_failure_is_recorded_but_frame_survives(self):
        def boom():
            raise RuntimeError("uia exploded")

        obs = live_observe.build_observation(
            capture=lambda w, h: frame(), uia=boom, width=W, height=H)
        self.assertIsNotNone(obs.frame)
        self.assertIn("uia exploded", obs.error)
        self.assertEqual(obs.elements, [])

    def test_injected_fakes_never_touch_subprocess(self):
        with mock.patch.object(subprocess, "run",
                               side_effect=AssertionError("subprocess used")):
            obs = live_observe.build_observation(
                capture=lambda w, h: frame(), uia=lambda: [], width=W, height=H)
        self.assertIsNotNone(obs.frame)


class FormatTextTests(unittest.TestCase):
    def test_summary_has_size_changed_and_elements(self):
        text = live_observe.format_text(observation())
        self.assertIn(f"{W}x{H}", text)
        self.assertIn("capture ok", text)
        self.assertIn("0 changed", text)
        self.assertIn("1 element", text)
        self.assertIn("#1 Button Save (uia)", text)

    def test_max_elements_truncates_and_counts_the_rest(self):
        obs = observation(elements=[uia("Button", f"B{i}", [0, i * 10, 10, 10], ref=i)
                                    for i in range(1, 4)])
        text = live_observe.format_text(obs, max_elements=2)
        self.assertIn("#1 Button B1 (uia)", text)
        self.assertIn("#2 Button B2 (uia)", text)
        self.assertNotIn("B3", text)
        self.assertIn("+1 more", text)

    def test_capture_failure_text_still_shows_uia(self):
        text = live_observe.format_text(observation(capture_ok=False))
        self.assertIn("capture failed", text)
        self.assertIn("#1 Button Save (uia)", text)
        self.assertIn("error: capture: OSError: no screen", text)


class FormatJsonTests(unittest.TestCase):
    def test_json_is_valid_and_carries_the_observation(self):
        obs = live_observe.build_observation(
            capture=lambda w, h: frame(),
            uia=lambda: [uia("Button", "Save", [1, 2, 30, 40])],
            width=W, height=H)
        data = json.loads(live_observe.format_json(obs))
        for key in ("width", "height", "captured", "changed", "elements", "error"):
            self.assertIn(key, data)
        self.assertEqual((data["width"], data["height"]), (W, H))
        self.assertTrue(data["captured"])
        self.assertEqual(data["changed"], [])
        element = data["elements"][0]
        self.assertEqual((element["ref"], element["source"],
                          element["role"], element["name"]),
                         (1, "uia", "Button", "Save"))
        self.assertEqual(element["bounds"], [1, 2, 30, 40])
        self.assertIsNone(data["error"])

    def test_capture_failure_json_is_still_valid_and_has_uia(self):
        data = json.loads(live_observe.format_json(observation(capture_ok=False)))
        self.assertFalse(data["captured"])
        self.assertEqual([e["name"] for e in data["elements"]], ["Save"])
        self.assertIn("no screen", data["error"])


class MainTests(unittest.TestCase):
    def _main(self, argv, obs):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(live_observe, "build_observation", return_value=obs), \
                redirect_stdout(out), redirect_stderr(err):
            code = live_observe.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_success_returns_zero_and_prints_text(self):
        code, out, err = self._main(["--max-elements", "1"], observation())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("capture ok", out)
        self.assertIn("#1 Button Save (uia)", out)

    def test_capture_failure_returns_one_and_still_prints_uia_json(self):
        code, out, err = self._main(["--json"], observation(capture_ok=False))
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["captured"])
        self.assertEqual([e["name"] for e in data["elements"]], ["Save"])
        self.assertIn("capture failed", err)

    def test_bad_size_returns_one_without_building(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(live_observe, "build_observation") as build, \
                redirect_stdout(out), redirect_stderr(err):
            code = live_observe.main(["--width", "0"])
        self.assertEqual(code, 1)
        build.assert_not_called()
        self.assertIn("must be positive", err.getvalue())


if __name__ == "__main__":
    unittest.main()
