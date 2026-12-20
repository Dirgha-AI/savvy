# NOCA controller integration

Savvy can drive a NOCA target VM's Computer, Browser and Terminal controllers
through a plug, and import recorded NOCA task traces into Savvy observations
and hash-chained receipts. NOCA is [NVIDIA's Open Computer
Agent](https://github.com/NVIDIA/NOCA), Apache-2.0. This integration is a
**clean-room implementation of the studied interface**: it speaks the same
HTTP-shaped contract but contains no NOCA code. Attribution for the studied
interface is Apache-2.0 (NVIDIA NOCA); third-party components bundled with
NOCA (noVNC, pako, Go stdlib, the Ubuntu/Python/Rust runtimes) are not used
here.

Savvy core stays stdlib-only: the transport is injectable, defaults to
`urllib`, and nothing in `import savvy` opens a socket.

## Architecture

```
savvy.noca_plug.NocaPlug          gate -> allowlist -> approval -> state_id
        |                        -> dry-run/live -> hash-only receipt
        v
savvy.noca_controllers.NocaController    catalog allowlist, mutating tag,
        |                               state_id, artifact hashing
        v
savvy.noca_transport.NocaTransport      urllib HTTPS, CA + bearer token,
                                        typed errors, bounded timeout

savvy.noca_trace.import_trace     traj.jsonl + summary.json
        |                        -> redacted Savvy observation records
        v
savvy.receipts.ReceiptLog        hash-chained audit trail
```

| Module | What it owns |
|---|---|
| `src/savvy/noca_transport.py` | `NocaTransport` protocol; `UrllibNocaTransport`; `NocaResponse`; typed errors |
| `src/savvy/noca_controllers.py` | `RouteCatalog`, `Route`, path validation, `NocaController`, `ArtifactStore` |
| `src/savvy/noca_state.py` | `{param}` route templates (1-128 of `[A-Za-z0-9_.:-]`); `StateIdTracker` freshness epochs |
| `src/savvy/noca_lite.py` | `LiteClient`: one running session, `view()`, `send()`, `status()`, `terminate()` |
| `src/savvy/noca_tasks.py` | append-only task event store, pause/stop/inject/respond/feedback, `traj.jsonl` + `summary.json` export |
| `src/savvy/noca_trace.py` | trace import, secret redaction, per-event receipts, deterministic replay plan |
| `src/savvy/noca_plug.py` | `NocaPlug` behind the `noca/computer`, `noca/browser`, `noca/terminal` plugs |
| `src/savvy/noca_adapter.py` | `SavvyLiteAdapter`: expose a Savvy `ToolRegistry` as an in-process NOCA-style target |
| `src/savvy/noca_cli.py` | `savvy noca tools|health|send|import|export` |

## Compatibility

The studied contract and what this integration implements:

| NOCA protocol fact | Savvy implementation |
|---|---|
| Controllers served over HTTPS with a CA and service token | `UrllibNocaTransport(base_url, token=..., ca_path=...)`; token only in the `Authorization` header, never in URLs, reprs or errors |
| Strict route allowlist from the tool catalog (`version: 2`, `tools[]` with `name, service, method, path, mutating, available, description`) | `RouteCatalog.from_payload(...)`; exact `(service, method, path)` resolution, duplicate routes rejected |
| Unlisted route -> `unknown_route`; bad path -> `invalid_path` | `UnknownRoute` / `InvalidPath`, both raised before the transport is called |
| Lite requests: `GET`/`POST`/`DELETE` + optional JSON body and params | `NocaController.send(method, path, json_body=..., params=...)` |
| Response envelope `session_id, seq, service, method, path, route, mutating, status_code, headers, body` | `NocaResult` keeps all of it; HTTP statuses other than 401/403/404 are data, not exceptions |
| Computer screen actions need a `state_id` from a view | `StateIdRequired` unless a `state_id` (argument or body field) is present |
| `/health/live` + `/health/ready` (computer), `/health` (browser/terminal) | `NocaController.health()` / `NocaPlug.probe()`: one attempt per route |
| Task traces `traj.jsonl` + `summary.json` | `import_trace(...)` -> redacted events, observations, receipts; `export_trace(...)` writes the same shape from a `TaskStore`; `compile_replay_plan(...)` yields deterministic steps + screenshot refs |
| Lite sessions (`start`/`view`/`send`/`status`/`terminate`, one session, `session_running`/`session_exists`) | `LiteClient` in `savvy.noca_lite`; `SavvyLiteAdapter` serves the same semantics in-process for NOCA-style clients driving Savvy |
| Fresh `state_id` from a view for screen actions (stale refused) | `StateIdTracker` in `savvy.noca_state`: every view issues a new epoch; an older or never-issued id fails `stale_state_id` |
| Path parameters 1-128 of `[A-Za-z0-9_.:-]` | `resolve_pattern(...)` in `savvy.noca_state`; invalid captures fail `invalid_path` |
| Task events, feedback, pause/stop/inject/respond | `TaskStore` + `TaskControl` in `savvy.noca_tasks` (append-only JSONL; request bodies redacted/truncated, response bodies never stored) |

Not implemented (honestly out of scope): VM provisioning, the Go CLI, the
Pydantic agent loop and OpenShell sandbox policy. Live VM/device verification
is still required before claiming production readiness; tests use an injected
transport and a loopback fake service.

## Security model

- **Allowlist before dispatch.** A route must be an exact catalog entry. Paths
  are validated first: `..`/`.` segments (raw or percent-encoded), encoded
  separators, `//`, backslashes, query strings, fragments and control
  characters are all refused.
- **Mutating routes are tagged and gated.** `NocaController.send` refuses a
  mutating route without `approved=True`; `NocaPlug` requires approval for
  mutating routes *and* for gate `CONFIRM` verdicts, and runs the Savvy gate
  first (a terminal command body is gated as a script, so destructive shell
  text blocks outright).
- **Dry-run is the default.** `NocaPlug(mode="dry-run")` plans, resolves and
  receipts, and sends zero requests. Only `background`/`drive` dispatch.
- **Screen actions need a state id.** Computer mutating routes require
  `state_id` unless the catalog entry overrides `requires_state_id`.
- **Unavailable is honest.** Auth denial, timeout or unreachable becomes an
  `unavailable` outcome after one attempt, followed by a cooldown so a dead
  service cannot cause a retry storm. `close()` drops the transport.
- **Hash-only receipts.** Each step writes service, method, path, route,
  `mutating`, mode, status, fixed reason codes and SHA-256 digests of the
  request shape, response body and screenshot artifact. Tokens, bodies,
  screenshots and free-form text never enter a receipt.
- **Trace redaction.** Secret-bearing keys (`token`, `secret`, `password`,
  `api_key`, `authorization`, `cookie`, `credential`, ...) are replaced whole;
  `Bearer` credentials and explicitly supplied secret values are scrubbed
  from strings. Every other recorded field is preserved byte-for-byte.

## Usage

```python
from savvy.noca_controllers import ArtifactStore, NocaController, RouteCatalog
from savvy.noca_plug import NocaPlug
from savvy.noca_transport import UrllibNocaTransport
from savvy.receipts import ReceiptLog

transport = UrllibNocaTransport(
    "https://target-vm:8000", token="<service token>", ca_path="/path/to/ca.pem")
catalog = RouteCatalog.from_payload(catalog_payload)  # from `sandbox tools`

controller = NocaController("computer", transport, catalog,
                            artifacts=ArtifactStore("/var/lib/savvy/noca"))
result = controller.send("GET", "/v1/computer/state")

plug = NocaPlug(
    "computer", transport=transport, catalog=catalog,
    receipts=ReceiptLog("/var/lib/savvy/receipts.jsonl"), mode="dry-run")
outcome = plug.act("POST", "/v1/computer/click",
                   json_body={"x": 10, "y": 20}, state_id="state-1",
                   approved=True)  # approval comes from the gate/human in real use
```

Registry form (the plug factories are lazy):

```python
from savvy.plugs import default_registry

plug = default_registry().create(
    "noca", "terminal", transport=transport, catalog=catalog, mode="dry-run")
```

Trace import:

```python
from savvy.noca_trace import import_trace

imported = import_trace("traj.jsonl", "summary.json",
                        receipts_path="trace-receipts.jsonl",
                        secrets=["<service token>"])
ok, detail = imported.verify()      # hash chain intact
observations = imported.observations()
```

## Error taxonomy

| Error | `code` | When |
|---|---|---|
| `NocaAuthError` | `auth_denied` | HTTP 401/403 |
| `NocaNotFound` | `not_found` | HTTP 404 |
| `NocaTimeout` | `timeout` | socket/URL timeout |
| `NocaUnreachable` | `unreachable` | connection refused, DNS, other I/O |
| `NocaProtocolError` | `bad_response` | body is not valid JSON |
| `InvalidPath` | `invalid_path` | traversal/smuggling path |
| `UnknownRoute` | `unknown_route` | not in the catalog |
| `RouteUnavailable` | `route_unavailable` | catalog `available: false` |
| `MutatingRouteDenied` | `mutating_requires_approval` | mutating route without approval |
| `StateIdRequired` | `state_id_required` | screen action without a state id |

## Testing

Hermetic: a stdlib fake NOCA service (`tests/fixtures/noca/noca_fake_service.py`)
runs on loopback over plain HTTP, requires a bearer token and serves the
catalog, health routes and controller envelopes. TLS context selection is
tested with a patched context factory instead of certificates.

```bash
python3 tests/test_noca_transport.py
python3 tests/test_noca_controllers.py
python3 tests/test_noca_trace.py
python3 tests/test_noca_plugs.py
python3 tests/test_noca_lite.py
python3 tests/test_noca_tasks.py
python3 tests/test_noca_adapter.py
python3 tests/test_plugs.py
```

CLI usage:

```bash
savvy noca tools --local
savvy noca tools --base-url https://target-vm:8000 --token "$TOKEN" --ca ca.pem
savvy noca health --base-url https://target-vm:8000 --service computer --token "$TOKEN"
savvy noca send --base-url https://target-vm:8000 --service browser --method POST \
  --path /v1/browser/navigate --json '{"url":"https://example.com"}' --mode dry-run
savvy noca import --traj traj.jsonl --summary summary.json --receipts receipts.jsonl
savvy noca export --store events.jsonl --task-id t1 --out ./export
```
