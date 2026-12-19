"""Matched-prompt SFT rows: pure transforms and JSONL rewrite (offline, no PIL/modal)."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.sft_rows import (  # noqa: E402
    MATCHED_MARKER,
    extract_instruction,
    format_eval_user,
    to_matched_row,
    write_matched_jsonl,
)


def legacy_row(instruction="settings gear icon", answer="0.123,0.456",
               index=0, source="amex-8k", **extra):
    """One row as prepare_dataset writes it (legacy prompt, cx,cy answer)."""
    row = {
        "messages": [
            {"role": "user",
             "content": f"<image>Click on the {instruction}. Answer with the click point."},
            {"role": "assistant", "content": answer},
        ],
        "images": [f"/data/savvy-sft-4mp/images/{source}/{index:06d}.jpg"],
    }
    row.update(extra)
    return row


def expected_user(instruction):
    """Independent literal spelling of the eval prompt in modal/screenspot_eval.py."""
    return (
        "<image>"
        f"Click on the {instruction}. Reply with ONLY a JSON object "
        '{"x": <0-1>, "y": <0-1>} giving the click point in normalized coordinates.'
    )


class ToMatchedRowTests(unittest.TestCase):
    def test_realistic_row_transforms_exactly(self):
        row = legacy_row(extra_key={"keep": True})
        original = copy.deepcopy(row)
        out = to_matched_row(row)
        self.assertIsNotNone(out)
        self.assertEqual(
            out["messages"][0]["content"],
            '<image>Click on the settings gear icon. Reply with ONLY a JSON object '
            '{"x": <0-1>, "y": <0-1>} giving the click point in normalized coordinates.',
        )
        self.assertEqual(out["messages"][0]["content"], expected_user("settings gear icon"))
        self.assertEqual(out["messages"][1]["content"], '{"x": 0.123, "y": 0.456}')
        self.assertEqual(out["messages"][0]["role"], "user")
        self.assertEqual(out["messages"][1]["role"], "assistant")
        self.assertEqual(out["images"], ["/data/savvy-sft-4mp/images/amex-8k/000000.jpg"])
        self.assertEqual(out["extra_key"], {"keep": True})
        self.assertIn(MATCHED_MARKER, out["messages"][0]["content"])
        self.assertEqual(row, original)  # input never mutated

    def test_instruction_ending_in_period_round_trips(self):
        out = to_matched_row(legacy_row(instruction="Open the menu."))
        self.assertEqual(out["messages"][0]["content"], expected_user("Open the menu."))

    def test_instruction_with_quotes_braces_and_percent_round_trips(self):
        instruction = 'the "Save" button {v2.0} 100% ready?'
        out = to_matched_row(legacy_row(instruction=instruction))
        self.assertEqual(out["messages"][0]["content"], expected_user(instruction))
        self.assertEqual(extract_instruction(legacy_row(instruction)["messages"][0]["content"]), instruction)

    def test_instruction_round_trip_direct(self):
        for instruction in ("OK", "the settings gear icon", "button (top-right)", "a. b. c."):
            with self.subTest(instruction=instruction):
                content = f"<image>Click on the {instruction}. Answer with the click point."
                self.assertEqual(extract_instruction(content), instruction)
                self.assertEqual(format_eval_user(instruction), expected_user(instruction))

    def test_trailing_zeros_keep_three_decimals(self):
        out = to_matched_row(legacy_row(answer="0.100,0.250"))
        self.assertEqual(out["messages"][1]["content"], '{"x": 0.100, "y": 0.250}')

    def test_boundary_points_are_valid(self):
        for answer, expected in (
            ("0.000,0.000", '{"x": 0.000, "y": 0.000}'),
            ("1.000,1.000", '{"x": 1.000, "y": 1.000}'),
            ("0.000,1.000", '{"x": 0.000, "y": 1.000}'),
            ("1.0,0.5", '{"x": 1.000, "y": 0.500}'),
        ):
            with self.subTest(answer=answer):
                out = to_matched_row(legacy_row(answer=answer))
                self.assertEqual(out["messages"][1]["content"], expected)

    def test_already_matched_row_is_returned_unchanged(self):
        row = legacy_row()
        matched = to_matched_row(row)
        again = to_matched_row(matched)
        self.assertIs(again, matched)
        self.assertEqual(again, matched)
        custom = copy.deepcopy(matched)
        custom["source_tag"] = "kept"
        self.assertIs(to_matched_row(custom), custom)

    def test_transform_is_idempotent_and_deterministic(self):
        row = legacy_row()
        first = to_matched_row(row)
        second = to_matched_row(first)
        repeat = to_matched_row(row)
        self.assertEqual(first, second)
        self.assertEqual(first, repeat)

    def test_extra_keys_and_message_keys_preserved(self):
        row = legacy_row()
        row["messages"][0]["name"] = "u"
        row["messages"][1]["loss"] = False
        row["id"] = 7
        out = to_matched_row(row)
        self.assertEqual(out["messages"][0]["name"], "u")
        self.assertEqual(out["messages"][1]["loss"], False)
        self.assertEqual(out["id"], 7)
        self.assertEqual(out["images"], row["images"])

    def test_duplicate_or_wrong_role_messages_return_none(self):
        row = legacy_row()
        user = row["messages"][0]
        assistant = row["messages"][1]
        cases = [
            [user],  # missing assistant
            [user, user],  # duplicate user instead of assistant
            [assistant, user],  # swapped roles
            [user, assistant, assistant],  # duplicate assistant message
            [user, assistant, user],
            [user, {"role": "system", "content": "x"}],
        ]
        for messages in cases:
            with self.subTest(messages=messages):
                bad = legacy_row()
                bad["messages"] = messages
                self.assertIsNone(to_matched_row(bad))

    def test_malformed_rows_return_none(self):
        cases = [
            None,
            [],
            "not a row",
            {},
            {"messages": [], "images": ["/x.jpg"]},
            {"messages": "nope", "images": ["/x.jpg"]},
        ]
        base = legacy_row()
        no_prefix = copy.deepcopy(base)
        no_prefix["messages"][0]["content"] = "Click on the x. Answer with the click point."
        no_suffix = copy.deepcopy(base)
        no_suffix["messages"][0]["content"] = "<image>Click on the x."
        blank_instr = copy.deepcopy(base)
        blank_instr["messages"][0]["content"] = "<image>Click on the . Answer with the click point."
        no_images = copy.deepcopy(base)
        del no_images["images"]
        empty_images = copy.deepcopy(base)
        empty_images["images"] = []
        bad_answer = copy.deepcopy(base)
        bad_answer["messages"][1]["content"] = "0.123;0.456"
        text_answer = copy.deepcopy(base)
        text_answer["messages"][1]["content"] = "center"
        nan_answer = copy.deepcopy(base)
        nan_answer["messages"][1]["content"] = "nan,0.5"
        inf_answer = copy.deepcopy(base)
        inf_answer["messages"][1]["content"] = "inf,0.5"
        extra_field_answer = copy.deepcopy(base)
        extra_field_answer["messages"][1]["content"] = "0.1,0.2,0.3"
        non_str = copy.deepcopy(base)
        non_str["messages"][0]["content"] = None
        cases.extend([
            no_prefix, no_suffix, blank_instr, no_images, empty_images,
            bad_answer, text_answer, nan_answer, inf_answer, extra_field_answer, non_str,
        ])
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNone(to_matched_row(case))

    def test_out_of_range_points_return_none(self):
        for answer in ("1.001,0.500", "0.500,-0.001", "-0.5,0.5", "2,3", "1.5,1.5"):
            with self.subTest(answer=answer):
                self.assertIsNone(to_matched_row(legacy_row(answer=answer)))


class WriteMatchedJsonlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.src = self.dir / "train.jsonl"
        self.dst = self.dir / "train-matched.jsonl"

    def write_lines(self, path, rows):
        with path.open("w", encoding="utf-8") as out:
            for row in rows:
                if isinstance(row, str):
                    out.write(row + "\n")
                else:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def read_rows(self, path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_row_count_preserved_on_synthetic_file(self):
        rows = [legacy_row(instruction=f"icon {i}", answer=f"0.{i}00,0.500", index=i) for i in range(3)]
        self.write_lines(self.src, rows)
        counts = write_matched_jsonl(self.src, self.dst)
        self.assertEqual(counts, {"rows": 3, "converted": 3, "skipped": 0, "already_matched": 0})
        out = self.read_rows(self.dst)
        self.assertEqual(len(out), 3)
        for original, matched in zip(rows, out):
            self.assertEqual(matched, to_matched_row(original))
            self.assertEqual(matched["images"], original["images"])
        self.assertEqual(len(self.read_rows(self.src)), 3)  # source untouched
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["train-matched.jsonl", "train.jsonl"])

    def test_skips_malformed_out_of_range_and_duplicate_rows(self):
        good = legacy_row(instruction="first", answer="0.100,0.200", index=0)
        out_of_range = legacy_row(instruction="bad", answer="1.500,0.500", index=1)
        duplicate = copy.deepcopy(good)
        other_image = legacy_row(instruction="first", answer="0.100,0.200", index=2)
        self.write_lines(self.src, [
            good,
            "{not valid json",
            "",
            out_of_range,
            duplicate,
            other_image,
            legacy_row(instruction="no answer", answer="bad", index=3),
        ])
        counts = write_matched_jsonl(self.src, self.dst)
        self.assertEqual(counts, {"rows": 6, "converted": 2, "skipped": 4, "already_matched": 0})
        out = self.read_rows(self.dst)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["messages"][0]["content"], expected_user("first"))
        self.assertEqual(out[0]["images"], good["images"])
        self.assertEqual(out[1]["images"], other_image["images"])

    def test_already_matched_file_is_idempotent(self):
        rows = [to_matched_row(legacy_row(instruction=f"item {i}", index=i)) for i in range(3)]
        self.write_lines(self.src, rows)
        counts = write_matched_jsonl(self.src, self.dst)
        self.assertEqual(counts, {"rows": 3, "converted": 0, "skipped": 0, "already_matched": 3})
        second = self.dir / "train-matched-2.jsonl"
        counts2 = write_matched_jsonl(self.dst, second)
        self.assertEqual(counts2, {"rows": 3, "converted": 0, "skipped": 0, "already_matched": 3})
        self.assertEqual(self.dst.read_text(encoding="utf-8"), second.read_text(encoding="utf-8"))
        self.assertEqual(self.read_rows(second), rows)

    def test_in_place_rewrite_is_safe(self):
        rows = [to_matched_row(legacy_row(index=0)), legacy_row(index=1)]
        self.write_lines(self.src, rows)  # mix of matched and legacy
        counts = write_matched_jsonl(self.src, self.src)
        self.assertEqual(counts, {"rows": 2, "converted": 1, "skipped": 0, "already_matched": 1})
        out = self.read_rows(self.src)
        self.assertEqual(len(out), 2)
        self.assertTrue(all(MATCHED_MARKER in r["messages"][0]["content"] for r in out))
        self.assertEqual([p.name for p in self.dir.iterdir()], ["train.jsonl"])

    def test_missing_source_raises_and_leaves_no_temp(self):
        with self.assertRaises(FileNotFoundError):
            write_matched_jsonl(self.src, self.dst)
        self.assertFalse(self.dst.exists())
        self.assertEqual(list(self.dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
