"""Worker pool tests: priority order, concurrency bound, retries, receipts, CLI."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.pool_cli import main as pool_main  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.worker_pool import (  # noqa: E402
    DuplicateJobError, PoolClosedError, PoolFullError, WorkerPool, WorkerPoolError,
    plan_jobs,
)


class PriorityTests(unittest.TestCase):
    def test_priority_then_fifo_with_one_worker(self):
        order: list[str] = []
        started = threading.Event()
        gate = threading.Event()

        def runner(job):
            if job["job_id"] == "blocker":
                started.set()
                gate.wait(5)
            with lock:
                order.append(job["job_id"])
            return "ok"

        lock = threading.Lock()
        pool = WorkerPool(max_workers=1, runner=runner)
        try:
            pool.submit("blocker", priority=-1)
            self.assertTrue(started.wait(5))
            pool.submit("a", priority=5)
            pool.submit("b", priority=1)
            pool.submit("c", priority=3)
            pool.submit("d", priority=1)
            self.assertEqual(pool.pending(), ["b", "d", "c", "a"])
            gate.set()
            stats = pool.drain(timeout_s=5)
            self.assertEqual(stats["done"], 5)
            self.assertEqual(order, ["blocker", "b", "d", "c", "a"])
            self.assertEqual(pool.wait("b").status, "done")
        finally:
            gate.set()
            pool.shutdown()

    def test_concurrency_bound(self):
        state = {"active": 0, "peak": 0}
        lock = threading.Lock()

        def runner(job):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.03)
            with lock:
                state["active"] -= 1
            return job["job_id"]

        pool = WorkerPool(max_workers=2, runner=runner)
        try:
            for i in range(6):
                pool.submit(f"job-{i}")
            stats = pool.drain(timeout_s=10)
            self.assertEqual(stats["done"], 6)
            self.assertLessEqual(state["peak"], 2)
            self.assertGreaterEqual(state["peak"], 1)
        finally:
            pool.shutdown()

    def test_dry_run_without_runner_is_planned(self):
        pool = WorkerPool(max_workers=1)
        try:
            pool.submit("one")
            pool.submit("two")
            stats = pool.drain(timeout_s=5)
            self.assertEqual((stats["planned"], stats["done"]), (2, 0))
            self.assertEqual(pool.wait("one").status, "planned")
        finally:
            pool.shutdown()


class RetryAndReceiptTests(unittest.TestCase):
    def test_retry_then_success(self):
        attempts = {"n": 0}

        def runner(job):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("first try fails")
            return "second"

        pool = WorkerPool(max_workers=1, runner=runner, max_retries=1)
        try:
            pool.submit("retry-me", payload={"k": "v"})
            result = pool.wait("retry-me", timeout_s=5)
            self.assertEqual((result.status, result.attempts, result.value),
                             ("done", 2, "second"))
        finally:
            pool.shutdown()

    def test_failure_receipts_hash_only(self):
        def runner(job):
            raise ValueError("top secret payload value")

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "receipts.jsonl"
            pool = WorkerPool(max_workers=1, runner=runner, receipts=ReceiptLog(log_path))
            try:
                pool.submit("fail-job", payload={"data": "do-not-leak"})
                result = pool.wait("fail-job", timeout_s=5)
                self.assertEqual((result.status, result.error_type), ("failed", "ValueError"))
                self.assertEqual(len(result.error_sha256), 64)
            finally:
                pool.shutdown()
            self.assertTrue(verify(log_path)[0])
            text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("fail-job", text)
            self.assertNotIn("top secret", text)
            self.assertNotIn("do-not-leak", text)
            record = json.loads(text.splitlines()[0])
            self.assertEqual(record["kind"], "worker.job")
            self.assertEqual(record["payload"]["status"], "failed")
            self.assertEqual(record["payload"]["attempts"], 1)

    def test_cancel_queued_job(self):
        started = threading.Event()
        gate = threading.Event()
        ran: list[str] = []

        def runner(job):
            if job["job_id"] == "blocker":
                started.set()
                gate.wait(5)
            ran.append(job["job_id"])
            return "ok"

        pool = WorkerPool(max_workers=1, runner=runner)
        try:
            pool.submit("blocker", priority=-1)
            self.assertTrue(started.wait(5))
            pool.submit("keep")
            pool.submit("drop")
            self.assertTrue(pool.cancel("drop"))
            self.assertFalse(pool.cancel("drop"))
            self.assertFalse(pool.cancel("missing"))
            gate.set()
            pool.drain(timeout_s=5)
            self.assertEqual(ran, ["blocker", "keep"])
            self.assertEqual(pool.wait("drop").status, "cancelled")
            self.assertEqual(pool.stats()["cancelled"], 1)
        finally:
            gate.set()
            pool.shutdown()

    def test_shutdown_cancel_pending(self):
        started = threading.Event()
        gate = threading.Event()

        def runner(job):
            started.set()
            gate.wait(0.3)
            return "ok"

        pool = WorkerPool(max_workers=1, runner=runner)
        pool.submit("blocker", priority=-1)
        self.assertTrue(started.wait(5))
        pool.submit("left-behind")
        pool.shutdown(cancel_pending=True)
        self.assertEqual(pool.wait("left-behind").status, "cancelled")
        self.assertEqual(pool.drain(timeout_s=5)["done"], 1)


class ValidationTests(unittest.TestCase):
    def test_bad_inputs_fail_closed(self):
        with self.assertRaises(WorkerPoolError):
            WorkerPool(max_workers=0)
        with self.assertRaises(WorkerPoolError):
            WorkerPool(max_queue=0)
        with self.assertRaises(WorkerPoolError):
            WorkerPool(max_retries=-1)
        pool = WorkerPool(max_workers=1, max_queue=1)
        try:
            with self.assertRaises(WorkerPoolError):
                pool.submit("bad id!")
            with self.assertRaises(WorkerPoolError):
                pool.submit("ok", priority=True)  # type: ignore[arg-type]
            with self.assertRaises(WorkerPoolError):
                pool.submit("ok", priority="high")  # type: ignore[arg-type]
            pool.submit("one")
            with self.assertRaises(DuplicateJobError):
                pool.submit("one")
            with self.assertRaises(Exception):
                pool.wait("missing")
        finally:
            pool.shutdown()
        with self.assertRaises(PoolClosedError):
            pool.submit("after-close")

    def test_base_exception_keeps_worker_alive_and_id_trailing_newline(self):
        def runner(job):
            if job["job_id"] == "exit":
                raise SystemExit("stop")
            return job["job_id"]

        pool = WorkerPool(max_workers=1, runner=runner)
        try:
            with self.assertRaises(WorkerPoolError):
                pool.submit("abc\n")
            pool.submit("exit", priority=-1)
            pool.submit("good")
            stats = pool.drain(timeout_s=5)
            self.assertEqual((stats["failed"], stats["done"]), (1, 1))
            self.assertEqual(pool.wait("exit").error_type, "SystemExit")
            self.assertEqual(pool.wait("good").status, "done")
        finally:
            pool.shutdown()

    def test_no_retry_after_shutdown(self):
        started = threading.Event()
        gate = threading.Event()
        calls = {"n": 0}

        def runner(job):
            calls["n"] += 1
            started.set()
            gate.wait(0.3)
            raise RuntimeError("fail")

        pool = WorkerPool(max_workers=1, runner=runner, max_retries=3)
        pool.submit("job")
        self.assertTrue(started.wait(5))
        pool.shutdown(cancel_pending=True)
        result = pool.wait("job", timeout_s=5)
        gate.set()
        self.assertEqual((result.status, result.attempts), ("failed", 1))
        self.assertEqual(calls["n"], 1)

    def test_receipt_written_before_drain_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "receipts.jsonl"
            pool = WorkerPool(max_workers=1, runner=lambda job: "ok",
                              receipts=ReceiptLog(log_path))
            try:
                pool.submit("one")
                pool.submit("two")
                stats = pool.drain(timeout_s=5)
                self.assertEqual(stats["done"], 2)
                self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 2)
                self.assertTrue(verify(log_path)[0])
            finally:
                pool.shutdown()

    def test_pool_full(self):
        started = threading.Event()
        gate = threading.Event()

        def runner(job):
            started.set()
            gate.wait(5)
            return "ok"

        pool = WorkerPool(max_workers=1, max_queue=1, runner=runner)
        try:
            pool.submit("active", priority=-1)
            self.assertTrue(started.wait(5))
            pool.submit("queued")
            with self.assertRaises(PoolFullError):
                pool.submit("overflow")
        finally:
            gate.set()
            pool.shutdown()


class PlanTests(unittest.TestCase):
    def test_plan_jobs_order_and_slots(self):
        plan = plan_jobs([
            {"job_id": "a", "priority": 5},
            {"job_id": "b", "priority": 1},
            {"job_id": "c", "priority": 2},
            {"job_id": "d", "priority": 1},
        ], workers=2)
        self.assertEqual(plan["order"], ["b", "d", "c", "a"])
        self.assertEqual(plan["slots"], [["b", "c"], ["d", "a"]])
        with self.assertRaises(WorkerPoolError):
            plan_jobs([{"job_id": "bad id"}])
        with self.assertRaises(DuplicateJobError):
            plan_jobs([{"job_id": "a"}, {"job_id": "a"}])
        with self.assertRaises(WorkerPoolError):
            plan_jobs([{"job_id": "a"}], workers=0)
        with self.assertRaises(WorkerPoolError):
            plan_jobs(["not-an-object"])  # type: ignore[list-item]

    def test_cli_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.jsonl"
            jobs.write_text('{"job_id":"a","priority":5}\n{"job_id":"b","priority":1}\n',
                            encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = pool_main(["plan", "--jobs", str(jobs), "--workers", "1", "--json"])
            self.assertEqual(code, 0)
            plan = json.loads(out.getvalue())
            self.assertEqual(plan["order"], ["b", "a"])
            bad = Path(tmp) / "bad.jsonl"
            bad.write_text('{"job_id":"a"}\nnot json\n', encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = pool_main(["plan", "--jobs", str(bad)])
            self.assertEqual(code, 2)
            self.assertIn("worker_pool_error", err.getvalue())
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                code = pool_main(["plan", "--jobs", str(jobs)])
            self.assertEqual(code, 0)
            self.assertIn("2 jobs", out2.getvalue())


if __name__ == "__main__":
    unittest.main()
