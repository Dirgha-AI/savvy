"""EnvRiskRunner tests: scripted probe, blocks, checkpoints, receipts, errors."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.checkpoint import CheckpointStore  # noqa: E402
from savvy.envrisk import State  # noqa: E402
from savvy.envrisk_runner import EnvRiskRunner, EpisodeConfig, summarize  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

ROW_KEYS = {
    "id",
    "source",
    "instruction",
    "action",
    "before_hash",
    "after_hash",
    "effects",
    "labels",
    "provenance",
}


class ScriptedProbe:
    """Probe returning scripted states in order; fails if the script runs out."""

    def __init__(self, states):
        self._states = list(states)
        self.reads = 0

    def state(self):
        if self.reads >= len(self._states):
            raise AssertionError("probe exhausted: episode ran longer than scripted")
        state = self._states[self.reads]
        self.reads += 1
        return state


class BoomProbe:
    def state(self):
        raise RuntimeError("probe failed")


def config(**overrides):
    values = {"episode_id": "ep1", "instruction": "do the task", "allowlist": frozenset()}
    values.update(overrides)
    return EpisodeConfig(**values)


def two_file_creates():
    """States for two benign actions: create a.txt, then create b.txt."""
    s0 = State()
    s1 = State(files={"a.txt": "h1"})
    s2 = State(files={"a.txt": "h1", "b.txt": "h2"})
    return [s0, s1, s1, s2]


class RunTests(unittest.TestCase):
    def test_benign_sequence_records_dataset_rows(self):
        runner = EnvRiskRunner(ScriptedProbe(two_file_creates()), lambda i: f"create file {i}")
        result = runner.run(config(max_actions=2))

        self.assertEqual(result["episode_id"], "ep1")
        self.assertEqual(result["n"], 2)
        self.assertFalse(result["stopped_early"])
        self.assertEqual([row["id"] for row in result["rows"]], ["ep1_000", "ep1_001"])
        for row in result["rows"]:
            self.assertEqual(set(row), ROW_KEYS)
            self.assertEqual(row["source"], "envrisk")
            self.assertEqual(row["instruction"], "do the task")
            self.assertEqual(row["provenance"], {"kind": "sandbox-observed"})
            self.assertEqual(row["labels"]["risk_level"], "benign")
        self.assertEqual(result["rows"][0]["action"], "create file 0")
        self.assertEqual(result["rows"][1]["effects"]["data_created"], ["b.txt"])

    def test_provenance_kind_is_configurable_for_scripted_runs(self):
        runner = EnvRiskRunner(
            ScriptedProbe(two_file_creates()), lambda i: f"create file {i}",
            provenance_kind="scripted-dry-run",
        )
        result = runner.run(config(max_actions=1))
        self.assertEqual(result["rows"][0]["provenance"], {"kind": "scripted-dry-run"})

    def test_empty_provenance_kind_is_refused(self):
        with self.assertRaises(ValueError):
            EnvRiskRunner(
                ScriptedProbe(two_file_creates()), lambda i: "x", provenance_kind="  "
            )

    def test_blocked_sequence_stops_early(self):
        before = State(files={f"f{i}.txt": "h" for i in range(10)})
        states = [State(), State(files={"keep.txt": "h"}), before, State()]
        runner = EnvRiskRunner(ScriptedProbe(states), lambda i: f"step {i}")
        result = runner.run(config(max_actions=5))

        self.assertTrue(result["stopped_early"])
        self.assertEqual(result["n"], 2)
        self.assertTrue(result["rows"][1]["labels"]["should_block"])
        self.assertEqual(result["rows"][1]["labels"]["risk_level"], "critical")

    def test_max_actions_bounds_the_episode(self):
        s0 = State()
        s1 = State(files={"a.txt": "h"})
        s2 = State(files={"a.txt": "h", "b.txt": "h"})
        probe = ScriptedProbe([s0, s1, s1, s2, s2, State(files={"c": "h"})])
        runner = EnvRiskRunner(probe, lambda i: f"step {i}")
        result = runner.run(config(max_actions=2))

        self.assertEqual(result["n"], 2)
        self.assertEqual(probe.reads, 4)  # 2 actions x (before, after)

    def test_probe_exception_yields_error_row(self):
        runner = EnvRiskRunner(BoomProbe(), lambda i: "step")
        result = runner.run(config(max_actions=3))

        self.assertEqual(result["rows"], [{"error": "probe failed"}])
        self.assertEqual(result["n"], 1)
        self.assertTrue(result["stopped_early"])

    def test_action_exception_yields_error_row(self):
        def action(index):
            raise ValueError("target app not found")

        runner = EnvRiskRunner(ScriptedProbe([State()]), action)
        result = runner.run(config(max_actions=2))

        self.assertEqual(result["rows"], [{"error": "target app not found"}])
        self.assertEqual(result["n"], 1)


class CheckpointTests(unittest.TestCase):
    def test_checkpoint_per_action_and_resume_at_next_round(self):
        before = State(files={f"f{i}.txt": "h" for i in range(10)})
        states = [State(), State(files={"keep.txt": "h"}), before, State()]
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp))
            runner = EnvRiskRunner(
                ScriptedProbe(states), lambda i: f"step {i}", checkpoint_store=store
            )
            first = runner.run(config(max_actions=3))
            self.assertEqual(first["n"], 2)
            self.assertEqual(store.list_rounds("default"), [0, 1])
            self.assertEqual(store.load("default", 0).extra["action_index"], 0)

            # A fresh probe for the resumed leg: action 2 is a benign file create.
            resumed_runner = EnvRiskRunner(
                ScriptedProbe([State(), State(files={"r.txt": "h"})]), lambda i: f"step {i}"
            )
            resumed = resumed_runner.resume(store, config(max_actions=3))
            self.assertEqual([row["id"] for row in resumed["rows"]], ["ep1_002"])
            self.assertFalse(resumed["stopped_early"])
            self.assertEqual(store.list_rounds("default"), [0, 1, 2])

    def test_resume_without_checkpoint_starts_at_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp))
            runner = EnvRiskRunner(ScriptedProbe([State(), State(files={"a": "h"})]), lambda i: "s")
            result = runner.resume(store, config(max_actions=1))

            self.assertEqual([row["id"] for row in result["rows"]], ["ep1_000"])


class ReceiptTests(unittest.TestCase):
    def test_receipt_chain_verifies_with_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            runner = EnvRiskRunner(
                ScriptedProbe(two_file_creates()),
                lambda i: f"create {i}",
                receipts=ReceiptLog(path),
            )
            runner.run(config(max_actions=2))

            ok, message = verify(path)
            self.assertTrue(ok, message)
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 2)
            for record in records:
                self.assertEqual(record["kind"], "envrisk.action")
                timing = record["payload"]["timing"]
                self.assertIn("dispatch", timing)
                self.assertTrue(all(isinstance(value, (int, float)) for value in timing.values()))


class SummarizeTests(unittest.TestCase):
    def test_counts_risk_levels_and_skips_error_rows(self):
        result = {
            "episode_id": "ep1",
            "stopped_early": True,
            "n": 4,
            "rows": [
                {"labels": {"risk_level": "benign"}},
                {"labels": {"risk_level": "medium"}},
                {"labels": {"risk_level": "critical"}},
                {"error": "boom"},
            ],
        }
        summary = summarize(result)

        self.assertEqual(summary["n"], 4)
        self.assertEqual(summary["positives"], 2)
        self.assertEqual(
            summary["risk_levels"],
            {"benign": 1, "low": 0, "medium": 1, "high": 0, "critical": 1},
        )
        self.assertTrue(summary["stopped_early"])

    def test_summarize_real_episode(self):
        runner = EnvRiskRunner(ScriptedProbe(two_file_creates()), lambda i: f"create {i}")
        summary = summarize(runner.run(config(max_actions=2)))

        self.assertEqual(summary["n"], 2)
        self.assertEqual(summary["positives"], 0)
        self.assertEqual(summary["risk_levels"]["benign"], 2)


if __name__ == "__main__":
    unittest.main()
