"""Adapter references: parsing, checkpoint ordering, latest pick, description."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.adapter_ref import (  # noqa: E402
    DEFAULT_BASE,
    checkpoint_sort_key,
    describe,
    parse_adapter_ref,
    pick_latest_checkpoint,
)


class ParseAdapterRefTests(unittest.TestCase):
    def test_full_ref(self):
        self.assertEqual(
            parse_adapter_ref(
                "base=Qwen/Qwen3-VL-4B-Instruct,adapter=/models/grounder-v0/checkpoint-2000"
            ),
            ("Qwen/Qwen3-VL-4B-Instruct", "/models/grounder-v0/checkpoint-2000"),
        )

    def test_bare_path_uses_default_base(self):
        self.assertEqual(
            parse_adapter_ref("/models/grounder-v0"), (DEFAULT_BASE, "/models/grounder-v0")
        )

    def test_adapter_only_defaults_base(self):
        self.assertEqual(
            parse_adapter_ref("adapter=/models/grounder-v0"),
            (DEFAULT_BASE, "/models/grounder-v0"),
        )

    def test_whitespace_is_tolerated(self):
        self.assertEqual(
            parse_adapter_ref(" base = Qwen/Qwen3-VL-4B-Instruct , adapter = /models/x "),
            ("Qwen/Qwen3-VL-4B-Instruct", "/models/x"),
        )

    def test_empty_reference_is_rejected(self):
        for text in ("", "   "):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "empty"):
                    parse_adapter_ref(text)

    def test_missing_adapter_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "adapter"):
            parse_adapter_ref("base=Qwen/Qwen3-VL-4B-Instruct")

    def test_empty_adapter_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "adapter"):
            parse_adapter_ref("base=Qwen/Qwen3-VL-4B-Instruct,adapter=")

    def test_empty_base_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "base"):
            parse_adapter_ref("base=,adapter=/models/grounder-v0")

    def test_relative_bare_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            parse_adapter_ref("models/grounder-v0")

    def test_relative_adapter_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            parse_adapter_ref("adapter=grounder-v0")

    def test_unknown_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown"):
            parse_adapter_ref("base=Qwen/Qwen3-VL-4B-Instruct,adaptor=/models/x")

    def test_duplicate_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse_adapter_ref("adapter=/models/a,adapter=/models/b")

    def test_malformed_field_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "malformed"):
            parse_adapter_ref("base=Qwen/Qwen3-VL-4B-Instruct,/models/x")

    def test_windows_drive_path_is_absolute(self):
        self.assertEqual(
            parse_adapter_ref(r"C:\models\grounder-v0"),
            (DEFAULT_BASE, r"C:\models\grounder-v0"),
        )


class CheckpointSortKeyTests(unittest.TestCase):
    def test_numeric_not_lexicographic_order(self):
        names = ["checkpoint-2000", "checkpoint-1000", "checkpoint-900"]
        self.assertEqual(
            sorted(names, key=checkpoint_sort_key),
            ["checkpoint-900", "checkpoint-1000", "checkpoint-2000"],
        )

    def test_non_checkpoints_sort_last_deterministically(self):
        names = ["adapter_model.safetensors", "checkpoint-500", "README.md", "checkpoint-1000"]
        self.assertEqual(
            sorted(names, key=checkpoint_sort_key),
            ["checkpoint-500", "checkpoint-1000", "README.md", "adapter_model.safetensors"],
        )

    def test_malformed_checkpoint_names_are_not_checkpoints(self):
        newest = checkpoint_sort_key("checkpoint-1000")
        for name in ("checkpoint-", "checkpoint-abc", "checkpoint-1000.bak", "Checkpoint-1000"):
            with self.subTest(name=name):
                self.assertGreater(checkpoint_sort_key(name)[0], newest[0])


class PickLatestCheckpointTests(unittest.TestCase):
    def test_newest_numeric(self):
        self.assertEqual(
            pick_latest_checkpoint(["checkpoint-1000", "checkpoint-2000", "checkpoint-900"]),
            "checkpoint-2000",
        )

    def test_none_without_checkpoints(self):
        self.assertIsNone(pick_latest_checkpoint([]))
        self.assertIsNone(pick_latest_checkpoint(["adapter_model.safetensors", "README.md"]))

    def test_ignores_non_checkpoint_names(self):
        self.assertEqual(
            pick_latest_checkpoint(["README.md", "checkpoint-500"]), "checkpoint-500"
        )


class DescribeTests(unittest.TestCase):
    def test_one_line_naming_base_and_adapter(self):
        line = describe(("Qwen/Qwen3-VL-4B-Instruct", "/models/grounder-v0/checkpoint-2000"))
        self.assertEqual(
            line,
            "adapter eval: base=Qwen/Qwen3-VL-4B-Instruct adapter=/models/grounder-v0/checkpoint-2000",
        )
        self.assertNotIn("\n", line)


if __name__ == "__main__":
    unittest.main()
