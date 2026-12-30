"""Bounded worker pool with a priority queue for governed task dispatch.

The pool runs queued jobs on a fixed number of worker threads, always picking
the lowest priority number first with FIFO tie-breaking. Execution stays behind
a caller-supplied ``runner``: with no runner, jobs complete as ``planned``
(dry-run default) without doing any work.

Invariants: a bounded queue and worker count (fail closed on overflow or
duplicates), retries capped by ``max_retries``, cancellation removes queued
jobs before dispatch, and every finished job writes one hash-only ``worker.job``
receipt (job-id digest, priority, status, attempts, duration, error type/digest
-- never the payload).
"""
from __future__ import annotations

import hashlib
import heapq
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .receipts import ReceiptLog

MAX_WORKERS = 32
MAX_QUEUE = 4096
_JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
FINAL = ("done", "failed", "planned", "cancelled")

__all__ = [
    "WorkerPoolError", "PoolClosedError", "PoolFullError", "DuplicateJobError",
    "JobNotFound", "JobResult", "WorkerPool", "plan_jobs",
]


class WorkerPoolError(ValueError):
    code = "worker_pool_error"


class PoolClosedError(WorkerPoolError):
    code = "pool_closed"


class PoolFullError(WorkerPoolError):
    code = "pool_full"


class DuplicateJobError(WorkerPoolError):
    code = "duplicate_job"


class JobNotFound(WorkerPoolError):
    code = "job_not_found"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _check_job_id(job_id: object) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise WorkerPoolError("job_id must match [A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
    return job_id


def _check_priority(priority: object) -> int:
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise WorkerPoolError("priority must be an integer (lower runs first)")
    return priority


@dataclass(frozen=True)
class JobResult:
    job_id: str
    status: str
    priority: int
    attempts: int
    duration_ms: int
    error_type: str = ""
    error_sha256: str = ""
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id, "status": self.status, "priority": self.priority,
            "attempts": self.attempts, "duration_ms": self.duration_ms,
            "error_type": self.error_type, "error_sha256": self.error_sha256,
            "value": self.value,
        }


class WorkerPool:
    def __init__(
        self,
        max_workers: int = 2,
        max_queue: int = 64,
        runner: Callable[[dict[str, Any]], Any] | None = None,
        receipts: ReceiptLog | None = None,
        max_retries: int = 0,
        clock: Callable[[], int] | None = None,
    ) -> None:
        if not isinstance(max_workers, int) or isinstance(max_workers, bool) \
                or not 1 <= max_workers <= MAX_WORKERS:
            raise WorkerPoolError(f"max_workers must be in 1..{MAX_WORKERS}")
        if not isinstance(max_queue, int) or isinstance(max_queue, bool) \
                or not 1 <= max_queue <= MAX_QUEUE:
            raise WorkerPoolError(f"max_queue must be in 1..{MAX_QUEUE}")
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
            raise WorkerPoolError("max_retries must be a non-negative integer")
        self.max_workers = max_workers
        self.max_queue = max_queue
        self._runner = runner
        self._receipts = receipts
        self._max_retries = max_retries
        self._clock = clock or (lambda: int(time.monotonic() * 1000))
        self._cond = threading.Condition()
        self._receipt_lock = threading.Lock()
        self._heap: list[tuple[int, int, str]] = []
        self._jobs: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._running = 0
        self._closed = False
        self._threads = [
            threading.Thread(target=self._worker, daemon=True, name=f"savvy-pool-{i}")
            for i in range(max_workers)
        ]
        for thread in self._threads:
            thread.start()

    def _record(self, result: JobResult) -> None:
        if self._receipts is None:
            return
        with self._receipt_lock:
            self._receipts.append("worker.job", {
                "job_id_sha256": _digest(result.job_id),
                "priority": result.priority,
                "status": result.status,
                "attempts": result.attempts,
                "duration_ms": result.duration_ms,
                "error_type": result.error_type,
                "error_sha256": result.error_sha256,
            })

    def submit(self, job_id: str, payload: Any = None, *, priority: int = 0) -> str:
        _check_job_id(job_id)
        _check_priority(priority)
        with self._cond:
            if self._closed:
                raise PoolClosedError("pool is closed")
            if job_id in self._jobs:
                raise DuplicateJobError(f"job_id {job_id!r} was already submitted")
            if len(self._heap) >= self.max_queue:
                raise PoolFullError(f"queue limit {self.max_queue} reached")
            self._jobs[job_id] = {
                "job_id": job_id, "payload": payload, "priority": priority,
                "seq": self._seq, "attempts": 0, "status": "queued", "result": None,
            }
            heapq.heappush(self._heap, (priority, self._seq, job_id))
            self._seq += 1
            self._cond.notify_all()
        return job_id

    def _worker(self) -> None:
        while True:
            with self._cond:
                while not self._heap and not self._closed:
                    self._cond.wait()
                if not self._heap:
                    return
                priority, _seq, job_id = heapq.heappop(self._heap)
                job = self._jobs[job_id]
                job["status"] = "running"
                job["attempts"] += 1
                attempt = job["attempts"]
                self._running += 1
            started = self._clock()
            status, value, err_type, err_msg = "done", None, "", ""
            if self._runner is None:
                status = "planned"
            else:
                try:
                    value = self._runner({"job_id": job_id, "payload": job["payload"],
                                          "priority": priority, "attempt": attempt})
                except BaseException as exc:  # noqa: BLE001 - keep the worker alive
                    status, err_type, err_msg = "failed", type(exc).__name__, str(exc)
            duration = max(0, self._clock() - started)
            result = JobResult(job_id=job_id, status=status, priority=priority,
                               attempts=attempt, duration_ms=duration,
                               error_type=err_type, error_sha256=_digest(err_msg),
                               value=value)
            with self._cond:
                self._running -= 1
                retry = (status == "failed" and attempt <= self._max_retries
                         and not self._closed and len(self._heap) < self.max_queue)
                if retry:
                    job["status"] = "queued"
                    heapq.heappush(self._heap, (priority, job["seq"], job_id))
                    self._cond.notify_all()
                    continue
                self._record(result)
                job["status"] = status
                job["result"] = result
                self._cond.notify_all()

    def _result(self, job: dict[str, Any]) -> JobResult:
        result = job["result"]
        if result is not None:
            return result
        return JobResult(job_id=job["job_id"], status=job["status"],
                         priority=job["priority"], attempts=job["attempts"], duration_ms=0)

    def wait(self, job_id: str, timeout_s: float | None = None) -> JobResult:
        with self._cond:
            if job_id not in self._jobs:
                raise JobNotFound(f"unknown job_id {job_id!r}")
            finished = self._cond.wait_for(
                lambda: self._jobs[job_id]["status"] in FINAL, timeout=timeout_s)
            if not finished:
                raise TimeoutError(f"job {job_id!r} did not finish in time")
            return self._result(self._jobs[job_id])

    def cancel(self, job_id: str) -> bool:
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job["status"] != "queued":
                return False
            job["status"] = "cancelled"
            job["result"] = JobResult(job_id=job_id, status="cancelled",
                                      priority=job["priority"],
                                      attempts=job["attempts"], duration_ms=0)
            self._heap = [(p, s, j) for (p, s, j) in self._heap if j != job_id]
            heapq.heapify(self._heap)
            self._record(job["result"])
            self._cond.notify_all()
        return True

    def pending(self) -> list[str]:
        with self._cond:
            return [job_id for _p, _s, job_id in sorted(self._heap)]

    def stats(self) -> dict[str, Any]:
        with self._cond:
            finals = [j for j in self._jobs.values() if j["status"] in FINAL]
            return {
                "queued": len(self._heap), "running": self._running,
                "done": sum(1 for j in finals if j["status"] == "done"),
                "failed": sum(1 for j in finals if j["status"] == "failed"),
                "planned": sum(1 for j in finals if j["status"] == "planned"),
                "cancelled": sum(1 for j in finals if j["status"] == "cancelled"),
                "workers": self.max_workers, "closed": self._closed,
            }

    def drain(self, timeout_s: float | None = None) -> dict[str, Any]:
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        with self._cond:
            while self._heap or self._running:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)
                else:
                    self._cond.wait(timeout=0.05)
            stats = self.stats_locked()
            stats["drained"] = not self._heap and self._running == 0
            return stats

    def stats_locked(self) -> dict[str, Any]:
        finals = [j for j in self._jobs.values() if j["status"] in FINAL]
        return {
            "queued": len(self._heap), "running": self._running,
            "done": sum(1 for j in finals if j["status"] == "done"),
            "failed": sum(1 for j in finals if j["status"] == "failed"),
            "planned": sum(1 for j in finals if j["status"] == "planned"),
            "cancelled": sum(1 for j in finals if j["status"] == "cancelled"),
            "workers": self.max_workers, "closed": self._closed,
        }

    def results(self) -> list[JobResult]:
        with self._cond:
            return [self._result(j) for j in self._jobs.values() if j["status"] in FINAL]

    def shutdown(self, cancel_pending: bool = False) -> None:
        cancelled: list[JobResult] = []
        with self._cond:
            if self._closed:
                return
            if cancel_pending:
                for p, s, job_id in self._heap:
                    job = self._jobs[job_id]
                    job["status"] = "cancelled"
                    result = JobResult(job_id=job_id, status="cancelled", priority=p,
                                       attempts=job["attempts"], duration_ms=0)
                    job["result"] = result
                    cancelled.append(result)
                self._heap.clear()
            self._closed = True
            self._cond.notify_all()
        for result in cancelled:
            self._record(result)
        deadline = time.monotonic() + 5
        for thread in self._threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def __enter__(self) -> "WorkerPool":
        return self

    def __exit__(self, *_exc) -> None:
        self.shutdown()

    def __del__(self):  # pragma: no cover - best effort on GC
        try:
            self.shutdown()
        except Exception:
            pass


def plan_jobs(jobs: list[Mapping[str, Any]], workers: int = 2) -> dict[str, Any]:
    """Validate a job list and return the deterministic dispatch plan (no run)."""
    if not isinstance(workers, int) or isinstance(workers, bool) \
            or not 1 <= workers <= MAX_WORKERS:
        raise WorkerPoolError(f"workers must be in 1..{MAX_WORKERS}")
    seen: set[str] = set()
    rows: list[tuple[int, int, str]] = []
    for index, job in enumerate(jobs):
        if not isinstance(job, Mapping):
            raise WorkerPoolError(f"job {index} must be an object")
        job_id = _check_job_id(job.get("job_id"))
        priority = _check_priority(job.get("priority", 0))
        if job_id in seen:
            raise DuplicateJobError(f"duplicate job_id {job_id!r}")
        seen.add(job_id)
        rows.append((priority, index, job_id))
    order = [job_id for _p, _i, job_id in sorted(rows)]
    return {
        "count": len(order), "workers": workers, "order": order,
        "slots": [order[i::workers] for i in range(min(workers, len(order)))],
    }
