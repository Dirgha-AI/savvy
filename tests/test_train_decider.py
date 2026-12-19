"""Unit tests for the stdlib data-prep helpers in scripts/train_decider.py (no torch needed)."""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import train_decider as td  # noqa: E402


def row(**overrides):
    base = {
        "id": "x-1",
        "instruction": "Open the settings page",
        "action": "Left-click the 'Settings' menu at (10, 20).",
        "target_role": "menu-item",
        "target_name": "Settings",
        "label": 0,
        "task_id": "t-1",
        "split": "train",
    }
    base.update(overrides)
    return base


class ToExamplesTest(unittest.TestCase):
    def test_text_contains_instruction_action_target_and_label(self):
        examples = td.to_examples([row(label=1)])
        self.assertEqual(len(examples), 1)
        text = examples[0]["text"]
        self.assertIn("Instruction: Open the settings page", text)
        self.assertIn("Action: Left-click the 'Settings' menu at (10, 20).", text)
        self.assertIn("Target: menu-item Settings", text)
        self.assertEqual(examples[0]["label"], 1)

    def test_label_zero_is_kept(self):
        self.assertEqual(td.to_examples([row(label=0)])[0]["label"], 0)

    def test_invalid_label_raises(self):
        with self.assertRaises(ValueError):
            td.to_examples([row(label=2)])


class GroupSplitTest(unittest.TestCase):
    def test_clean_data_groups_by_split(self):
        rows = [
            row(task_id="a", split="train"),
            row(task_id="b", split="train"),
            row(task_id="c", split="valid"),
            row(task_id="d", split="test"),
        ]
        grouped = td.group_split(rows)
        self.assertEqual(grouped["train"], ["a", "b"])
        self.assertEqual(grouped["valid"], ["c"])
        self.assertEqual(grouped["test"], ["d"])

    def test_task_id_in_two_splits_raises(self):
        rows = [row(task_id="leaky", split="train"), row(task_id="leaky", split="test")]
        with self.assertRaises(ValueError):
            td.group_split(rows)


class SplitStatsTest(unittest.TestCase):
    def test_counts_by_split_and_label(self):
        rows = [
            row(split="train", label=1),
            row(split="train", label=0),
            row(split="train", label=0),
            row(split="valid", label=1),
        ]
        stats = td.split_stats(rows)
        self.assertEqual(stats["train"], {"n": 3, "label_0": 2, "label_1": 1})
        self.assertEqual(stats["valid"], {"n": 1, "label_0": 0, "label_1": 1})


if __name__ == "__main__":
    unittest.main()
