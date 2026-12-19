"""Nested receipt payload filtering + conformance child-env allowlist, stdlib only."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.conformance import CONFORMANT, check  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class NestedReceiptPayloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "receipts.jsonl"
        self.log = ReceiptLog(self.path)

    def test_nested_dict_screenshot_rejected_with_path(self):
        with self.assertRaises(ValueError) as ctx:
            self.log.append("decision", {"meta": {"screenshot": "frame.png"}})
        self.assertIn("meta.screenshot", str(ctx.exception))
        self.assertFalse(self.path.exists())

    def test_list_of_dicts_password_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self.log.append("decision", {"a": [{"ok": 1}, {"password": "x"}]})
        self.assertIn("a[1].password", str(ctx.exception))

    def test_forbidden_key_beyond_depth_cap_does_not_crash(self):
        payload = {"leaf": 1}
        for i in range(20):
            payload = {f"k{i}": payload}
        try:
            self.log.append("deep", payload)
        except ValueError:
            return  # rejecting an over-deep payload is acceptable too
        ok, detail = verify(self.path)
        self.assertTrue(ok, detail)

    def test_benign_nested_payload_written_and_verifies(self):
        rec = self.log.append("decision", {"meta": {"note": "ok", "count": 3},
                                          "items": [{"id": 1}, {"id": 2}]})
        self.assertEqual(rec["payload"]["meta"]["count"], 3)
        ok, detail = verify(self.path)
        self.assertTrue(ok, detail)

    def test_token_count_matches_top_level_rule(self):
        # Substring semantics: "token_count" contains "token", so the
        # top-level rule rejects it; nesting must behave identically.
        with self.assertRaises(ValueError):
            self.log.append("stats", {"token_count": 5})
        with self.assertRaises(ValueError):
            self.log.append("stats", {"usage": {"token_count": 5}})


EVALUATE = """\
import json
import os
import sys
from pathlib import Path

Path(__DUMP__).write_text(json.dumps(sorted(k.upper() for k in os.environ)), encoding="utf-8")
if Path(sys.argv[1]).name == "program_0":
    print(json.dumps({"score": 1.0, "passed": True}))
else:
    print(json.dumps({"score": 0.0, "passed": False}))
"""


class ConformanceChildEnvTests(unittest.TestCase):
    def test_child_env_is_allowlisted(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        dump = root / "env.json"
        task = root / "task-env"
        (task / "program_0").mkdir(parents=True)
        (task / "broken_program").mkdir()
        (task / "task.md").write_text("# Task\n", encoding="utf-8")
        (task / "spec.json").write_text(
            json.dumps({"metric": "score", "direction": "maximize"}), encoding="utf-8")
        (task / "evaluate.py").write_text(
            EVALUATE.replace("__DUMP__", repr(str(dump))), encoding="utf-8")
        for name in ("program_0", "broken_program"):
            (task / name / "main.py").write_text("", encoding="utf-8")

        with mock.patch.dict(os.environ, {"PYTHONPATH": "src",
                                         "FAKE_SECRET": "s3cr3t",
                                         "OPENAI_API_KEY": "sk-test"}):
            result = check(task)

        self.assertEqual(result.status, CONFORMANT, result.detail)
        keys = set(json.loads(dump.read_text(encoding="utf-8")))
        for leaked in ("PYTHONPATH", "FAKE_SECRET", "OPENAI_API_KEY"):
            self.assertNotIn(leaked, keys)
        self.assertIn("PATH", keys)


if __name__ == "__main__":
    unittest.main()
