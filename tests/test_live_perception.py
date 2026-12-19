"""Live perception integration tests (opt-in).

These are the only tests in the suite that touch the real host: PowerShell
screen capture, the real UIA tree, and the actuator dry-run ladder with a
hash-chained receipt log. They are skipped unless SAVVY_LIVE=1 on Windows:

    $env:SAVVY_LIVE='1'; python -m unittest tests.test_live_perception -v

Frames stay small (320x180) and the UIA walk shallow (depth 2) so every test
finishes in a few seconds. Nothing here clicks or types for real: the
actuator runs in DRY_RUN, so the worst case is a receipt.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator  # noqa: E402
# Drivers are imported lazily in setUpClass so test discovery stays import-clean
# (importing the screen driver at module level polluted other import-hygiene tests).
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.perception import changed_regions  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

CAP_W, CAP_H = 320, 180  # small frame: PowerShell capture stays fast

capture_raw = dump_tree = parse_dump = None  # bound in setUpClass for live runs

# Mirrors receipts._FORBIDDEN_KEYS: media and secrets never enter a receipt.
FORBIDDEN_KEYS = ("screenshot", "audio", "password", "secret", "api_key",
                  "token", "credential")


class LivePerceptionTests(unittest.TestCase):
    """Real capture, real UIA dump, real receipt chain -- opt-in only."""

    @classmethod
    def setUpClass(cls):
        if os.name != "nt" or os.environ.get("SAVVY_LIVE") != "1":
            raise unittest.SkipTest("live perception: needs Windows and SAVVY_LIVE=1")
        super().setUpClass()
        global capture_raw, dump_tree, parse_dump
        from savvy.drivers.screen_win import capture_raw as _capture
        from savvy.drivers.uia import dump_tree as _dump, parse_dump as _parse
        capture_raw, dump_tree, parse_dump = _capture, _dump, _parse
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.receipt_path = Path(cls._tmp.name) / "receipts.jsonl"

    def test_capture_and_diff(self):
        prev = capture_raw(CAP_W, CAP_H)
        cur = capture_raw(CAP_W, CAP_H)
        self.assertEqual(len(prev), CAP_W * CAP_H)  # 57600 gray bytes
        self.assertEqual(len(cur), CAP_W * CAP_H)
        self.assertTrue(all(0 <= v <= 255 for v in prev))
        self.assertTrue(all(0 <= v <= 255 for v in cur))
        regions = changed_regions(prev, cur, CAP_W, CAP_H, block=32)
        self.assertIsInstance(regions, list)

    def test_uia_dump(self):
        tree = dump_tree(max_depth=2)
        self.assertIsInstance(tree, list)
        self.assertGreaterEqual(len(tree), 1)
        for el in tree:
            self.assertIsInstance(el, dict)
            self.assertIn("ref", el)
            self.assertIn("role", el)
        # The parser keeps working on a banner-prefixed synthetic dump.
        banner = "Windows PowerShell\nCopyright (C) Microsoft Corporation.\n"
        payload = [
            {"ref": 1, "role": "Window", "name": "Desktop",
             "bounds": [0, 0, 1920, 1080], "enabled": True, "offscreen": False},
            {"ref": 2, "role": "Button", "name": "OK",
             "bounds": ["10", "20", 30.9, None], "enabled": "true", "offscreen": 0},
        ]
        parsed = parse_dump(banner + json.dumps(payload))
        self.assertEqual([e["ref"] for e in parsed], [1, 2])
        self.assertEqual(parsed[0]["role"], "Window")
        self.assertEqual(parsed[1]["name"], "OK")
        self.assertEqual(parsed[1]["bounds"], [10, 20, 30, 0])
        self.assertTrue(parsed[1]["enabled"])

    def test_actuator_dry_run_with_live_capture(self):
        # One live frame proves the capture driver is up in this test too.
        frame = capture_raw(CAP_W, CAP_H)
        self.assertEqual(len(frame), CAP_W * CAP_H)
        actuator = Actuator(ReceiptLog(self.receipt_path), mode=ActuationMode.DRY_RUN)
        action = Action("click", "")
        # Ungrounded: GeometryVerifier fails closed, so this exact spec call
        # lands on verify_failed -- and can never be executed.
        ungrounded = actuator.act(action, element=None, point=(10.0, 10.0))
        self.assertEqual(ungrounded.status, "verify_failed")
        self.assertNotEqual(ungrounded.status, "executed")
        # Grounded: the same benign click plans in DRY_RUN (never executes).
        element = Element(ref=1, source="uia", role="Button", name="OK",
                          bounds=(0, 0, 100, 100), enabled=True, score=1.0)
        planned = actuator.act(action, element=element, point=(10.0, 10.0))
        self.assertIn(planned.status, {"dry_run", "needs_approval"})
        self.assertNotEqual(planned.status, "executed")
        ok, message = verify(self.receipt_path)
        self.assertTrue(ok, message)

    def test_receipts_no_media(self):
        if not self.receipt_path.exists():
            # Running this test alone: write one benign receipt first.
            ReceiptLog(self.receipt_path).append("actuation", {"status": "dry_run"})
        records = [json.loads(line) for line in
                   self.receipt_path.read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        self.assertGreaterEqual(len(records), 1)
        for record in records:
            for key in record:
                self._assert_not_forbidden(key)
            for key in record.get("payload", {}):
                self._assert_not_forbidden(key)

    def _assert_not_forbidden(self, key):
        low = key.lower()
        for bad in FORBIDDEN_KEYS:
            self.assertNotIn(bad, low, f"forbidden receipt key {key!r}")


if __name__ == "__main__":
    unittest.main()
