"""Opt-in real desktop probes exercised by the macOS/Windows acceptance jobs.

Nothing runs at import time. The whole class skips unless SAVVY_LIVE=1 on a
supported host, keeping ordinary unittest discovery hermetic. The workflows
use scripts/live_desktop_tests.py, which rejects a skipped live run.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.display_topology import DisplayTopology, detect_topology  # noqa: E402
from savvy.window_manager import WindowManager, WindowInfo  # noqa: E402


class LiveDesktopTests(unittest.TestCase):
    """Real display topology and window inventory; no injected OS runners."""

    @classmethod
    def setUpClass(cls):
        cls.platform = {"darwin": "macos", "win32": "windows"}.get(
            sys.platform, sys.platform)
        if cls.platform not in {"macos", "windows"}:
            raise unittest.SkipTest("live desktop: needs macOS or Windows")
        if os.environ.get("SAVVY_LIVE", "").strip() != "1":
            raise unittest.SkipTest("live desktop: needs SAVVY_LIVE=1")
        super().setUpClass()
        # This is deliberately a real probe. A failure is an acceptance failure,
        # never a dependency-based skip.
        cls.topology = detect_topology()

    def test_real_display_topology(self):
        self.assertIsInstance(self.topology, DisplayTopology)
        self.assertGreaterEqual(len(self.topology.displays), 1)
        self.assertTrue(self.topology.primary.primary)
        for display in self.topology.displays:
            self.assertTrue(display.display_id.strip())
            self.assertGreater(display.width, 0)
            self.assertGreater(display.height, 0)
            self.assertGreater(display.scale, 0)
            logical = (display.logical_width // 2, display.logical_height // 2)
            physical = display.to_physical(*logical)
            self.assertTrue(display.contains(*physical))

    def test_real_window_inventory(self):
        windows = WindowManager(self.topology).list_windows(include_hidden=True)
        self.assertIsInstance(windows, tuple)
        # An empty inventory is valid on a fresh hosted desktop. Every returned
        # row must nevertheless survive the shipping provider validation.
        for window in windows:
            self.assertIsInstance(window, WindowInfo)
            self.assertTrue(window.window_id.strip())
            self.assertIsInstance(window.title, str)
            self.assertIsInstance(window.app, str)
            self.assertGreater(window.bounds.w, 0)
            self.assertGreater(window.bounds.h, 0)


if __name__ == "__main__":
    unittest.main()
