"""Golden-trace replay tests: 50 deterministic fixtures, byte-identical chains."""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.clock import FakeClock, SeededRng  # noqa: E402
from savvy.golden import (  # noqa: E402
    ScriptedExecutor,
    ScriptedVerifier,
    check_trace,
    load_trace,
    main,
    run_trace,
    update_trace,
    validate_trace,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.replay import ReplayEngine  # noqa: E402

TRACES = Path(__file__).resolve().parent / "golden" / "traces"


class GoldenTraceTests(unittest.TestCase):
    def test_fifty_golden_traces_exist_and_pass(self):
        paths = sorted(TRACES.glob("*.json"))
        self.assertEqual(len(paths), 50)
        self.assertEqual(paths[0].name[:3], "001")
        self.assertEqual(paths[-1].name[:3], "050")
        failures = {}
        for path in paths:
            errors = check_trace(path)
            if errors:
                failures[path.name] = errors
        self.assertEqual(failures, {})

    def test_repeat_runs_are_byte_identical(self):
        for path in sorted(TRACES.glob("*.json")):
            trace = load_trace(path)
            with self.subTest(trace=path.name):
                first = run_trace(trace)
                second = run_trace(trace)
                self.assertEqual(first["receipts_text"], second["receipts_text"])
                self.assertEqual(first["receipt_hashes"], second["receipt_hashes"])
                self.assertEqual(first["receipt_sha256"], second["receipt_sha256"])
                self.assertEqual(first["result_sha256"], second["result_sha256"])
                self.assertEqual(first["result"], second["result"])

    def test_workflow_key_order_does_not_change_output(self):
        trace = load_trace(TRACES / "002-happy-3-step.json")
        reordered = dict(trace)
        workflow = trace["workflow"]
        reordered["workflow"] = {
            "steps": [dict(reversed(list(step.items()))) for step in workflow["steps"]],
            "version": workflow["version"],
        }
        validate_trace(reordered)
        first = run_trace(trace)
        second = run_trace(reordered)
        self.assertEqual(first["receipts_text"], second["receipts_text"])
        self.assertEqual(first["result_sha256"], second["result_sha256"])

    def test_rng_trace_ids_differ_by_seed(self):
        seed0 = run_trace(load_trace(TRACES / "040-rng-trace-id-seed0.json"))["result"]
        seed1 = run_trace(load_trace(TRACES / "041-rng-trace-id-seed1.json"))["result"]
        self.assertEqual(seed0["rng_draws"], 1)
        self.assertEqual(seed1["rng_draws"], 1)
        self.assertNotEqual(seed0["trace_id"], seed1["trace_id"])
        self.assertEqual(seed0["steps"], seed1["steps"])
        self.assertEqual(seed0["succeeded"], seed1["succeeded"])

    def test_credential_trace_receipts_contain_no_raw_text(self):
        computed = run_trace(load_trace(TRACES / "047-credential-text-not-stored.json"))
        self.assertNotIn("hunter2", computed["receipts_text"])
        self.assertEqual(computed["result"]["failed_at"], 0)
        self.assertFalse(computed["result"]["ok"])


class GoldenRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.source = TRACES / "002-happy-3-step.json"
        self.path = self.dir / "trace.json"
        self.path.write_text(self.source.read_text(encoding="utf-8"), encoding="utf-8")

    def _mutate(self, mutate):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        mutate(data)
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def test_mutating_expected_or_inputs_is_detected(self):
        mutations = [
            ("expected", lambda d: d["expected"].__setitem__("result_sha256", "0" * 64)),
            ("expected ok", lambda d: d["expected"].__setitem__("ok", False)),
            ("receipt hash", lambda d: d["expected"]["receipt_hashes"].__setitem__(0, "0" * 64)),
            ("workflow", lambda d: d["workflow"]["steps"][0].__setitem__("target", "Cancel")),
            ("executor script", lambda d: d["executor_script"].__setitem__(0, {"error": "boom"})),
            ("verifier script", lambda d: d["verifier_script"].__setitem__(0, False)),
            ("clock ticks", lambda d: d.__setitem__("clock_ticks", [0, 5, 10, 15, 20, 25])),
        ]
        for label, mutate in mutations:
            with self.subTest(mutation=label):
                self.path.write_text(self.source.read_text(encoding="utf-8"), encoding="utf-8")
                self._mutate(mutate)
                self.assertTrue(check_trace(self.path), label)

    def test_runner_rejects_malformed_traces(self):
        cases = [
            lambda d: d.__setitem__("extra", 1),
            lambda d: d.pop("workflow"),
            lambda d: d.pop("expected"),
            lambda d: d.__setitem__("clock_ticks", [10, 5]),
            lambda d: d.__setitem__("clock_ticks", []),
            lambda d: d["executor_script"].append({"bogus": 1}),
            lambda d: d["verifier_script"].append("yes"),
            lambda d: d["workflow"].__setitem__("version", 2),
        ]
        for index, mutate in enumerate(cases):
            with self.subTest(case=index):
                self.path.write_text(self.source.read_text(encoding="utf-8"), encoding="utf-8")
                self._mutate(mutate)
                self.assertTrue(check_trace(self.path))

    def test_duplicate_json_keys_rejected(self):
        self.path.write_text('{"a":1,"a":2}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_trace(self.path)

    def test_update_only_explicit_and_cli_exit_codes(self):
        self._mutate(lambda d: d.__setitem__("expected", {}))
        self.assertTrue(check_trace(self.path))
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(["--update", str(self.path)])
        self.assertEqual(code, 0)
        self.assertEqual(check_trace(self.path), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.path)]), 0)
        self._mutate(lambda d: d["expected"].__setitem__("steps", 99))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.path)]), 1)
        updated = update_trace(self.path)
        self.assertEqual(updated["expected"]["steps"], 3)
        self.assertEqual(check_trace(self.path), [])

    def test_forged_receipt_line_breaks_chain(self):
        computed = run_trace(load_trace(self.source))
        log_path = self.dir / "forged.jsonl"
        log_path.write_text(computed["receipts_text"], encoding="utf-8")
        ok, _ = verify(log_path)
        self.assertTrue(ok)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write('{"seq":99,"prev":"GENESIS","kind":"replay","payload":{},"hash":"'
                     + "0" * 64 + '"}\n')
        ok, _ = verify(log_path)
        self.assertFalse(ok)


class ReplayIsolationTests(unittest.TestCase):
    def test_replay_reads_no_ambient_time_or_randomness(self):
        trace = load_trace(TRACES / "002-happy-3-step.json")
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "r.jsonl")
            engine = ReplayEngine(
                ScriptedExecutor(trace["executor_script"]),
                log,
                verifier=ScriptedVerifier(trace["verifier_script"]),
                clock=FakeClock(list(trace["clock_ticks"])),
                rng=SeededRng(trace["seed"]),
                trace_id=trace["trace_id"],
            )
            saved = (time.time, time.time_ns, time.perf_counter, time.monotonic_ns, os.urandom)

            def boom(*args, **kwargs):
                raise AssertionError("ambient time/randomness leaked into replay")

            time.time = time.time_ns = time.perf_counter = time.monotonic_ns = boom
            os.urandom = boom
            try:
                result = engine.replay(trace["workflow"])
            finally:
                time.time, time.time_ns, time.perf_counter, time.monotonic_ns, os.urandom = saved
            self.assertTrue(result.ok)
            self.assertEqual(result.steps, 3)


if __name__ == "__main__":
    unittest.main()
