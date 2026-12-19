"""Resume helpers: torn JSONL tails, per-source plans, budgets, append mode."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.resume import (  # noqa: E402
    GRACE_S,
    append_mode,
    count_rows_by_source,
    plan_resume,
    should_stop,
    trim_torn_tail,
)


def row(source: str, index: int) -> str:
    """One ms-swift SFT row as prepare_dataset writes it."""
    return json.dumps(
        {
            "messages": [
                {"role": "user", "content": "<image>Click on the button."},
                {"role": "assistant", "content": "0.500,0.500"},
            ],
            "images": [f"/data/savvy-sft/images/{source}/{index:06d}.jpg"],
        }
    ) + "\n"


class CountRowsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "train.jsonl"

    def test_missing_file_is_empty(self):
        self.assertEqual(count_rows_by_source(self.path), {})

    def test_counts_per_source(self):
        self.path.write_text(
            row("amex-8k", 0) + row("amex-8k", 1) + row("grounding-anything-gui", 0),
            encoding="utf-8",
        )
        self.assertEqual(
            count_rows_by_source(self.path),
            {"amex-8k": 2, "grounding-anything-gui": 1},
        )

    def test_truncated_last_line_is_tolerated_and_reported(self):
        self.path.write_text(
            row("amex-8k", 0) + row("amex-8k", 1) + '{"messages": [{"role": "user", "cont',
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            counts = count_rows_by_source(self.path)
        self.assertEqual(counts, {"amex-8k": 2})
        self.assertIn("bad line", stderr.getvalue())
        self.assertIn(":3:", stderr.getvalue())

    def test_rows_after_a_bad_line_are_not_counted(self):
        self.path.write_text(
            row("amex-8k", 0) + "not json\n" + row("amex-8k", 1), encoding="utf-8"
        )
        with redirect_stderr(io.StringIO()):
            self.assertEqual(count_rows_by_source(self.path), {"amex-8k": 1})

    def test_rows_without_a_source_directory_are_skipped(self):
        self.path.write_text(
            json.dumps({"images": []}) + "\n"
            + json.dumps({"images": ["bare-filename.jpg"]}) + "\n"
            + row("amex-8k", 0),
            encoding="utf-8",
        )
        self.assertEqual(count_rows_by_source(self.path), {"amex-8k": 1})

    def test_custom_key(self):
        self.path.write_text(
            json.dumps({"shots": ["/x/amex-8k/000000.jpg"], "images": ["/x/other/0.jpg"]})
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(count_rows_by_source(self.path, key="shots"), {"amex-8k": 1})
        self.assertEqual(count_rows_by_source(self.path, key="missing"), {})


class PlanResumeTests(unittest.TestCase):
    def test_remaining_is_cap_minus_done(self):
        self.assertEqual(
            plan_resume({"a": 10, "b": 0}, ["a", "b"], 100),
            {"a": 90, "b": 100},
        )

    def test_unknown_source_gets_the_full_cap(self):
        self.assertEqual(plan_resume({}, ["a"], 7), {"a": 7})

    def test_at_or_over_cap_is_zero_never_negative(self):
        self.assertEqual(plan_resume({"a": 7, "b": 9}, ["a", "b"], 7), {"a": 0, "b": 0})

    def test_non_positive_cap_plans_nothing(self):
        self.assertEqual(plan_resume({"a": 3}, ["a", "b"], 0), {"a": 0, "b": 0})
        self.assertEqual(plan_resume({"a": 3}, ["a"], -5), {"a": 0})


class ShouldStopTests(unittest.TestCase):
    def test_no_budget_never_stops(self):
        self.assertFalse(should_stop(0, 10**9, 0))
        self.assertFalse(should_stop(0, 10**9, -60))

    def test_stops_at_budget_minus_grace(self):
        budget = 600
        self.assertFalse(should_stop(0, budget - GRACE_S - 1, budget))
        self.assertTrue(should_stop(0, budget - GRACE_S, budget))
        self.assertTrue(should_stop(0, budget, budget))

    def test_elapsed_is_relative_to_started(self):
        started = 1000.0
        self.assertFalse(should_stop(started, started + 10, 600))
        self.assertTrue(should_stop(started, started + 600 - GRACE_S, 600))

    def test_budget_shorter_than_grace_has_no_room_to_work(self):
        self.assertTrue(should_stop(0, 0, GRACE_S / 2))


class AppendModeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "train.jsonl"

    def test_missing_or_empty_file_is_write(self):
        self.assertEqual(append_mode(self.path), "w")
        self.path.write_text("", encoding="utf-8")
        self.assertEqual(append_mode(self.path), "w")
        self.path.write_text("\n\n", encoding="utf-8")
        self.assertEqual(append_mode(self.path), "w")

    def test_file_with_rows_is_append(self):
        self.path.write_text(row("a", 0), encoding="utf-8")
        self.assertEqual(append_mode(self.path), "a")

    def test_torn_last_line_still_counts_as_rows(self):
        self.path.write_text(
            row("a", 0) + '{"images": ["/x/a/000001.jp', encoding="utf-8"
        )
        self.assertEqual(append_mode(self.path), "a")


class TrimTornTailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "train.jsonl"

    def test_missing_file_is_zero(self):
        self.assertEqual(trim_torn_tail(self.path), 0)

    def test_clean_file_is_untouched(self):
        text = row("a", 0)
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(trim_torn_tail(self.path), 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_torn_tail_is_dropped_then_append_stays_valid(self):
        torn = '{"torn": '
        self.path.write_text(row("a", 0) + torn, encoding="utf-8")
        self.assertEqual(append_mode(self.path), "a")
        self.assertEqual(trim_torn_tail(self.path, chunk=4), len(torn))
        self.assertEqual(self.path.read_text(encoding="utf-8"), row("a", 0))
        with self.path.open("a", encoding="utf-8") as out:
            out.write(row("a", 1))
        self.assertEqual(count_rows_by_source(self.path), {"a": 2})

    def test_file_with_only_a_torn_line_becomes_empty(self):
        self.path.write_text('{"torn": ', encoding="utf-8")
        self.assertEqual(trim_torn_tail(self.path), len('{"torn": '))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "")
        self.assertEqual(append_mode(self.path), "w")


class RoundtripTests(unittest.TestCase):
    """Count -> plan -> append -> count again, the way prepare_dataset uses it."""

    def test_resume_roundtrip_in_a_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "train.jsonl"
            sources, cap = ["a", "b"], 3
            # First run: "a" is complete, "b" is half done, then the writer dies.
            path.write_text(
                row("a", 0) + row("a", 1) + row("a", 2) + row("b", 0) + '{"torn": ',
                encoding="utf-8",
            )
            with redirect_stderr(io.StringIO()):
                existing = count_rows_by_source(path)
            self.assertEqual(existing, {"a": 3, "b": 1})
            self.assertEqual(plan_resume(existing, sources, cap), {"a": 0, "b": 2})

            # prepare_dataset repairs the torn tail, then appends.
            self.assertEqual(trim_torn_tail(path), len('{"torn": '))
            mode = append_mode(path)
            self.assertEqual(mode, "a")
            with path.open(mode, encoding="utf-8") as out:
                for index in range(1, 3):
                    out.write(row("b", index))

            self.assertEqual(count_rows_by_source(path), {"a": 3, "b": 3})
            self.assertEqual(
                plan_resume(count_rows_by_source(path), sources, cap),
                {"a": 0, "b": 0},
            )


if __name__ == "__main__":
    unittest.main()
