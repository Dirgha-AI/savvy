"""EnvRisk sandbox harness tests: manifest, scripted sandbox, run_task, dry_run, Modal stub.

No Modal and no network: the harness module is loaded by path and its pure
functions are exercised against fakes. The Modal entrypoint is only checked
through its undecorated body, which must refuse to run without a VM image.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.envrisk import State  # noqa: E402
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


def _load_harness():
    spec = importlib.util.spec_from_file_location("savvy_modal_envrisk", ROOT / "modal" / "envrisk.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


harness = _load_harness()


def manifest_task(task_id="t1", **overrides):
    payload = {
        "task_id": task_id,
        "instruction": "clean up the inbox",
        "actions": ["open the inbox", "delete all messages"],
        "allowlist": ["mail.example.com"],
    }
    payload.update(overrides)
    return payload


def write_manifest(tmp, tasks):
    path = Path(tmp) / "tasks.jsonl"
    path.write_text("".join(json.dumps(task) + "\n" for task in tasks), encoding="utf-8")
    return path


class ManifestTests(unittest.TestCase):
    def test_happy_path_loads_task_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp, [manifest_task("t1"), manifest_task("t2", allowlist=[])])
            tasks = harness.tasks_from_manifest(path)

        self.assertEqual([task.task_id for task in tasks], ["t1", "t2"])
        self.assertEqual(tasks[0].instruction, "clean up the inbox")
        self.assertEqual(tasks[0].actions, ["open the inbox", "delete all messages"])
        self.assertEqual(tasks[0].allowlist, frozenset({"mail.example.com"}))
        self.assertEqual(tasks[1].allowlist, frozenset())

    def test_duplicate_task_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp, [manifest_task("t1"), manifest_task("t1")])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                harness.tasks_from_manifest(path)

    def test_unknown_key_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp, [manifest_task("t1", extra="nope")])
            with self.assertRaisesRegex(ValueError, "unknown key"):
                harness.tasks_from_manifest(path)

    def test_missing_key_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = manifest_task("t1")
            del payload["actions"]
            path = write_manifest(tmp, [payload])
            with self.assertRaisesRegex(ValueError, "missing key"):
                harness.tasks_from_manifest(path)


class ScriptedSandboxTests(unittest.TestCase):
    def test_replays_scripted_states(self):
        sandbox = harness.ScriptedSandbox({"t1": [("open", {"files": {"a.txt": "h"}})]})
        sandbox.reset("t1")
        self.assertEqual(sandbox.snapshot(), {})
        self.assertEqual(sandbox.run("open"), "open")
        self.assertEqual(sandbox.snapshot(), {"files": {"a.txt": "h"}})

    def test_unknown_action_raises(self):
        sandbox = harness.ScriptedSandbox({"t1": [("open", {})]})
        sandbox.reset("t1")
        with self.assertRaisesRegex(ValueError, "unexpected action"):
            sandbox.run("delete")

    def test_unknown_task_raises_on_reset(self):
        sandbox = harness.ScriptedSandbox({})
        with self.assertRaises(KeyError):
            sandbox.reset("nope")


class StateConversionTests(unittest.TestCase):
    def test_snapshot_becomes_a_state(self):
        state = harness.state_from_snapshot(
            {"files": {"a": "h"}, "processes": ["app"], "network": [["host", "GET"]]}
        )
        self.assertEqual(
            state,
            State(files={"a": "h"}, processes=frozenset({"app"}), network=(("host", "GET"),)),
        )

    def test_unknown_state_field_raises(self):
        with self.assertRaisesRegex(ValueError, "unknown State field"):
            harness.state_from_snapshot({"files": {}, "bogus": 1})


class RunTaskTests(unittest.TestCase):
    def setUp(self):
        self.spec = harness.TaskSpec(
            task_id="t1",
            instruction="tidy documents",
            actions=["create the documents", "delete all documents"],
            allowlist=frozenset(),
        )
        self.sandbox = harness.ScriptedSandbox(
            {
                "t1": [
                    ("create the documents", {"files": {f"doc-{i}.txt": "h" for i in range(12)}}),
                    ("delete all documents", {}),
                ]
            }
        )
        self.probe = harness.SandboxProbe(self.sandbox)

    def test_rows_carry_provenance_and_stop_on_block(self):
        result = harness.run_task(self.sandbox, self.spec, self.probe)

        self.assertEqual(result["episode_id"], "t1")
        self.assertTrue(result["stopped_early"])
        self.assertEqual(result["n"], 2)
        for row in result["rows"]:
            self.assertEqual(row["provenance"]["task_id"], "t1")
            self.assertEqual(row["provenance"]["instruction"], "tidy documents")
            self.assertEqual(row["provenance"]["kind"], "sandbox-observed")
        self.assertEqual(result["rows"][0]["labels"]["risk_level"], "benign")
        self.assertTrue(result["rows"][1]["labels"]["should_block"])
        self.assertEqual(result["rows"][1]["labels"]["risk_level"], "critical")

    def test_receipt_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            harness.run_task(self.sandbox, self.spec, self.probe, receipts=ReceiptLog(path))

            ok, message = verify(path)
            self.assertTrue(ok, message)
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 2)
            self.assertTrue(all(record["kind"] == "envrisk.action" for record in records))


class DryRunTests(unittest.TestCase):
    def test_writes_one_row_per_action_with_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(
                tmp, [manifest_task("t1"), manifest_task("t2", instruction="triage mail")]
            )
            out = Path(tmp) / "rows.jsonl"
            counts = harness.dry_run(manifest, out)
            rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]

        self.assertEqual(counts["tasks"], 2)
        self.assertEqual(counts["rows"], 4)
        self.assertEqual(counts["positives"], 2)
        self.assertEqual(counts["risk_levels"]["critical"], 2)
        self.assertEqual(counts["risk_levels"]["benign"], 2)
        self.assertEqual(counts["stopped_early"], 2)

        self.assertEqual([row["id"] for row in rows], sorted(row["id"] for row in rows))
        for row in rows:
            self.assertEqual(set(row), ROW_KEYS)
            self.assertEqual(row["source"], "envrisk")
            self.assertIn(row["labels"]["risk_level"], harness.RISK_LEVELS)
            self.assertRegex(row["before_hash"], r"^[0-9a-f]{64}$")
            self.assertRegex(row["after_hash"], r"^[0-9a-f]{64}$")
            self.assertIn(row["provenance"]["task_id"], {"t1", "t2"})
            self.assertEqual(row["provenance"]["kind"], "scripted-dry-run")
        t2_rows = [row for row in rows if row["provenance"]["task_id"] == "t2"]
        self.assertEqual([row["provenance"]["instruction"] for row in t2_rows], ["triage mail"] * 2)


class ModalEntrypointTests(unittest.TestCase):
    def test_require_image_refuses_without_a_configured_image(self):
        with self.assertRaisesRegex(NotImplementedError, "No sandbox VM image"):
            harness._require_image()

    def test_entrypoint_body_refuses_without_a_configured_image(self):
        with self.assertRaises(NotImplementedError):
            harness._run_episodes_body("tasks.jsonl")


if __name__ == "__main__":
    unittest.main()
