# Worker pool and priority queue

`savvy.worker_pool` runs queued jobs on a bounded set of worker threads,
always picking the lowest priority number first (FIFO on ties). Execution
stays behind a caller-supplied `runner`: with no runner, jobs complete as
`planned` (dry run) without doing any work.

```python
from savvy.worker_pool import WorkerPool

with WorkerPool(max_workers=2, max_queue=32, runner=dispatch, max_retries=1) as pool:
    pool.submit("nightly-export", payload={"kind": "export"}, priority=5)
    pool.submit("urgent-refund", payload={"id": 42}, priority=1)
    result = pool.wait("urgent-refund", timeout_s=30)
    pool.drain(timeout_s=60)          # wait for all queued/running work
```

## Behaviour

- **Queue:** min-heap on `(priority, seq)`; `pending()` returns ids in dispatch
  order. `submit(job_id, payload, priority=0)` validates the id
  (`[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`), rejects duplicates, and fails closed
  (`PoolFullError`, `PoolClosedError`) at the queue limit or after shutdown.
- **Workers:** fixed `max_workers` (1..32) daemon threads; the runner receives
  `{"job_id", "payload", "priority", "attempt"}` and may return any value.
- **Retries:** a raised exception marks the attempt failed; up to `max_retries`
  it is re-queued at the same priority, then recorded `failed` with the
  exception type and an error digest.
- **Cancel / shutdown:** `cancel(job_id)` removes a queued job before dispatch;
  `shutdown(cancel_pending=True)` cancels everything still queued.
- **Receipts:** every finished job appends one hash-chained `worker.job` record
  (`job_id_sha256`, priority, status, attempts, duration, error type/digest) --
  never the job id or payload.

## Dispatch plan CLI

```bash
savvy pool plan --jobs jobs.jsonl [--workers N] [--json]
```

Reads a JSONL file of `{"job_id": "...", "priority": 0}` rows, validates ids
and duplicates, and prints the deterministic dispatch order and per-worker
slots without running anything. Exit `0` on a valid plan, `2` on bad input.
