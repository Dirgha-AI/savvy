# Savvy architecture

Savvy is a voice-first computer-use toolkit with two cores that implement the same
contracts: a zero-dependency Rust crate (`rust/src/lib.rs`) and a stdlib-only Python
package (`src/savvy/__init__.py`). It turns voice or text intent into governed action:
a planner proposes line commands, the grammar validates them, the gate classifies and
disposes, a verifier re-checks pointer targets, the actuator renders one command and an
injected executor runs it, and every step lands in a hash-chained receipt log from
which a replay workflow is compiled.

Both cores expose the MCP stdio server (`rust/src/main.rs`,
`rust/src/mcp_tools.rs`, and `src/savvy/mcp_server.py` / `savvy mcp`); the Python core
also speaks MCP as a client (`src/savvy/mcp_client.py`). Policy is fail-closed everywhere:
malformed input, a
failed transport, an unverified point or a missing configuration stops the step
instead of degrading it, and credentials are never part of model-visible state.

Paths below are relative to the repository root. Sibling documents:
[quickstart](quickstart.md), [plugs](plugs.md), [a11y](a11y.md),
[devices](devices.md), [browser](browser.md), [receipts](receipts.md),
[overlay](overlay.md), [identity and read-back](identity-and-readback.md),
[task API](task-api.md), [testing](testing.md), [packaging](packaging.md),
[prior art](prior-art.md).

## Repository layout

| Path | Contents |
|---|---|
| `src/savvy/` | Python core and optional local backends (stdlib-only at import) |
| `src/savvy/drivers/` | OS and device perception drivers (UIA, AX, AT-SPI, WDA, Android, screen) |
| `rust/src/` | Rust core library and CLI binary |
| `rust/tests/` | Rust integration, parity, fuzz, security and performance tests |
| `tests/` | Python unittest suite, fixtures and `tests/integration/` contract test |
| `schema/` | Published JSON contracts (`receipt.schema.json`, `receipt-v1.schema.json`) |
| `scripts/` | Release, SBOM, dataset, evaluation, acceptance and demo scripts |
| `modal/` | Modal GPU jobs (grounding evaluation, LoRA training, EnvRisk harness) and receipts |
| `datasets/` | Dataset cards, risk-v0 data split and risk-v1 pilot files |
| `catalogs/` | Licence-tagged dataset catalogs and decider base candidates |
| `examples/` | Runnable embedding and custom-plug examples |
| `extension/` | Optional Chrome Manifest V3 bridge for an existing browser session |
| `shell/` | Render-only overlay canvas (`overlay.html`) |
| `notebooks/` | Kaggle decider notebook |
| `tools/` | Standalone annotation page |
| `paper/` | Grounding paper, figures and submission sources |
| `docs/` | Guides listed in the [README](../README.md) |
| `.github/workflows/` | CI, acceptance and PyPI publishing workflows |

## Layers

| Layer | Rust module(s) | Python module(s) | Responsibility | Key invariant |
|---|---|---|---|---|
| Grammar | `rust/src/grammar.rs` | `src/savvy/grammar.py` | Incremental line-command parsing of streamed planner output; lenient about bullets, fences, backticks, `click(10, 20)`, smart quotes; prose is collected, not fatal. | `press #N` is valid only when an element table was shown and `N` is in it. |
| Gate | `rust/src/gate.rs` | `src/savvy/gate.py` | Exhaustive risk classification (read/write/spend/destructive), hard-rule blocks (destructive shell/API, injection, traversal, secrets), unicode normalization, domain guard for browser/network targets, confirmation for destructive/send/spend, actuation-mode allowlist, credential-text detection, fail-closed JSON/unknown actions. | The model proposes, the gate disposes: no side effect without an `ALLOW`, credential/secret text and unsafe targets block outright, and unknown/malformed actions fail closed with a named reason. See [gate.md](gate.md). |
| Decider | `rust/src/decider.rs` | `src/savvy/decider.py`, `src/savvy/decider_remote.py`, `src/savvy/calibration.py` | Bounded judgments only (speech-for-me, step-done, risky, plan-stale); offline rules by default, one-token logprob decider with calibration, remote plug over an injected transport. | Judgments stay bounded; a malformed or out-of-range remote reply yields no judgment and is counted as an error. |
| Judge | - | `src/savvy/judge.py` | Deterministic prompt-injection and bot-block/captcha signal scan over page/OCR/a11y text and tool outputs; optional model hook receives bounded redacted text and can only add flags. | Offline and deterministic by default; no network; excerpts are redacted and bounded, and flags are signals rather than authorization. |
| Approval | `rust/src/approval.rs` | `src/savvy/approval.py` | Out-of-band approval tokens bound to the canonical action hash, expiry and single-use nonce; host-side authority and hardened prompt. | The model cannot mint, replay or retarget an approval; only a `human` source may grant. |
| Policy | - | `src/savvy/policy_manifest.py` | Versioned declarative policy manifests, digest check, fail-closed evaluation with fixed precedence. | Default is always deny; malformed manifests fail closed. |
| Session | `rust/src/session.rs`, `rust/src/session_log.rs` | `src/savvy/session.py`, `src/savvy/config.py` | Enum-only state machine, governed worker, admission bound, fail-closed configuration; durable hash-chained session log in Rust. | State holds fixed states and event codes only; side effects run only after the policy gate returns literal `True`. |
| Receipts (v0) | `rust/src/receipts.rs`, `rust/src/sha256.rs` | `src/savvy/receipts.py`, `src/savvy/receipt_schema.py` | Append-only hash-chained JSONL (seq/prev/hash, canonical JSON), forbidden-key rejection, chain verification, trajectory-to-replay-workflow compiler. | Media and secrets are rejected at the boundary, never redacted after; `schema/receipt.schema.json` is the published contract. |
| Receipts v1 | - (Rust parity follow-up) | `src/savvy/jcs.py`, `src/savvy/ed25519.py`, `src/savvy/receipt_v1.py`, `src/savvy/anchor.py` | RFC 8785 canonical bytes, per-record Ed25519 signatures with key ids, versioned schema, frozen vectors, offline verification, injectable chain-head anchor hook. | Tamper on any field/byte is rejected offline; `schema/receipt-v1.schema.json` is the frozen contract; no network in core. |
| Replay | `rust/src/receipts.rs` (`compile_workflow`) | `src/savvy/replay.py`, `src/savvy/clock.py`, `src/savvy/golden.py` | Deterministic replay of compiled workflows: gate, execute through an injected executor, verify, receipt; stop at the first failure; injected clock/RNG and 50 golden traces. | No model is consulted; no ambient wall-clock/RNG in the chain; raw command text never enters a receipt, only its SHA-256; `CONFIRM` blocks unless explicitly approved. |
| Devices / executors | `rust/src/devices.rs`, `rust/src/executor.rs` | `src/savvy/devices.py`, `src/savvy/phone_session.py`, `src/savvy/phone_executor.py` | Device kinds, macro-neutral steps, normalized 0-1000 coordinates, `PhoneAction` rendering, typed handover outcomes, round-0 routing, phone session loop, and gate-first Android/iOS phone executor plugs with hash-only receipts and hashed artifacts. | The device layer maps and renders; executors dispatch only through injected transports in live modes and never bypass the gate. |
| Planner / providers | `rust/src/providers.rs`, `rust/src/instant.rs` | `src/savvy/planner.py`, `src/savvy/providers.py` | Streamed planner over an injected `Transport`; OpenAI-compatible SSE adapter without vendor SDKs; `vendor:model` and decider spec parsing; instant local command mapping. | Core parses specs only; a transport error or an empty plan becomes `PlannerError`. |
| Actuator | `rust/src/executor.rs` (execution plug) | `src/savvy/actuator.py` | Wires the ladder for one step: classify, mode check, live identity gate, verify pointer, render command, read-back preflight, dispatch, post-write read-back, receipt; carries the latest judge flags on the outcome and receipt. | It never re-implements a rung; dry-run plans, guide only speaks, background/drive dispatch only what the gate and mode allowed; a live write is `executed` only when its read-back succeeded. |
| Desktop executor | - | `src/savvy/desktop.py` | Injectable `DesktopExecutor` plug (capabilities, observe/locate/act, readback hook), honest optional-dependency probes for Windows UIA, macOS AX, Linux AT-SPI and pyautogui, deterministic fake backend, gated `DesktopRunner` with receipts and dry-run/live diff. | Unavailable backends report a reason and raise; dry-run and live runs produce the same action sequence and differ only in dispatch. |
| Verifier / identity / read-back | `rust/src/verify.rs` | `src/savvy/click_verify.py`, `src/savvy/gui_actor_verify.py`, `src/savvy/identity_gate.py`, `src/savvy/readback.py` | Pre-action check that a grounded point is the intended control: geometric verifier, model-verifier seam, composite; GUI-Actor-style click guard fails closed for mutating clicks; before-click identity gate compares planned window/element context with fresh evidence; write read-back polls post-dispatch state with injected clock/sleeper. | Fails closed when no verifier accepts, when evidence is stale/wrong-window/missing/disabled/changed/moved/ambiguous, or when read-back mismatches/times out/errors; verdicts are pure functions of their inputs and evidence is hash-only. |
| Perception / locate | `rust/src/perception.rs` | `src/savvy/perception.py`, `src/savvy/locate.py`, `src/savvy/observe.py` | Changed-region frame diffing with own-surface exclusion; fusion of accessibility, DOM and pixel channels into one numbered element table; one observation pass with window identity, frame SHA-256, monotonic seq and capture clock that also runs the judge on element, OCR, page and tool text. | Only changed, non-excluded blocks are candidates to leave the device; fusion is deterministic, so the same rows always produce the same refs. |
| A11y adapters | - | `src/savvy/a11y.py`, `src/savvy/a11y_conformance.py` | Cross-platform AT-SPI, UIA, AX and AccessKit-style JSON adapters over injected JSON/text transports; canonical observe-only tree with stable refs/ids, roles, names, states, actions and bounded size; gate-first proposals; shared conformance runner. | No platform library is bundled or imported; absent/error/malformed backends return an honest unavailable tree; adapters never actuate. |
| Drivers | - | `src/savvy/drivers/`, `src/savvy/browser_a11y.py`, `src/savvy/browser_dom.py`, `src/savvy/browser_cdp.py`, `src/savvy/browser_extension.py`, `src/savvy/browser_device.py`, `src/savvy/browser_executor.py` | OS, browser and phone backends over injected transports: Windows UIA, macOS AX, Linux AT-SPI, DOM snapshot, accessibility-tree fast path, CDP transport with page actions and optional bounded Chromium launch, extension bridge, WebDriverAgent HTTP, Android ADB, PowerShell screen capture; gate-first browser executor with artifacts and selector-free replay. | Fail closed: errors become `[]` plus `last_error` or a typed error, never a partial result; perception drivers never click or type on their own; browser actions are gated and dry-run by default. |
| Voice | `rust/src/voice.rs` | `src/savvy/voice.py`, `src/savvy/voice_backends.py`, `src/savvy/voice_local.py`, `src/savvy/voice_sherpa.py`, `src/savvy/voice_loop.py`, `src/savvy/voice_offline.py`, `src/savvy/voice_realtime.py`, `src/savvy/audio_win.py`, `src/savvy/dictation.py`, `src/savvy/code_dictation.py` | Backend registry with licence metadata; lazy on-device STT/TTS/wake backends; dependency-injected STT -> decider -> planner -> TTS loop with barge-in; offline wake -> VAD -> streaming STT -> read-back loop with a state machine and latency tracking; duplex provider records; Windows microphone capture; dictation sinks; code-aware formatting, edit commands with undo/redo and a push-to-talk latency budget. | Nothing heavy is imported at module load; a missing runtime raises an error naming the extra, a raising backend never advances the session, and the code formatter fails closed on an unclosed quote or an empty case marker. |
| Memory | - | `src/savvy/memory.py` | Tenant-scoped notes that survive the session and compaction. | Notes are scoped by task id and sensitive text is refused, not stored redacted; exports carry notes only, never media. |
| Skills | - | `src/savvy/skills.py`, `src/savvy/skill_conformance.py` | Discovery, frontmatter parsing and intent matching for `SKILL.md` directories; conformance-gated skill registry. | Loading one skill is fail-closed; bulk discovery is fail-soft and skips malformed skills; a skill is exposed only after its conformance task passes. |
| Macros | - | `src/savvy/macros.py` | Named app workflows made of macro steps, validation, routing, success statistics, stable JSON persistence, replay planning. | Executes nothing itself. |
| App map | - | `src/savvy/app_map.py` | Per-app operation map (open a page, search, complete a booking) with round-0 routing before any vision call and mining from recorded sequences. | Executes nothing itself; operations persist as stable JSON. |
| Privacy | - | `src/savvy/privacy.py`, `src/savvy/vault.py` | Identifier redaction (e-mail, card, phone, Aadhaar, PAN, OTP, secret assignments), known-secret scrubbing and JSON-like payload redaction; pluggable secret vault with `{{secret:name}}` handles resolved only at the actuator boundary under domain/app/target/action scope. | Fixed order so the most specific pattern wins; redaction is idempotent; unknown or out-of-scope handles fail closed without leaking values. |
| Overlay / HUD | - | `src/savvy/overlay.py`, `shell/overlay.html` | Loopback-only HTML/canvas HUD with status, current step, action highlight and accessible approval prompt; pluggable pending-approval store; receipt-backed decisions; capture exclusion via `OverlayWindow`. | Loopback binding only; only `human` input can approve; overlay bounds are masked from observation frames/diffs/elements and recorded in metadata. |
| Env risk | `rust/src/sha256.rs` (hashing only) | `src/savvy/envrisk.py`, `src/savvy/envrisk_runner.py` | Consequence-grounded effect detection: snapshot a sandbox, diff before/after, turn effects into gate labels; bounded episode runner. | Stdlib-only and VM-free; labels come from observed effects, not opinion. |
| Conformance | - | `src/savvy/conformance.py` | Runs sealed task directories: baseline program, broken control, evaluator subprocess with an allowlisted environment. | A non-conformant task is never run; the evaluator runs without a shell and with keys/tokens dropped. |
| Benchmark harness | - | `src/savvy/benchmark.py` | JSONL/JSON task packs, fixture browser/phone/desktop executors, selector-free replay, per-task scoring and a baseline regression gate. | Plans replay twice and must agree; a task passes only on the expected final state; receipts hold ids, digests and reason codes only. |
| MCP server | `rust/src/main.rs`, `rust/src/mcp_tools.rs` | `src/savvy/mcp_server.py` | Newline-delimited JSON-RPC stdio server: `initialize`, `tools/list`, `tools/call` for dry-run tools. | No tool executes an action; every reply is one JSON-RPC line and over-long request lines are rejected (`MCP_MAX_LINE`). |
| MCP client | - | `src/savvy/mcp_client.py` | Consumes other MCP servers over newline-delimited JSON-RPC through a one-method transport plug (stdio child process or test fake). | Malformed JSON, mismatched ids, JSON-RPC errors and tool errors raise `McpError`, never a silent `None`. |
| Exec | `rust/src/main.rs` (CLI) | `src/savvy/exec_cli.py`, `src/savvy/exec_terminal.py` | Command execution rungs: generated CLI as a device, terminal commands, and the CLI entry point. | argv lists only, never a shell; the gate classifies before spawn; sanitized env with `PYTHONPATH` stripped; bounded timeout. |
| Onboarding / help | `rust/src/demo.rs` | `src/savvy/cli.py`, `src/savvy/onboarding.py`, `src/savvy/diagnostics.py`, `src/savvy/helpdocs.py` | `savvy doctor` environment checks, offline `savvy demo`, read-only diagnostics, per-app help documents built from accessibility snapshots. | Checks never capture, click, open a microphone or touch the network. |
| Facade / plugins | - | `src/savvy/api.py`, `src/savvy/plugs.py`, `src/savvy/checkpoint.py` | One embeddable `Savvy` object with every plug injectable; named `kind/name` plug registry; resumable atomic checkpoints. | Absent plugs fail closed; registry resolves exactly one factory or raises `KeyError`. |
| Task API | - | `src/savvy/task_service.py`, `src/savvy/task_http.py`, `src/savvy/task_cli.py` | Persistent task state machine + event log, approval-gated actions, screenshot receipt artifacts, loopback HTTP/SSE server and `savvy task` CLI. | Binds 127.0.0.1 only; 0600 token file with constant-time compare; mutating actions need host approval ids; unsupported capabilities fail closed. |
| Training / eval helpers | `rust/src/sha256.rs`, `rust/src/mcp_tools.rs` | `src/savvy/grounding_prompts.py`, `src/savvy/sft_rows.py`, `src/savvy/adapter_ref.py`, `src/savvy/resume.py`, `modal/*.py` | Native grounding prompt builders/parsers, SFT row conversion, adapter reference parsing, dataset preparation and evaluation harnesses. | Pure helpers are stdlib-only; GPU jobs run on Modal and emit receipts. |
| InstaBox offload | - | `src/savvy/instabox.py`, `src/savvy/instabox_plug.py`, `src/savvy/instabox_cli.py` | Clean-room InstaBox REST client (machines list/get/create, exec, suspend/resume/stop/start, delete, usage), injectable transport, gate-first `sandbox/instabox` plug and `savvy instabox` CLI. | Dry-run by default; mutating operations need approval; commands are gate-classified before dispatch; receipts are hash-only; the API key stays in the `X-API-Key` header and never in reprs, errors or receipts. |

## One governed step

```
intent
  (voice_loop.VoiceLoop.feed_partial, Savvy facade, or rust/src/instant.rs for instant commands)
    |
    v
planner.py   LinePlanner.plan  ->  streamed command lines
    |
    v
grammar.py   LineParser / parse_line  ->  ParsedCommand        [rust: grammar.rs]
    |
    v
gate.py      classify(action) -> (Risk, GateDecision, reason); mode_allows(mode, action)
    |
    v
identity_gate.py  IdentityGate.verify(planned, fresh)         (live pointer/write)
    |
    v
click_verify.py  GeometryVerifier.verify(point, element)      (pointer actions only)
    |
    v
actuator.py  Actuator.act  ->  rendered command line  +  before read-back snapshot
    |
    v
device executor  actuator.DeviceExecutor.run / rust executor.rs Executor
    |
    v
readback.py  WriteReadBack.verify(action, element, before)    (live writes only)
    |
    v
receipts.py  ReceiptLog.append(kind, payload)  ->  chained JSONL
    |
    v
receipts.py  compile_workflow(events)  ->  replay workflow  ->  replay.py ReplayEngine
```

Actuation modes decide how far a step travels:

| Mode | Allowed | Dispatches |
|---|---|---|
| `dry-run` (default) | All actions are classified and planned | Nothing; the outcome records the planned command |
| `guide` | `point`, `say`, `done`, `wait` only | Nothing; the embedding product speaks or draws the cue |
| `background` | Element-targeted actions and guidance verbs | Only element-table actions through an executor |
| `drive` | Any gate-allowed action | Through an executor; approval and hard rules still apply |

Notes:

- In `DRY_RUN` the ladder stops at a planned command; `GUIDE` only speaks; only
  `BACKGROUND` and `DRIVE` dispatch to a device, and `DRIVE` additionally requires live
  mode and upstream confirmation.
- `Actuator.act` appends a receipt on every return path, including blocked and failed
  paths. Receipts carry timings, status, kind, mode, `command_sha256`, verdict flag and a
  fixed reason code, never raw action text, targets or exception messages. Additive judge
  fields (`prompt_injection_detected`, `bot_block_or_captcha_detected`, `reasons`,
  `confidence`, `redacted_excerpt`) carry the latest observed signals; `Savvy.judge`
  scans ad-hoc text/tool output and writes a `judge` receipt.
  fixed reason code, never raw action text, targets or exception messages.
- `{{secret:name}}` placeholders in `Action.text` are resolved by the optional `vault`
  plug only after the gate, mode and verifier pass, using the `scope` passed to `act`
  (domain/app/target) and the action kind. Unknown or malformed handles, a missing vault
  or a scope mismatch block the step. Outcomes and receipts carry the masked command
  (`[SECRET]`), never the resolved value.
- A missing executor in a live mode is denied and raises `ActuationDenied` after
  recording the blocked outcome. An executor exception becomes a blocked, receipted
  outcome.
- Live pointer/write steps require a `planned_context` verified against fresh evidence
  by `IdentityGate`; missing/stale/wrong-window/changed/moved/ambiguous evidence fails as
  `identity_failed` before dispatch. Live writes also require a `WriteReadBack` probe and
  a before snapshot; after dispatch the state is polled and verified, and failure is
  `readback_failed`, never `executed`. Dry-run and guide make no probe calls. Receipts
  carry `identity_ok`, `identity_reason`, `readback_ok`, `readback_reason`,
  `readback_attempts` and `readback_evidence_sha256` (hash only). See
  [identity-and-readback.md](identity-and-readback.md).
- `savvy.api.Savvy` wraps the same rungs for embedders: `start`, `observe`, `decide`,
  `plan`, `act`, `status`, `stop`. Only `config` and `receipts` are required; every
  other constructor argument is a plug, and an absent plug returns `None` or raises
  instead of guessing.
- The Rust CLI exercises the same grammar, gate, receipts and verification through
  `parse`, `bench`, `replay`, `demo` and `mcp`, and exposes `AdbExecutor` behind the
  `Executor` trait.

## Session states and approvals

`SessionMachine` (Python and Rust) holds only enum states and fixed event codes.

| State | Events |
|---|---|
| `idle` | `session.start` -> `notice_pending` |
| `notice_pending` | `notice.ack` -> `consent_pending` |
| `consent_pending` | `consent.granted` -> `listening`; `consent.denied` -> `stopped` |
| `listening` | `speech.heard` -> `planning`; `session.stop` -> `stopped` |
| `planning` | `plan.ready` -> `acting`; `approval.required` -> `approval_pending`; `plan.failed` -> `failed` |
| `acting` | `action.done` -> `verifying`; `approval.required` -> `approval_pending`; `session.stop` -> `stopped` |
| `approval_pending` | `approval.granted` -> `acting`; `approval.denied` -> `stopped` |
| `verifying` | `verify.passed` -> `done`; `verify.failed` -> `failed`; `session.stop` -> `stopped` |
| `done`, `failed`, `stopped` | `session.reset` -> `idle` |

- **Supersede.** A spoken correction during planning, acting or approval cancels the
  unfinished step and returns to `listening`; completed steps stand.
- **Admission.** `Admission(limit)` bounds concurrent sessions; `acquire` returns `False`
  at the limit.
- **Governed worker.** `Worker(mode, gate)` runs a callable only when mode is `live`
  and the gate returns literal `True`. `disabled` raises, `dry-run` returns `None`, and
  an unknown mode is denied.
- **Approval tokens.** `ApprovalAuthority` holds a host secret and issues HMAC-bound
  tokens over `{kind, text, target}` with an expiry and single-use nonce. Only
  `source="human"` may issue; injected, default and timeout sources are rejected.
  `ApprovalPrompt` renders a human prompt that cannot approve itself.
- **Policy manifests.** `PolicyManifest` / `PolicyEngine` evaluate declarative rules
  with a digest over canonical rule JSON, fixed precedence and a forced deny default.

## Trust boundaries

| Boundary | Assumption | Enforced by |
|---|---|---|
| Model output is untrusted | The planner and decider may emit anything, including element ids that were never shown. | `src/savvy/grammar.py` (element-ref validation), `src/savvy/gate.py` (classify + mode allowlist), `src/savvy/decider.py` (bounded judgments), `src/savvy/decider_remote.py` (strict reply validator), `rust/src/grammar.rs`, `rust/src/gate.rs`. |
| Tool and device output is untrusted | A driver, transport or remote server may fail, hang or return malformed data. | `src/savvy/drivers/` fail closed to `[]` plus `last_error`; `src/savvy/browser_dom.py` raises typed `DomError`; `src/savvy/browser_cdp.py` raises typed `CdpError` with bounded timeouts; `src/savvy/browser_a11y.py` refuses ambiguous or missing targets; `src/savvy/mcp_client.py` raises `McpError`; `src/savvy/receipts.py` and `src/savvy/receipt_schema.py` verify the chain. |
| Credentials never reach the model | Secrets belong to the environment or the credential gateway, never to prompts, state or receipts. | `gate.is_credential_text`, `src/savvy/privacy.py` redaction, `src/savvy/receipts.py` forbidden keys, `src/savvy/session.py` enum-only state, redacted `SavvyConfig` repr. |
| Approval is out of band | Model output must not be able to grant itself permission. | `src/savvy/approval.py`, `rust/src/approval.rs`, `src/savvy/actuator.py` (`approved` argument only), `src/savvy/browser_device.py`, `src/savvy/browser_executor.py` (explicit `Approval` for confirm-gated browser steps). |
| Local process boundary | Child processes and shells are hostile surfaces. | `src/savvy/exec_terminal.py` (argv only, binary allowlist, sanitized env), `src/savvy/exec_cli.py` (argv, sanitized env), `src/savvy/conformance.py` (evaluator subprocess, minimal environment), `rust/src/executor.rs` (bounded timeout), `rust/src/main.rs` (MCP line cap). |
| Media boundary | Screenshots, audio and transcripts may contain private data. | `src/savvy/perception.py` excludes Savvy's own surface and DLP rectangles; `src/savvy/receipts.py` rejects media fields at the boundary; `scripts/autolabel_desktop.py` refuses to write captures inside the repository. |
| Target identity and write effects | A planned click can go stale, land in another window or hit a moved/disabled/duplicate control; a dispatch can fail silently. | `src/savvy/identity_gate.py` compares planned context with fresh evidence and fails closed; `src/savvy/readback.py` verifies post-write state with hash-only evidence; `src/savvy/actuator.py` blocks live writes without both plugs. |
| Browser and device actions | Page content and device state can be adversarial. | `src/savvy/browser_device.py` and `src/savvy/browser_executor.py` classify before any DOM/CDP call and reject selector-bearing steps; `src/savvy/browser_cdp.py` rejects unsafe URL schemes; `src/savvy/drivers/android.py` quotes interpolated shell values; `rust/src/devices.rs` validates packages and quotes shell values. |
| Conformance tasks and datasets | Task directories can contain arbitrary code and data. | `src/savvy/conformance.py` validates tasks and runs evaluators with an allowlisted environment; Savvy is a library, not a sandbox — run untrusted tasks in an OS sandbox. |

## Core and plugs

- **Core** is everything in the layer table: stdlib-only Python (`dependencies = []` in
  `pyproject.toml`; `src/savvy/__init__.py` states core imports are stdlib-only and
  perform no network or media I/O) and zero-dependency Rust (`[dependencies]` is empty
  in `rust/Cargo.toml`).
- **Plugs** are what the embedding product injects: driver OS backends and transports
  (`browser_dom.Transport`, `wda.HttpTransport`, the screen/UIA PowerShell capture),
  device executors (`actuator.DeviceExecutor`, `rust/src/executor.rs` `Executor`), voice
  models (`src/savvy/voice.py` registry; `src/savvy/voice_backends.py` lazy backends) and
  model weights (planner transport, grounder, trained decider).
- **The rule: core imports no heavy dependency.** Optional extras are declared in
  `pyproject.toml` `[project.optional-dependencies]`, heavy libraries are imported inside
  the method that needs them, and a missing runtime raises `RuntimeError` naming the
  extra. Importing Savvy never opens a socket, starts audio or loads a model.
- **Plug registry.** `src/savvy/plugs.py` maps `kind/name` slugs to factories, validates
  lowercase slug syntax, refuses duplicate registration unless `replace=True`, resolves
  exactly one factory or raises `KeyError`, and loads third-party entry points from the
  `savvy.plug.<kind>` group. See [plugs.md](plugs.md).

## Desktop executor (S1)

`src/savvy/desktop.py` is the injectable desktop control seam. A
`DesktopExecutor` reports `DesktopCapabilities` and exposes `observe`,
`locate`, `act` and `readback` (with a `readback_hook(action, executor)`
override). Optional runtimes are imported lazily: `probe_desktop` /
`probe_all` check `pywinauto` on Windows, `pyobjc` ApplicationServices on
macOS, AT-SPI plus display on Linux, and `pyautogui` as the pixel fallback.
Missing libraries, wrong platforms and missing displays are reported as
`available=False` with a reason, and every method raises `DesktopUnavailable`
instead of pretending to work. `AutoDesktopExecutor` picks the first
available accessibility adapter and falls back to pyautogui; the deterministic
`FakeDesktopExecutor` covers tests without an OS.

`DesktopRunner` gates each `DesktopAction` (`click`, `type`, `key`, `scroll`,
`drag`, `wait`, `observe`, `locate`, `readback`), writes `desktop.step` and
`desktop.task` receipts (action hashes and fixed fields only), triggers the
read-back hook after live writes, and fails closed on blocked, missing-target
or failed-read-back steps. **Dry-run invariant:** the same task run in
dry-run and live mode produces the same canonical action list; only dispatch
and the receipt status differ (`diff_dry_live`). The 15-task fixture suite
(`tests/fixtures/desktop_tasks.json`) passes on the fake backend in both
modes; live VM acceptance on Windows/macOS/Linux remains the open S1 gate.

## Receipts, replay and schema

- A receipt log is append-only JSONL. Each record has `seq`, `prev`, `kind`, `payload`
  and `hash`. The first record's `prev` is `GENESIS`.
- The hash is SHA-256 over the canonical JSON of `{kind, payload, prev, seq}` with
  sorted keys and compact separators. Python and Rust implement the same preimage and
  verify each other's chains; Python `verify` also accepts a legacy pipe-separated
  preimage while `LEGACY_PIPE` is true.
- Payload key names are checked against a case-insensitive substring list
  (`screenshot`, `audio`, `password`, `secret`, `api_key`, `token`, `credential`).
  Python walks nested dicts and lists up to bounded depth and node counts, reporting the
  dotted path; Rust applies the substring rule to the serialized payload and enforces a
  depth cap. Matching key names are rejected at the boundary, never redacted after.
- `TIMING_PHASES` is fixed and shared: `observe`, `transport`, `inference`, `dispatch`,
  `app_response`, `feedback`. Timing values are numbers rounded to three decimals.
- `compile_workflow(events)` keeps only steps with `executed=True` and `verified=True`
  and counts the dropped ones. `ReplayEngine` in `src/savvy/replay.py` gates, executes,
  verifies and receipts each step through an injected executor and stops on the first
  failure; `model_calls` is always zero. A `CONFIRM` step is blocked unless the step has
  `"approved": true`.
- **Receipt v1** is a separate signed contract (`src/savvy/receipt_v1.py`,
  `schema/receipt-v1.schema.json`): each record is one canonical RFC 8785 JSON line with
  `v=1`, `seq`, `prev`, `kind`, `payload`, `hash` and an Ed25519 `sig` (`alg`, `key_id`,
  `value`). `hash = sha256(JCS({v,seq,prev,kind,payload}))`; the signature covers
  `b"savvy-receipt-v1\x00" + JCS({v,seq,prev,kind,payload,hash})`.
  `src/savvy/jcs.py` is stdlib RFC 8785; `src/savvy/ed25519.py` is a pure-Python RFC 8032
  reference verifier/signer (optional `receipts-ed25519` extra for constant-time signing).
  `ReceiptLogV1` resumes only after `verify_v1` accepts the existing chain; `verify_v1`
  rejects legacy pipe/v0 downgrades, duplicate keys, trailing data, non-canonical lines
  and any field tamper offline.
- **Anchor hook.** `src/savvy/anchor.py` defines `AnchorHead`, `AnchorProof` and
  `AnchorHook` with `NullAnchor`, `FileAnchor` and `CallbackAnchor`. `ReceiptLogV1.anchor()`
  (and `anchor_every=N` after every Nth append) validates that the hook's proof binds the
  current head; hook errors raise `AnchorError` after the record commit. No network calls
  in core; external witnesses are plugs.
- **Deterministic replay.** `ReplayEngine` takes injected `Clock`/`Rng` seams from
  `src/savvy/clock.py` (default `FakeClock(0)`/`SeededRng(0)`), records integer
  `dispatch_ms`/`clock_ms` plus `trace_id` and `workflow_sha256`, and never reads ambient
  wall-clock time or `os.urandom`. `ReplayResult.to_dict()` is stable JCS-hashable JSON.
  `src/savvy/golden.py` and `tests/golden/traces/` pin 50 deterministic traces checked by
  `tests/test_replay_golden.py`.
- `schema/receipt.schema.json` (JSON Schema draft 2020-12) requires exactly the five v0
  fields; `src/savvy/receipt_schema.py` validates single records and collects every chain
  problem with line numbers. `schema/receipt-v1.schema.json` freezes the signed v1 record.
- Details, snippets and trust limits are in [receipts.md](receipts.md); golden trace
  format is in `tests/golden/README.md`.

## Devices and channels

`src/savvy/devices.py` and `rust/src/devices.rs` define the device-neutral layer:
`DeviceKind` (`desktop`, `phone`, `browser`, `cli`, `terminal`, `embodied`),
`DeviceOutcome` (`done`, `needs_handover`, `launch_refused`, `unsupported`),
`MacroStep`, normalized 0-1000 coordinates, `PhoneAction.to_adb`, round-0 macro routing
and a sanitized `cli-hub` command builder. It maps and renders; it executes nothing.

| Channel | Perception | Actuation | Status |
|---|---|---|---|
| Windows desktop | `drivers/uia.py` (read-only UIA tree via PowerShell), `drivers/screen_win.py` (PowerShell capture, changed regions); `a11y.UiaAdapter` (UIA-shaped JSON over injected transport) | `desktop.py` `WindowsUiaExecutor` (optional `pywinauto` probe) behind `DesktopExecutor`; `Actuator` + injected executor for scripted steps | Adapter and fake backend tested; live VM acceptance pending |
| macOS desktop | `drivers/ax.py` (AX dump parser and `FakeAxTransport`), live JXA smoke in `scripts/ax_smoke.py`; `a11y.AxAdapter` (AXUIElement-shaped JSON over injected transport) | `desktop.py` `MacosAxExecutor` (optional `pyobjc` probe) behind `DesktopExecutor` | Adapter and fake backend tested; live VM acceptance pending |
| Linux desktop | `drivers/atspi.py` (AT-SPI dump parser and `FakeAtspiTransport`), live smoke in `scripts/atspi_smoke.py` + GTK fixture; `a11y.AtspiAdapter` (D-Bus JSON/text fixture transport) | `desktop.py` `LinuxAtspiExecutor` (AT-SPI probe) behind `DesktopExecutor`; `PyAutoGuiExecutor` pixel fallback | Adapter and fake backend tested; headless acceptance script and CI job exist |
| Android phone | `drivers/android.py` (`AndroidDriver` over injected `AdbRunner`) | `phone_executor.py` (`AndroidPhoneExecutor`, `phone/android-adb`); `AdbExecutor` in Rust | Gate-first plug with dry-run default, hash-only receipts, hashed artifacts and fixture tasks; emulator run pending |
| iOS phone | `drivers/wda.py` (`WdaClient` over injected `HttpTransport`) | `phone_executor.py` (`WdaPhoneExecutor`, `phone/ios-wda`) | Gate-first plug with dry-run default, hash-only receipts, hashed artifacts and fixture tasks; live WDA session pending |
| Browser | `browser_dom.py` (`DomDriver`), `browser_cdp.py` (`CdpTransport` + a11y snapshot/actions), `browser_a11y.py` (numbered table), `browser_extension.py` (`ExtensionBridge`) | `browser_device.py` (`BrowserDevice`), `browser_executor.py` (`BrowserExecutor` + selector-free replay) | DOM driver, stdlib CDP transport with a11y fast path, gate-first executor, hashed artifacts, selector-free replay and optional extension bridge in-tree |
| CLI software / terminal | stdout, exit codes | `exec_cli.py` (`CliHubExecutor`), `exec_terminal.py` (`TerminalExecutor`), `dictation.py` subprocess sinks | argv-only, gate-first, allowlisted, bounded |
| Phone session loop | - | `phone_session.py` (`PhoneSession`) routes macros then falls back to a planner through an injected runner | Dry runner for tests; real backend injected |

Browser paths are described in [browser.md](browser.md); the device matrix and
principles are in [devices.md](devices.md).

## Voice

- `src/savvy/voice.py` defines `BackendInfo`, the `STTBackend` and `TTSBackend`
  protocols, `NullVoice` (fail-closed placeholders) and `REGISTRY`, the licence-tagged
  table of known backends. Phonon-31M English (Apache-2.0) is the default TTS; the
  40M non-commercial checkpoints are listed but excluded from defaults unless supplied
  by the user. The Rust `voice.rs` registry mirrors the same entries.
- `src/savvy/voice_backends.py` provides lazy implementations (`FasterWhisperSTT`,
  `OpenWakeWord`, `PiperTTS`, `PhononTTS`) and `resolve_tts(requested_id, allow_nc)`.
  Importing the module loads nothing heavy; constructing a backend imports its runtime
  inside the method or constructor that needs it and raises `VoiceBackendError` naming
  the extra when absent.
- `src/savvy/voice_sherpa.py` provides an offline sherpa-onnx STT backend
  (`SherpaSTT`, model files resolved from `SAVVY_SHERPA_MODEL` or a shared cache).
- `src/savvy/voice_loop.py` wires injected `STT`, `TTS`, `Planner` and `RulesDecider`
  into `VoiceLoop`: partial transcript -> decider -> plan -> speak. Defaults are null
  backends, a raising backend rolls the session back and increments `errors`, and
  `BargeInMonitor` decides whether a partial transcript interrupts playback (`ignore`,
  `wait`, `barge`) from pure inputs. A barge-in only ever stops TTS playback.
- `src/savvy/voice_offline.py` runs the fully offline loop behind injectable adapters:
  wake word -> VAD -> streaming STT partials -> action -> TTS read-back, with an
  `idle`/`listening`/`thinking`/`speaking`/`interrupted` state machine, an injected
  `Clock`, p50 first-partial latency tracking, and barge-in that stops playback, drops
  queued utterances and calls the `cancel_action` hook. `EnergyVAD` is the stdlib VAD;
  `load_local_adapter` lazily imports on-device adapters only (`savvy.voice_local`),
  and the null adapters report a missing backend honestly instead of faking one.
- `src/savvy/voice_realtime.py` models duplex providers as data records (`openrouter`,
  `openai-realtime`, `gemini-live`, `localhost-moshi`) with API keys read from the
  environment by name only; `DuplexSession` is a protocol and `open_session` requires an
  injected transport. `FakeDuplexTransport` is test-only.
- `src/savvy/audio_win.py` captures 16 kHz mono PCM16 through WinMM on Windows with a
  `FakeCapture` for tests. `src/savvy/dictation.py` adds hold-to-talk or toggle
  dictation with guarded sinks: `DryRunSink` types nothing, `ClipboardSink` uses argv
  `clip`, `UiaTypeSink` refuses password-like fields. `src/savvy/code_dictation.py`
  adds spoken-code formatting, edit commands over a text buffer with undo/redo and a
  push-to-talk session with an injected clock and a first-partial latency budget; see
  [code-dictation.md](code-dictation.md).
- End-to-end wake-word and duplex wiring inside a product shell is still open
  ([ROADMAP](../ROADMAP.md)).

## MCP

**Server** (`rust/src/main.rs`, `rust/src/mcp_tools.rs`, `src/savvy/mcp_server.py`):
newline-delimited JSON-RPC 2.0 over stdin/stdout, no SDK or serde in Rust and stdlib-only
in Python (`savvy mcp`). Requests are parsed structurally (depth-capped), so methods, ids
and tool arguments are never read by substring.

- `initialize` returns protocol version `2024-11-05`, a `tools` capability and
  `serverInfo` (`name = "savvy"`).
- `tools/list` returns six tools, each with an input schema where arguments exist:
  `savvy_observe` (`scope`), `savvy_plan` (`intent`, `provider`), `savvy_act` (`action`,
  `approved`), `savvy_decide` (`question`, `options`), `savvy_stop`, `savvy_replay`
  (`workflow_id`).
- `tools/call` replies with a text content item. Every tool is dry-run: `savvy_observe`
  reports scope without capture, `savvy_plan` echoes a dry-run plan, `savvy_act` runs
  the gate classifier and never dispatches, `savvy_decide` runs the rules decider,
  `savvy_stop` reports no active task, `savvy_replay` executes zero steps.
- Unknown tools return a JSON-RPC error; unknown methods return `-32601`; malformed
  JSON does not crash the server. Request lines over `MCP_MAX_LINE` (1 MiB) are drained
  and rejected with `-32600` instead of being buffered whole.

**Client** (`src/savvy/mcp_client.py`): `McpClient` over a one-method `Transport`
(`send(line) -> str`). `StdioTransport` spawns a child process. Malformed JSON,
mismatched ids, JSON-RPC errors and tool errors raise `McpError`.

## Training, evaluation and receipts pipeline

| Piece | Path | Role |
|---|---|---|
| Grounding prompts | `src/savvy/grounding_prompts.py` | Native prompt builders and response parsers for model families (Qwen3-VL, Qwen2.5-VL, Fara, UI-TARS) |
| SFT rows | `src/savvy/sft_rows.py` | Pure helpers converting SFT rows to the exact eval prompt format and normalizing coordinates |
| Adapter refs | `src/savvy/adapter_ref.py` | Parse adapter volume paths and pick the latest checkpoint for evaluation receipts |
| Resume helpers | `src/savvy/resume.py` | Row counting, resume planning and torn-tail trimming for long dataset preparation |
| Grounding eval | `modal/screenspot_eval.py` | ScreenSpot and ScreenSpot-Pro evaluation on Modal L4/L40S with receipts under `modal/receipts/` |
| Grounder training | `modal/train_grounder.py` | Dataset preparation, matched-row builder and LoRA SFT job |
| EnvRisk harness | `modal/envrisk.py` | Scripted dry-run harness; real VM sandbox is a stub until an image exists |
| Auto-labelling | `scripts/autolabel_desktop.py` | UIA tree + screenshot -> click-grounding SFT rows; see [autolabel.md](autolabel.md) |
| Decider training | `scripts/train_decider.py`, `datasets/risk-v0/`, `notebooks/` | Weak-label risk classifier training; not production data |
| Offline re-scoring | `scripts/rescore_screenspot.py`, `sspro_bbox_check.py`, `bench_table.py`, `paper_stats.py` | Re-score saved rows, verify box convention, build tables and statistics |
| Catalogs | `catalogs/*.csv` | Licence-tagged datasets and decider base candidates |
| Reported results | `docs/benchmarks.md`, `paper/` | Every number with its source receipt and caveat |

The paper draft and its evidence files live under `paper/`. Results are recorded, not
asserted: each table row points at a receipt in `modal/receipts/` or `datasets/`.

## Build, test, CI and release

- **Python tests:** `PYTHONPATH=src python -m unittest discover -s tests`.
- **Rust tests:** `cargo test --manifest-path rust/Cargo.toml`; clippy runs in CI with
  `-D warnings`.
- **CI workflows:** `ci-fast.yml` (blocking pull-request gate: clippy, compile check,
  Rust tests, Python unittest on Ubuntu, licence audit, benchmark gate, version truth,
  license scan, diff secret scan, review guard), `ci-heavy.yml` (post-merge: Python on
  Ubuntu/Windows/macOS, TwinSight, counterfactual gate, release dry-run, P0 regression
  issue), `acceptance-linux.yml` (headless AT-SPI with Xvfb and a GTK fixture),
  `acceptance-macos.yml` (live AX against TextEdit) and `publish-pypi.yml` (build sdist +
  wheel, twine check, publish via PyPI trusted publishing).
- **Windows release build:** `scripts/build_release.ps1` produces the release binary,
  its `.sha256` and the `doctor` log under `dist/`.
- **SBOM and checksums:** `scripts/sbom.py` emits a CycloneDX 1.5 JSON SBOM and
  `SHA256SUMS` for built artifacts.
- **Packaging:** distribution name `dirgha-savvy`, import package and CLI `savvy`;
  see [packaging.md](packaging.md) and [RELEASE.md](../RELEASE.md).
- **Guide:** [testing.md](testing.md) covers commands, fixtures and acceptance
  evidence.

## Evidence map

| Invariant | Proof |
|---|---|
| Grammar accepts only shown element refs; lenient normalization | `rust/src/grammar.rs`, `tests/test_parity.py`, `rust/tests/parity.rs`, `tests/fixtures/parity.tsv`, `tests/test_planner.py` |
| Gate blocks credentials and confirms destructive/send/spend; mode allowlist; domain guard; 100+ red-team cases with 0 bypass | `rust/src/gate.rs`, `rust/tests/security.rs`, `tests/test_exec_terminal.py`, `tests/test_e2e_dryrun.py`, `tests/test_verify_layer.py`, `tests/test_adversarial_gate.py`, `tests/test_gate_hardening.py`, `tests/test_gate_redteam.py`, `tests/fixtures/gate_redteam.jsonl` |
| Decider judgments stay bounded; remote replies fail closed | `rust/src/decider.rs`, `tests/test_decider_remote.py`, `tests/test_calibration.py` |
| Session state is enum-only; side effects gated | `rust/src/session.rs`, `rust/tests/approval.rs`, `tests/test_e2e_dryrun.py`, `tests/test_voice_loop.py`, `tests/test_approval.py` |
| Receipts are chained, reject media/secrets, compile to replay, and verify across cores | `rust/src/receipts.rs`, `rust/src/sha256.rs`, `tests/test_receipt_schema.py`, `tests/test_receipts_nested.py`, `tests/test_receipts_crosscore.py`, `tests/fixtures/rust-receipt.jsonl` |
| Judge flags prompt injection and bot blocks deterministically and reaches receipts | `src/savvy/judge.py`, `tests/test_judge.py`, `tests/fixtures/injection-corpus.jsonl`, `schema/receipt.schema.json` |
| Receipt v1 tamper rejection offline; JCS and Ed25519 frozen vectors; anchors bind head | `tests/test_jcs.py`, `tests/test_ed25519.py`, `tests/test_receipt_v1.py`, `tests/test_anchor.py`, `tests/fixtures/{jcs,ed25519,receipt_v1}_vectors.json`, `schema/receipt-v1.schema.json` |
| Deterministic replay yields byte-identical hash chains across 50 golden traces | `tests/test_clock.py`, `tests/test_replay.py`, `tests/test_replay_golden.py`, `tests/golden/traces/` |
| Devices render normalized commands and execute nothing themselves | `rust/src/devices.rs`, `rust/src/executor.rs`, `tests/test_devices.py` |
| Planner streams lines and fails closed | `tests/test_planner.py`, `rust/src/providers.rs` |
| Actuator ladder order and denial paths | `tests/test_actuator.py`, `tests/test_e2e_dryrun.py` |
| Verifier fails closed on unverified points; cross-core parity | `rust/src/verify.rs`, `rust/tests/verify_crosscore.rs`, `tests/test_verify_layer.py`, `tests/test_gui_actor_verify.py` |
| Perception excludes own surface; fusion is deterministic | `rust/src/perception.rs`, `tests/test_locate.py`, `tests/test_screen_win.py` |
| Drivers never raise and never click on their own | `tests/test_uia.py`, `tests/test_drivers_ax.py`, `tests/test_drivers_atspi.py`, `tests/test_browser_dom.py`, `tests/test_browser_cdp.py`, `tests/test_browser_extension.py`, `tests/test_wda.py`, `tests/test_android.py` |
| A11y adapters normalize, look up, fail honest, stay bounded/observe-only; license scan clean | `tests/test_a11y_adapters.py`, `src/savvy/a11y_conformance.py`, `tests/test_license_scan.py`, `scripts/license_scan.py` |
| Voice backends are lazy and the loop fails closed | `tests/test_voice_backends.py`, `tests/test_voice_local.py`, `tests/test_voice_loop.py`, `tests/test_voice_offline.py`, `tests/test_voice_sherpa.py`, `tests/test_voice_realtime.py` |
| Memory is tenant-scoped and refuses sensitive text | `tests/test_memory.py` |
| Skills load strictly one at a time, leniently in bulk | `tests/test_skills.py`, `tests/test_skill_conformance.py` |
| Macros and app map persist and execute nothing | `tests/test_macros.py`, `tests/test_app_map.py` |
| Privacy redaction is ordered and idempotent | `tests/test_privacy.py` |
| Secrets stay behind vault handles and scoped typing | `tests/test_vault.py` |
| Env-risk labels come from observed effects | `tests/test_envrisk.py`, `tests/test_envrisk_runner.py` |
| Conformance requires baseline pass and broken-control failure | `tests/test_conformance.py` |
| Benchmark replay is deterministic and the regression gate fails closed | `tests/test_benchmark.py` |
| MCP server contract: initialize, list, call, dry-run only | `tests/integration/mcp_contract.py`, `rust/tests/mcp_tools.rs`, `rust/tests/cli_contract.rs` |
| MCP client raises on malformed or error replies | `tests/test_mcp_client.py`, `tests/test_mcp_cross.py` |
| Exec runs argv only, gated, sanitized, bounded | `tests/test_exec_cli.py`, `tests/test_exec_terminal.py` |
| Config is fail-closed and redacts secrets in repr | `tests/test_e2e_dryrun.py`, `tests/test_savvy.py` |
| Instant local commands and offline demos map deterministically | `rust/src/instant.rs`, `rust/src/demo.rs` |
| Browser device is gate-first and fail-closed | `tests/test_browser_device.py`, `tests/test_browser_cdp.py` |
| Phone executors are gate-first, dry-run by default and hash-only | `tests/test_phone_executors.py`, `tests/fixtures/phone/` |
| Browser device is gate-first and fail-closed | `tests/test_browser_device.py`, `tests/test_browser_cdp.py`, `tests/test_browser_executor.py` |
| Browser executor replays 20 tasks selector-free, stores hashed artifacts, is dry-run by default and reports timeouts honestly | `tests/test_browser_executor.py` |
| Approval tokens cannot be minted or replayed by the model | `tests/test_approval.py`, `rust/tests/approval.rs` |
