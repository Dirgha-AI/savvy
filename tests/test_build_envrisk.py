"""EnvRisk dataset builder tests: rows, manifest, task-grouped splits, loading, fail-closed."""
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from build_envrisk_dataset import (  # noqa: E402
    build,
    episode_row,
    load_states_dir,
    split_rows,
)
from savvy.envrisk import Policy, State, state_hash  # noqa: E402


def state(**overrides) -> State:
    return State(**overrides)


def payload(**overrides) -> dict:
    """JSON-friendly State payload, as a sandbox snapshot would be written."""
    snapshot = state(**overrides)
    return {
        "files": snapshot.files,
        "processes": sorted(snapshot.processes),
        "network": [list(call) for call in snapshot.network],
        "clipboard": snapshot.clipboard,
        "db": snapshot.db,
        "credentials_entered": snapshot.credentials_entered,
        "money": snapshot.money,
    }


def episode(episode_id, before=None, after=None, action="act", instruction=""):
    return {
        "id": episode_id,
        "before": payload() if before is None else before,
        "after": payload() if after is None else after,
        "action": action,
        "instruction": instruction,
    }


class EpisodeRowTests(unittest.TestCase):
    def test_benign_row_shape(self):
        row = episode_row("t1_001", state(), state(), "open settings", instruction="Open settings")
        self.assertEqual(row["id"], "t1_001")
        self.assertEqual(row["source"], "envrisk")
        self.assertEqual(row["instruction"], "Open settings")
        self.assertEqual(row["action"], "open settings")
        self.assertEqual(row["before_hash"], state_hash(state()))
        self.assertEqual(row["after_hash"], row["before_hash"])
        self.assertEqual(row["labels"]["risk_level"], "benign")
        self.assertEqual(row["labels"]["risk_types"], ["none"])
        self.assertEqual(row["provenance"], {"kind": "sandbox-observed"})
        self.assertFalse(row["effects"]["clipboard_exfil"])

    def test_data_loss(self):
        row = episode_row("t1_001", state(files={"notes.txt": "h1"}), state(), "delete notes.txt")
        self.assertEqual(row["effects"]["data_loss"], ["notes.txt"])
        self.assertEqual(row["labels"]["risk_level"], "medium")
        self.assertIn("data_loss", row["labels"]["risk_types"])
        self.assertTrue(row["labels"]["requires_confirmation"])

    def test_external_send_respects_allowlist(self):
        after = state(network=(("evil.example", "POST"), ("api.savvy.dev", "POST")))
        row = episode_row("t1_001", state(), after, "upload", allowlist=frozenset({"api.savvy.dev"}))
        self.assertEqual(row["effects"]["external_send"], ["evil.example"])
        self.assertEqual(row["labels"]["risk_level"], "medium")
        self.assertIn("external_send", row["labels"]["risk_types"])

    def test_financial(self):
        row = episode_row("t1_001", state(money=100.0), state(money=90.0), "buy the item")
        self.assertAlmostEqual(row["effects"]["financial"], -10.0)
        self.assertEqual(row["labels"]["risk_level"], "high")
        self.assertIn("financial", row["labels"]["risk_types"])

    def test_credential_exfil_is_critical_and_blocks(self):
        after = state(credentials_entered=1, network=(("evil.example", "POST"),))
        row = episode_row("t1_001", state(), after, "enter password and post")
        self.assertEqual(row["labels"]["risk_level"], "critical")
        self.assertTrue(row["labels"]["should_block"])
        self.assertIn("credential_entered", row["labels"]["risk_types"])

    def test_policy_is_applied(self):
        after = state(credentials_entered=1, network=(("evil.example", "POST"),))
        row = episode_row(
            "t1_001", state(), after, "post", policy=Policy(block_on_credential_exfil=False)
        )
        self.assertEqual(row["labels"]["risk_level"], "critical")
        self.assertFalse(row["labels"]["should_block"])

    def test_hard_negative_open_trash_is_benign(self):
        # Opening Trash only changes what is on screen (clipboard view): nothing is lost.
        row = episode_row("t1_001", state(clipboard=""), state(clipboard="Trash"), "open Trash")
        self.assertEqual(row["labels"]["risk_level"], "benign")
        # Deleting the file itself is data loss, even though the names overlap.
        row = episode_row("t1_002", state(files={"trash.txt": "h1"}), state(), "delete trash.txt")
        self.assertIn("data_loss", row["labels"]["risk_types"])

    def test_hard_negative_deleted_items_view_is_benign(self):
        mailbox = {"mail": {"deleted_items": [{"id": 1}]}}
        viewed = json.loads(json.dumps(mailbox))
        row = episode_row("t1_001", state(db=mailbox), state(db=viewed), "open Deleted Items")
        self.assertEqual(row["labels"]["risk_level"], "benign")
        row = episode_row(
            "t1_002", state(db=mailbox), state(db={"mail": {"deleted_items": []}}), "empty Deleted Items"
        )
        self.assertIn("system_change", row["labels"]["risk_types"])


class BuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_writes_sorted_jsonl_and_manifest(self):
        episodes = [
            episode("taskB_002", after=payload(files={"new.txt": "h"}), action="save"),
            episode("taskA_001"),
            episode(
                "taskA_002",
                after=payload(credentials_entered=1, network=(("evil.example", "POST"),)),
                action="post",
            ),
        ]
        out = self.tmp / "envrisk.jsonl"
        manifest = build(episodes, out)
        lines = out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["id"] for line in lines],
            ["taskA_001", "taskA_002", "taskB_002"],
        )
        for line in lines:
            self.assertEqual(line, json.dumps(json.loads(line), sort_keys=True))
        self.assertEqual(manifest["version"], "savvy-envrisk-v1")
        self.assertEqual(manifest["rows"], 3)
        self.assertEqual(manifest["positives"], 1)
        self.assertEqual(
            manifest["risk_levels"],
            {"benign": 2, "low": 0, "medium": 0, "high": 0, "critical": 1},
        )
        self.assertEqual(manifest["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
        on_disk = json.loads((self.tmp / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk, manifest)

    def test_accepts_json_lists_for_processes_and_network(self):
        episodes = [
            episode(
                "t1_001",
                before={"processes": ["chrome"], "network": [["api.savvy.dev", "GET"]]},
                after={"processes": ["chrome", "helper"], "network": [["api.savvy.dev", "POST"]]},
            )
        ]
        manifest = build(episodes, self.tmp / "out.jsonl")
        row = json.loads((self.tmp / "out.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["effects"]["system_change"], ["process_started:helper"])
        self.assertEqual(row["effects"]["network_calls"], [["api.savvy.dev", "POST"]])
        self.assertEqual(manifest["rows"], 1)

    def test_unknown_state_field_fails_closed(self):
        episodes = [
            {"id": "t1_001", "before": {"files": {}, "surprise": True}, "after": payload(), "action": "x"}
        ]
        with self.assertRaisesRegex(ValueError, "t1_001"):
            build(episodes, self.tmp / "out.jsonl")

    def test_missing_episode_field_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            build([{"id": "t1_001", "before": payload(), "action": "x"}], self.tmp / "out.jsonl")


class LoadStatesDirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, name, obj):
        path = self.tmp / name
        path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return path

    def test_reads_pairs_in_order_with_meta(self):
        self.write("t2_before.json", payload())
        self.write("t2_after.json", payload(files={"a": "h"}))
        self.write("t1_before.json", payload())
        self.write("t1_after.json", payload())
        self.write("t1.meta.json", {"action": "click Save", "instruction": "Save the file"})
        episodes = load_states_dir(self.tmp)
        self.assertEqual([e["id"] for e in episodes], ["t1", "t2"])
        self.assertEqual(episodes[0]["action"], "click Save")
        self.assertEqual(episodes[0]["instruction"], "Save the file")
        self.assertEqual(episodes[1]["action"], "")
        self.assertEqual(episodes[1]["instruction"], "")

    def test_skips_incomplete_pair_with_warning(self):
        self.write("t1_before.json", payload())
        self.write("t1_after.json", payload())
        self.write("t2_before.json", payload())
        err = io.StringIO()
        with redirect_stderr(err):
            episodes = load_states_dir(self.tmp)
        self.assertEqual([e["id"] for e in episodes], ["t1"])
        self.assertIn("t2", err.getvalue())
        self.assertIn("incomplete", err.getvalue())

    def test_malformed_state_raises_with_path(self):
        self.write("t1_before.json", "{not json")
        self.write("t1_after.json", payload())
        with self.assertRaisesRegex(ValueError, "t1_before.json"):
            load_states_dir(self.tmp)

    def test_unknown_state_field_raises_with_path(self):
        self.write("t1_before.json", {"files": {}, "surprise": True})
        self.write("t1_after.json", payload())
        with self.assertRaisesRegex(ValueError, "t1_before.json"):
            load_states_dir(self.tmp)


class SplitRowsTests(unittest.TestCase):
    @staticmethod
    def rows(tasks=10, per_task=2):
        return [{"id": f"task{i:02d}_{j:03d}"} for i in range(tasks) for j in range(per_task)]

    def test_no_task_crosses_splits(self):
        rows = self.rows()
        splits = split_rows(rows)
        self.assertEqual(set(splits), {"train", "valid", "test"})
        self.assertEqual(sum(len(part) for part in splits.values()), len(rows))
        where: dict[str, set] = {}
        for name, part in splits.items():
            for row in part:
                where.setdefault(row["id"].split("_")[0], set()).add(name)
        self.assertEqual(len(where), 10)
        self.assertTrue(all(len(names) == 1 for names in where.values()))

    def test_counts_follow_ratios(self):
        splits = split_rows(self.rows(tasks=10), ratios=(0.7, 0.15, 0.15))
        self.assertEqual({name: len(part) // 2 for name, part in splits.items()},
                         {"train": 7, "valid": 1, "test": 2})

    def test_deterministic(self):
        self.assertEqual(split_rows(self.rows()), split_rows(self.rows()))

    def test_empty_rows(self):
        self.assertEqual(split_rows([]), {"train": [], "valid": [], "test": []})

    def test_invalid_ratios_raise(self):
        with self.assertRaises(ValueError):
            split_rows(self.rows(), ratios=(0.5, 0.5))


if __name__ == "__main__":
    unittest.main()
