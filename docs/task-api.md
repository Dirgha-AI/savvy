# Task API (computer-use surface)

The task surface gives the Dirgha CLI, desktop app and mobile bridge one
governed way to start, watch and control a computer-use task. It is a small
state machine over an append-only event log, exposed two ways:

- `savvy task ...` CLI verbs (JSON output on stdout, clear exit codes);
- a loopback-only HTTP API with an SSE event stream (`savvy task serve`).

Both share the same in-process `TaskService` and state directory
(`$SAVVY_TASK_STATE_DIR`, default `$SAVVY_HOME/task`, default
`~/.savvy/task`). Task snapshots, state transitions, the event log and
approvals are persisted in `tasks.sqlite3` in that directory (SQLite WAL,
mode `0600`).

## Modules

| Module | Role |
|---|---|
| `src/savvy/task_service.py` | State machine (`pending/running/paused/stopped/failed/completed`), cancellation, durable event log via `TaskPersistence`, approvals via `approval.ApprovalAuthority`, actions via `gate.classify` + injected `TaskAdapter`, screenshots as receipt-referenced `ArtifactStore` artifacts |
| `src/savvy/task_persistence.py` | 0600 SQLite (WAL) durable store for tasks, transitions, append-only events and approvals; fail-closed validation/quarantine and bounded retention |
| `src/savvy/task_http.py` | Loopback-only `ThreadingHTTPServer` (127.0.0.1), 0600 token-file auth with constant-time compare, request size limits, JSON errors, SSE, stdlib `TaskHttpClient` |
| `src/savvy/task_cli.py` | `savvy task start|status|pause|resume|stop|inject|respond|events|screenshots` plus `action`, `approve`, `serve` |

## State machine

```
pending --start--> running --complete--> completed
   |                 |  \--fail---------> failed
   |                 v
   |               paused --resume--> running
   |                 |
   +----stop--> stopped <----stop------+
```

Terminal states are `stopped`, `failed` and `completed`. Every other
transition is refused with `invalid_transition` (HTTP 409, CLI exit 1), never a
silent no-op.

- `stop` cancels a pending/running/paused task and sets the cancellation event
  handed to the adapter. Cancellation is **cooperative**: a running adapter
  should check `context.cancelled` / `context.wait_cancel()`; core does not
  kill threads.
- `pause` holds the next queued step until `resume`; an in-flight step is
  allowed to finish.
- Events carry a monotonic per-task `seq` (0, 1, 2, ...) and are sanitized and
  truncated by `TaskPersistence`. Supplying an `event_id` makes appends
  idempotent: replaying the same id and payload returns the stored record with
  no duplicate, while reusing an id with a different kind or payload fails with
  `event_conflict`. Lifecycle transitions, actions, approvals and artifacts
  also append hash-chained receipts (`task.lifecycle`, `task.action`,
  `task.approval`, `task.artifact`).

## Durable state and crash recovery

The state directory contains `tasks.sqlite3` (created and kept at mode `0600`,
SQLite WAL mode) plus its `-wal`/`-shm` sidecars, the `0600` init lock, the
receipt log and content-addressed artifacts.

- **Restart reload.** When `TaskService` starts (and when `savvy task serve`
  starts), non-terminal tasks are reloaded as `paused` with a `task.paused`
  event (`reason_code="server_restart"`, `recovered=true`). Execution is never
  silently resumed; the operator must explicitly `resume` the task. Terminal
  tasks reload in their terminal state. Short-lived in-process CLI verbs open
  the same store without performing crash recovery, preserving the existing
  CLI contract.
- **Fail closed.** An existing database is validated before use (SQLite
  header, `PRAGMA integrity_check`, required tables, schema version, JSON
  columns, state/decision values). A corrupt or partially written database is
  moved aside as `tasks.sqlite3.corrupt-<stamp>` (with sidecars) and the
  service raises `task_store_corrupt` (HTTP 500 / CLI exit 1); it never
  silently starts with an empty store over a corrupt file.
- **Retention / prune policy.** At most `max_events_per_task` events are kept
  per task (default 10,000): on append (and explicit `prune()`) the oldest
  events are deleted; sequence numbers are never renumbered. At most
  `max_terminal_tasks` terminal tasks are kept (default 1,000): the oldest
  terminal tasks and their events, transitions and approvals are removed.
  Non-terminal tasks are never pruned. `TaskService.prune(...)` runs the same
  policy explicitly and returns removed row counts.
- **Multiple processes.** WAL plus `BEGIN IMMEDIATE` sequence allocation makes
  concurrent append/update operations from two local processes safe and keeps
  per-task `seq` monotonic and unique.

## CLI

```bash
savvy task start --goal "open the inbox" --task-id t1
savvy task start --goal "dry run" --steps-file steps.json --wait
# (in-process CLI runs queued steps synchronously; --wait polls an HTTP server)
savvy task status --task-id t1
savvy task pause --task-id t1
savvy task resume --task-id t1
savvy task inject --task-id t1 "focus the address bar"
savvy task respond --task-id t1 --request-id req-1 "report.csv"
savvy task events --task-id t1 --after 1
savvy task screenshots --task-id t1
savvy task screenshots --task-id t1 --capture   # fails closed unless adapter supports capture
savvy task action --task-id t1 --json '{"kind":"read","target":"title"}'
savvy task action --task-id t1 --adapter actuator \\
    --json '{"kind":"click","text":"save"}' --approval-id ap-...  # live ladder
savvy task stop --task-id t1
savvy task serve --token-file ~/.savvy/task/token --port 0
```

Approval decisions can also be recorded (and replayed) idempotently:

```bash
savvy task approve --task-id t1 --approval-id ap-1 --decision approved \
  --actor operator --json '{"kind":"click","text":"save","target":"save-button"}'
```

Common options may be given before or after the verb: `--state-dir`, `--url`,
`--token-file`, `--timeout`.

**Transport.** With `--url` / `SAVVY_TASK_URL`, or a reachable
`<state-dir>/server.json` written by `savvy task serve`, the CLI calls the
authenticated HTTP API. Without a running server it uses the in-process
`TaskService`. Discovery falls back only on an unreachable server; an auth
failure or token-file error never falls back.

**Exit codes.**

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | task operation refused/failed: invalid transition, approval required or denied, gate block, unsupported capability, not found, invalid input |
| `2` | argparse usage error / unknown verb |
| `3` | auth failure, missing/unsafe token file, bad discovery file, transport error |

Successful output is JSON on stdout. Errors print
`{"error": "...", "code": "..."}` on stderr.

## HTTP API

Bound to `127.0.0.1` only (`localhost` is normalized to it); every other host,
including `0.0.0.0` and LAN addresses, raises `ValueError` before a socket is
opened. Endpoints are available under `/task/...` and `/v1/task/...`.

| Method | Path | Body / query | Result |
|---|---|---|---|
| POST | `/task/start` | `{goal?, task_id?, steps?}` | task status (running) |
| GET/POST | `/task/status` | `task_id?` | task status |
| POST | `/task/pause` | `{task_id?}` | task status (paused) |
| POST | `/task/resume` | `{task_id?}` | task status (running) |
| POST | `/task/stop` | `{task_id?}` | task status (stopped) |
| POST | `/task/inject` | `{task_id?, message}` | event + state |
| POST | `/task/respond` | `{task_id?, request_id?, message}` | event + state |
| POST | `/task/request-input` | `{task_id?, prompt}` | `request_id` (adapter/host handshake) |
| GET/POST | `/task/events` | `task_id?, after?, limit?` | ordered events |
| GET | `/task/events/stream` | `task_id?, after?`, `Last-Event-ID` | SSE stream |
| GET | `/task/screenshots` | `task_id?` | screenshot artifact list |
| POST | `/task/screenshots` | `{task_id?, name?}` | capture one screenshot artifact |
| POST | `/task/action` | `{task_id?, action, approval_id?}` | action outcome |
| POST | `/task/approval` | `{task_id?, action?, source?, approval_id?, decision?, actor?}` | host approval id or idempotent decision |

Omitted `task_id` resolves to the latest task. Action outcomes map to HTTP
status: `executed`/`dry_run` 200, `approval_required` 409, `approval_denied`
and `gate_block` 403, `unsupported` 501.

Errors are JSON `{"error": "...", "code": "..."}` with stable codes:
`unauthorized`, `invalid_token_file`, `task_not_found`, `task_exists`,
`invalid_transition`, `invalid_action`, `invalid_request`, `invalid_json`,
`invalid_body`, `payload_too_large` (413), `length_required` (411),
`unsupported_transfer_encoding`, `approval_required`, `approval_denied`,
`gate_block`, `unknown_request`, `request_already_answered`,
`unsupported_action`, `screenshot_unsupported`, `task_store_corrupt` (500),
`event_conflict`, `not_found`, `method_not_allowed`.

### Authentication and limits

- Bearer token from a regular, non-symlink, **0600** file (`Authorization:
  Bearer <token>` or `X-Savvy-Token: <token>`), compared with
  `hmac.compare_digest`.
- Missing/unsafe token file fails server construction before binding; the file
  is re-validated on every request, so deleting or loosening it returns 401.
- Request bodies are JSON objects capped at 64 KiB (`Content-Length` required;
  chunked bodies rejected). URLs are capped at 8 KiB.
- No shell, subprocess, `eval`/`exec` or arbitrary file read exists in the
  task modules. Artifact paths are generated by the content-addressed
  `ArtifactStore`.

### SSE

`GET /task/events/stream?task_id=t1&after=1` (or `Last-Event-ID: 1`) emits:

```
id: 2
event: task.injected
data: {"data": {...}, "kind": "task.injected", "seq": 2, "task_id": "t1", "ts": ...}
```

Events are written in ascending `seq` order, including the backlog after
`after`, with a `: keepalive` comment every 15 s.

## Approvals

Every action is classified by `savvy.gate.classify` before dispatch:

- `BLOCK` (hard rules, credentials, unsafe targets) never reaches the adapter;
  the task fails closed with `gate_block`.
- Read-only actions (`observe`, `read`, `wait`, ...) run without approval.
- **Mutating actions** (write, spend, destructive, send) require an
  `approval_id`. Destructive/send/spend actions additionally require the id
  because `classify` returns `CONFIRM`; a missing id returns `needs_approval` /
  `approval_required` and dispatches nothing.
- An `approval_id` is minted by the host with `ApprovalAuthority` from
  `savvy.approval`: only `source="human"` may issue (`injected` is denied),
  and the token is bound to the exact action hash, expires, and is single-use
  (`action mismatch`, `expired`, `already used`, unknown id all deny).
- Approvals and decisions are persisted with task id, action hash, decision,
  actor and timestamp, and the signing secret lives in the store's `meta`
  table, so an approval issued before a restart remains valid (and remains
  single-use) afterwards. The decision API (`decide_approval`,
  `POST /task/approval` with `approval_id`/`decision`, and
  `savvy task approve --approval-id ... --decision ...`) is idempotent:
  replaying the same decision returns the stored result without a duplicate
  row or event. A changed action hash on the same approval id is rejected
  (`approval_denied`), and a conflicting decision is refused.

Approval state is durable in `tasks.sqlite3`. Use the running server mode for
multi-request approval flows; in-process CLI verbs share the same durable
approval store.

`ActuatorTaskAdapter` enforces the same rules when it is driven directly
(without the service): it re-runs `gate.classify`, refuses a mutating action
without approval, and consumes an `approval_id` through its own
`ApprovalAuthority` + `approvals` mapper. When it is driven by `TaskService`,
`approved=True` means the service already verified and consumed a token bound
to the exact action hash; the adapter does not consume it a second time.

## Adapter selection

`savvy task action --adapter dry-run|actuator` selects the adapter for one
**in-process** action. The default is `dry-run`. `actuator` uses the live
`ActuationMode.DRIVE` ladder and refuses a write before dispatch unless an
`approval_id` is supplied. Core injects no `DeviceExecutor`, so an approved
write through the CLI fails closed with `executor_unavailable`; an embedding
product injects an executor (and, for grounded writes, an `ActuatorTarget`
resolver) when it builds `ActuatorTaskAdapter`. The loopback HTTP API is
unchanged and rejects per-request adapter selection with `invalid_action`.

Each action appends `action.started`, then one terminal `action.result` with
`status` (`executed`/`failed`/`blocked`/`needs_approval`) and `outcome`
(`succeeded`/`failed`/`blocked`/`approval_required`). A gate block is
`action.blocked` and never emits `action.started`. Read-back/identity evidence
is included when the actuator ladder produced it. The adapter writes one
`task.actuator` receipt per action (hash-only), in addition to the service's
`task.action` receipt.

## Screenshots as receipt artifacts

`capture_screenshot` asks the injected adapter for bytes, stores them with
`browser_executor.ArtifactStore` under `<state-dir>/artifacts/screenshots/`,
appends a `task.artifact` receipt (`artifact_sha256`, `artifact_size`,
`artifact_path`, `media_type` — never raw bytes and never a forbidden
`screenshot` payload key) and an `artifact.stored` event referencing
`receipt_hash`. `GET /task/screenshots` returns those references.

## What the actuator cannot do (honest limits)

- **Default adapter is dry-run.** Without an injected `TaskAdapter`,
  `TaskService` wraps `Actuator(..., mode=DRY_RUN)`: actions are gated and
  planned/receipted but never dispatched. `--adapter actuator` selects the
  live ladder, but core injects no `DeviceExecutor` and no grounded target, so
  approved writes fail closed (`executor_unavailable` or `identity_failed`)
  rather than pretending to act. There is no live screen control in core.
- **Screenshot capture is unsupported by default.** `ActuatorTaskAdapter` and
  `NullTaskAdapter` have no `capture()`; `savvy task screenshots --capture`
  and `POST /task/screenshots` fail closed with code `screenshot_unsupported`
  (CLI exit 1, HTTP 501). An embedding product must inject a real capture
  backend.
- **No planner in the task service.** Callers supply `steps` or submit actions;
  the service does not invent a plan.
- **Cooperative cancellation.** `stop` cannot interrupt a blocking adapter call;
  adapters must honour `TaskContext.cancelled`.
- **Approval secrets are local.** The signing secret is stored in the `0600`
  task database; protecting the state directory is part of the host boundary.
  Restart recovery pauses non-terminal tasks instead of resuming them.
- **Loopback plain HTTP.** No TLS; intended for local bridge processes only.
  Do not expose the port or token file to other users.

## Operator view endpoints

The task server mounts an `OperatorView` (inject one with
`TaskServer(..., operator_view=OperatorView(capture=...))`; otherwise the
server creates one with no capture backend). All routes use the same
loopback-only binding and bearer-token authentication as the task verbs:

| Route | Purpose |
|---|---|
| `GET /task/operator/status` | active lease summary (operator and lease digests only) + `latest_seq` |
| `GET /task/operator/events?after=&limit=&include_bytes=` | paged frame metadata (`image_b64` only with `include_bytes=1`) |
| `GET /task/operator/stream` | SSE `operator.frame` events (`Last-Event-ID` / `after`; an expired cursor returns `410 cursor_expired` before headers, or an `operator.error` event with code `cursor_expired` mid-stream) |
| `POST /task/operator/frame` | grab one frame `{width, height}` (default 960x540); no capture backend returns `501 frame_capture_failed` |
| `POST /task/operator/acquire` | `{operator, ttl_s?}` -> `{lease_id, status}`; a second holder gets `409 takeover_conflict` |
| `POST /task/operator/heartbeat` | `{lease_id, extend_s?}` |
| `POST /task/operator/release` | `{lease_id}` |
| `POST /task/operator/inject` | `{lease_id, action, approval_id?}` -> gate-classified plan (`planned`, `needs_approval`, `executed`, `refused`) |

Operator inject is gate-classified first: a blocked action returns
`403 takeover_denied`, a confirmation without an approval id returns
`needs_approval`, and a confirmation with an `approval_id` is checked and
consumed through `TaskService.consume_approval` (the same single-use
`ApprovalAuthority` token used by task actions; bad, mismatched or reused
tokens return `403 approval_denied`). `TaskHttpClient` exposes the same
surface as `operator_status`, `operator_events`, `operator_frame`,
`operator_acquire`, `operator_heartbeat`, `operator_release` and
`operator_inject`.
