"""Tests for trajectory export/import (state-action pairs) for the native loop (CU-64)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import cli, native_cli  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop,
    ScriptedTransport,
    StaticObserver,
)
from savvy.native_trajectories import (  # noqa: E402
    export_trajectory,
    load_trajectory,
    trajectory_id,
    trajectory_rows,
)
from savvy.receipts import ReceiptLog  # noqa: E402
from savvy.task_verify import TextContainsVerifier  # noqa: E402


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class TrajectoryRoundTripTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def make_result(self, replies, **kwargs):
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        loop = NativeLoop(receipts=self.receipts,
                          transport=ScriptedTransport(replies),
                          model="ui-tars-1.5-7b", **kwargs)
        return loop.run("Search for the quarterly report")

    def test_rows_header_and_steps(self):
        frame = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        result = self.make_result([click_reply(), "Action: finished(content='ok')"],
                                  observer=StaticObserver(frame=frame))
        rows = trajectory_rows(result, secrets=())
        self.assertEqual(len(rows), 3)
        header, first, second = rows
        self.assertEqual(header["type"], "trajectory")
        self.assertEqual(header["trajectory_id"],
                         trajectory_id("Search for the quarterly report", "ui-tars-1.5-7b"))
        self.assertEqual(header["model"], "ui-tars-1.5-7b")
        self.assertEqual(header["status"], "done")
        self.assertEqual(header["sdk_status"], "END")
        self.assertEqual(header["steps"], 2)
        self.assertEqual(header["receipts"], result.receipts)
        self.assertIsNone(header["task_verified"])
        self.assertEqual(first["type"], "step")
        self.assertEqual(first["step"], 1)
        self.assertEqual(first["action"]["name"], "click")
        self.assertEqual(first["action"]["point"], [0.5, 0.5])
        self.assertEqual(first["status"], "dry_run")
        self.assertEqual(first["samples"], 1)
        self.assertEqual(first["chosen"], 0)
        self.assertEqual(len(first["observation_sha256"]), 64)
        self.assertEqual(second["action"]["name"], "done")
        self.assertEqual(second["status"], "done")

    def test_export_and_load_round_trip(self):
        result = self.make_result(
            [click_reply(), "Action: finished(content='saved the report')"],
            task_verifier=TextContainsVerifier("report"))
        path = self.tmp / "traj.jsonl"
        written = export_trajectory(result, path, secrets=())
        self.assertEqual(written, str(path))
        loaded = load_trajectory(path)
        self.assertEqual(loaded.trajectory_id,
                         trajectory_id("Search for the quarterly report", "ui-tars-1.5-7b"))
        self.assertEqual(loaded.instruction, "Search for the quarterly report")
        self.assertEqual(loaded.model, "ui-tars-1.5-7b")
        self.assertEqual(loaded.status, "done")
        self.assertTrue(loaded.task_verified)
        self.assertEqual(len(loaded.steps), 2)
        self.assertEqual(loaded.steps[0]["action"]["name"], "click")
        self.assertEqual(loaded.to_dict()["steps"][1]["status"], "done")

    def test_export_redacts_credentials_and_vault_secrets(self):
        result = self.make_result([
            "Thought: type the password\nAction: type(content='password: hunter2')",
            "Action: finished(content='ok')",
        ])
        path = self.tmp / "traj.jsonl"
        export_trajectory(result, path, secrets=("vault-secret-value",))
        text = path.read_text()
        self.assertNotIn("hunter2", text)
        self.assertIn("[redacted credential]", text)
        result2 = self.make_result(["Action: finished(content='vault-secret-value')"])
        path2 = self.tmp / "traj2.jsonl"
        export_trajectory(result2, path2, secrets=("vault-secret-value",))
        self.assertNotIn("vault-secret-value", path2.read_text())

    def test_secrets_keyword_is_required(self):
        result = self.make_result(["Action: finished()"])
        with self.assertRaises(TypeError):
            trajectory_rows(result)
        with self.assertRaises(TypeError):
            export_trajectory(result, self.tmp / "x.jsonl")

    def test_load_rejects_malformed_files(self):
        good = self.tmp / "good.jsonl"
        result = self.make_result([click_reply(), "Action: finished()"])
        export_trajectory(result, good, secrets=())
        lines = good.read_text().splitlines()
        cases = {
            "empty": "",
            "no_header": "\n".join(lines[1:]) + "\n",
            "bad_json": "{not json}\n",
            "wrong_type": json.dumps({"type": "other"}) + "\n",
            "count_mismatch": "\n".join([lines[0], lines[1]]) + "\n",
            "step_gap": "\n".join([lines[0], lines[2]]) + "\n",
            "other_trajectory": "\n".join([
                lines[0],
                json.dumps({**json.loads(lines[1]), "trajectory_id": "deadbeef"}),
                lines[2]]) + "\n",
        }
        for name, content in cases.items():
            with self.subTest(name=name):
                bad = self.tmp / f"{name}.jsonl"
                bad.write_text(content)
                with self.assertRaises(ValueError):
                    load_trajectory(bad)
        with self.assertRaises(OSError):
            load_trajectory(self.tmp / "missing.jsonl")


class TrajectoryCliTests(unittest.TestCase):
    def test_run_export_and_trajectories_show(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "script.jsonl"
            script.write_text("\n".join(json.dumps(r) for r in [
                click_reply(), "Action: finished(content='ok')"]) + "\n")
            traj = tmp_path / "traj.jsonl"
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Search", "--script", str(script),
                "--export-trajectories", str(traj), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["trajectories_path"], str(traj))
            self.assertTrue(traj.exists())
            code, out, _err = run_cli(native_cli.cmd_trajectories,
                                      ["show", str(traj), "--json"])
            self.assertEqual(code, 0)
            shown = json.loads(out)
            self.assertEqual(shown["status"], "done")
            self.assertEqual(len(shown["steps"]), 2)
            code, out, _err = run_cli(native_cli.cmd_trajectories, ["show", str(traj)])
            self.assertEqual(code, 0)
            self.assertIn("steps: 2", out)
            self.assertIn("1. click", out)

    def test_trajectories_show_rejects_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.jsonl"
            bad.write_text("not json\n")
            code, _out, err = run_cli(native_cli.cmd_trajectories, ["show", str(bad)])
            self.assertEqual(code, 1)
            self.assertIn("error:", err)

    def test_cli_dispatch_routes_trajectories(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "script.jsonl"
            script.write_text(json.dumps("Action: finished()") + "\n")
            traj = tmp_path / "traj.jsonl"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["run", "--instruction", "Finish", "--script",
                                 str(script), "--export-trajectories", str(traj)])
            self.assertEqual(code, 0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["trajectories", "show", str(traj), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "done")


if __name__ == "__main__":
    unittest.main()
