# InstaBox offload

Savvy can move heavy processing — model serving, evaluations, training — to
an InstaBox cloud Linux machine through the documented REST API
(`https://api.instabox.sh`). The integration is a clean-room client: no
InstaBox code is vendored, the transport is injectable, and nothing in
`import savvy` opens a socket.

## What it does

- **Machines.** List, read, create, pause, resume, stop, start and delete
  InstaBox machines; read workspace usage and limits.
- **Commands.** Run a shell string (`cmd`) or an argv list (`argv`, no shell)
  in a machine and return stdout, stderr and exit code.
- **Gate-first.** Dry-run is the default; mutating operations need explicit
  approval; a command is classified by the Savvy gate before dispatch, so
  destructive shell text blocks outright.
- **Hash-only receipts.** Every path appends a receipt with the operation,
  hashed machine id, request/response digests and fixed reason codes — never
  the command text or the API key.

## CLI

```bash
export INSTABOX_API_KEY=ibk_...          # never printed or stored in receipts
savvy instabox machines                  # dry-run: plans, sends nothing
savvy instabox machines --live           # list machines
savvy instabox create --name heavy --vcpus 8 --mem-mib 16384 --live --approved
savvy instabox exec m_... --live --approved -- python3 train.py
savvy instabox offload heavy --create --live --approved -- python3 train.py
savvy instabox suspend m_... --live --approved
savvy instabox delete m_... --live --approved
```

`--live` dispatches for real; without it every command plans and receipts
only. `--approved` is the human approval for mutating operations (create,
exec, suspend, resume, stop, start, delete). Reads (`machines`, `get`,
`usage`) need no approval.

## Python

```python
import os
from savvy.gate import ActuationMode
from savvy.instabox import InstaboxPlug

with InstaboxPlug(api_key=os.environ["INSTABOX_API_KEY"],
                  mode=ActuationMode.DRIVE) as plug:
    outcome = plug.act("exec", machine="m_...",
                       params={"cmd": "python3 train.py", "timeoutSeconds": 600},
                       approved=True)
    print(outcome.status, outcome.result.json())
```

The plug is also registered as `sandbox/instabox` in the plug registry
(`default_registry().create("sandbox", "instabox", ...)`).

## API mapping

| Operation | Method and path | Access |
|---|---|---|
| `list` | `GET /v1/machines` | read |
| `get` | `GET /v1/machines/{id}` | read |
| `usage` | `GET /v1/usage` | read |
| `create` | `POST /v1/machines` + `Idempotency-Key` | write, approval |
| `exec` | `POST /v1/machines/{id}/exec` | write, approval |
| `suspend` / `resume` / `stop` / `start` | `POST /v1/machines/{id}/<action>` + `Idempotency-Key` | write, approval |
| `delete` | `DELETE /v1/machines/{id}` + `Idempotency-Key` + `X-Confirm-Delete: <id>` | write, approval |

## Limits and failure modes

- The API key is sent only in the `X-API-Key` header; `repr` masks it, error
  messages carry method/path/status only, and response headers are sanitized.
- 401/403 → `auth_denied`; 404 → `not_found`; timeout → `timeout`; network
  failure → `unreachable`; malformed JSON → `bad_response`. Auth, timeout and
  unreachable mark the plug unavailable with a cooldown (one attempt, no retry
  storm).
- `exec` timeout is bounded to 1–600 seconds (InstaBox's own limit); a
  command that runs past it is killed by InstaBox and exits 124.
- InstaBox bills machine runtime while a machine runs (a paused machine pays
  disk only), so the approval gate is also the spend control.
- Live verification against a real machine is not part of the unit tests:
  tests use an injected transport and a fake service.
