# Security policy

Savvy is a local-first computer-use toolkit: it perceives a screen, plans in
bounded steps, acts through the most precise available channel, verifies, and
records a receipt. It can drive real devices and desktops, so its security
posture matters before it is embedded anywhere.

This document covers the Savvy core in this repository (Python core, Rust CLI
and MCP server, device plugs). It describes the current posture honestly,
including what Savvy does not protect against.

## Supported versions

Savvy keeps one release line at a time. Security fixes are made on the latest
release only; older releases are not patched.

| Release | Supported |
|---|---|
| Latest release | Yes — security fixes land here |
| Older releases | No — upgrade to the latest release |

Please report issues against the latest release (or the current `main`), and
say which release or commit you tested.

Evidence: `pyproject.toml` and `rust/Cargo.toml` (release identity), `RELEASE.md` (only doctor-verified artifacts are promoted).

## Threat model

Savvy assumes the local operator is trusted and everything a model consumes is
not.

**Assets:** the user's phone and desktop, the screen and audio context captured
from them, credentials used for API/MCP actuation, and the receipt log.

**Trusted:** the local operator, the CLI invocation, and the configuration the
operator supplies.

**Untrusted:**

- **The model.** Planner, grounder and decider output can be wrong, stale, or
  manipulated; it is a proposal, never an authorization.
- **Screen and tool content.** Web pages, DOM, accessibility trees, terminal
  output, documents and tool results can carry prompt injection aimed at the
  model.
- **MCP servers.** Both the servers Savvy calls and the requests sent to its own
  stdio server are untrusted input.
- **Conformance task directories and datasets.** They can contain arbitrary
  code and data.

**Out of scope:** an attacker who already has the user's OS privileges (they can
read configuration, receipts and the environment directly), a compromised OS,
kernel, `adb` binary or model runtime, and physical device access. Network
services are optional: the core performs no network I/O on import, and remote
providers or realtime adapters are plugs the operator chooses to enable.

Evidence: [`docs/architecture.md`](docs/architecture.md) (trust boundaries; realtime adapters are optional), `src/savvy/config.py` (no network or media I/O at import), `src/savvy/mcp_client.py` (fail-closed response parsing).

## Security design invariants

These are properties of the code, not aspirations. Each is enforced somewhere
you can read.

1. **Credentials never reach the model.** Model-facing calls exchange text and
   tool results. Plans and prompts carry secret handles such as
   `{{secret:name}}`, never values; a pluggable vault (`savvy.vault`) resolves
   them only at the actuator boundary, after the gate, mode and verifier allow
   the step, and only when the current domain/app/target and action match the
   secret's declared scope. An unknown or malformed handle, a missing vault or
   a scope mismatch blocks the step and writes a receipt without the value.
   API/MCP actuation that needs a credential goes through the governed gateway,
   which holds it. Configuration never represents the key in `repr`, and the
   CLI prints a redacted configuration.
2. **The policy gate sits below the model and fails closed.** The model
   proposes; the gate disposes. Every action kind is classified exhaustively as
   read/write/spend/destructive; unknown kinds, malformed action fields and
   unparseable JSON actions fail closed with a named `fail-closed:` reason.
   Text is normalized (NFKC, invisible format characters stripped, common
   homoglyphs folded) before hard rules run. Hard rules block destructive shell
   commands and APIs, command substitution/injection, path traversal, secret
   values, secret-file access/exfiltration and credential text before typing.
   Browser/network targets pass a domain guard that blocks IP literals
   (including decimal/hex/octal forms), unsafe schemes, userinfo, non-ASCII and
   percent-encoded hosts, internal names, and deny-listed or non-allowlisted
   domains. A live side effect runs only when the gate returns literal `True`.
   An unknown mode is denied, not defaulted. The gate is application-level
   policy, not a sandbox; callers re-check redirects and keep OS/network
   isolation in the deployment.
3. **Dry-run is the default.** `mode` defaults to `dry-run`, nothing is
   dispatched in that mode, and the MCP stdio surface executes nothing at all:
   every `tools/call` reply is a dry-run answer.
4. **Destructive, send and spend surfaces need approval.** Those actions return
   `needs_approval` unless the caller passes explicit approval, and approval is
   an argument to the actuation call, never something the model output grants
   itself. Write-class actions are risk-classified and allowed only in modes
   that permit them, and pointer actions (click/press/tap) are verified against
   the grounded element before dispatch.
5. **Receipts are hash-chained and media/secret-free.** Receipts are
   append-only JSONL with sequence numbers, previous-hash chaining and
   canonical hashing. Screenshot, audio, password, secret, API key, token and
   credential payloads are rejected at the boundary rather than redacted
   afterwards. When a vault or secret iterable is bound to `ReceiptLog`
   (`bind_secrets`), payload values containing a known secret are rejected too,
   without echoing the value in the error. Receipts carry decisions and hashes,
   not raw action text; `Actuator` outcomes keep masked commands, scrub
   executor error messages, and hash only the masked command.
6. **Identifiers and known secrets are redacted before text reaches a model, a
   log, a receipt or metadata.** E-mail, card, phone, Aadhaar, PAN, OTP and
   secret assignments are replaced with `[LABEL]` placeholders, and known vault
   values are replaced with `[SECRET]` by `redact`, `redact_for_model`,
   `redact_for_receipt` and `redact_payload`. Planner prompts scrub secret
   values while preserving `{{secret:name}}` handles; `Observation.metadata()`
   and `summary()` redact screenshot metadata and element names. Redaction is
   idempotent, so it is safe to apply at every boundary.
7. **MCP stdio input is bounded.** One request line is capped (`MCP_MAX_LINE`);
   an over-long line is drained and rejected with a JSON-RPC error, never
   buffered whole, so hostile input cannot exhaust memory.
8. **Device commands quote or validate interpolated values.** Text interpolated
   into `adb shell` is POSIX single-quoted (embedded quotes become the `'\''`
   idiom, NUL bytes are dropped); launch targets must be bare package ids or
   they degrade to quoted literal text; keyevent arguments are quoted unless
   they are alphanumeric or underscore. The executor bounds every device command with a
   timeout and kills the child on expiry.
9. **No implicit media runtime.** The core has no runtime dependencies. Voice,
   realtime and UI backends are optional extras imported lazily inside the
   methods that need them; importing Savvy starts no microphone, camera or
   network client.
10. **Untrusted page and tool text is scanned for injection and bot-block
    signals.** `src/savvy/judge.py` runs deterministic, offline rules over
    observation, OCR, accessibility and tool-output text and emits
    `prompt_injection_detected`, `bot_block_or_captcha_detected`, fixed
    `reasons`, `confidence` and a bounded redacted excerpt. The flags land on
    `Observation`, `ActOutcome`, `Savvy.status()` and `judge`/`observe`/
    `actuation` receipts. An optional model hook receives only bounded redacted
    text, cannot clear a deterministic flag, and failures are ignored. The
    judge is a signal layer, not a gate or sandbox: callers decide whether to
    pause, ask a human or refuse.

Evidence: [`docs/architecture.md`](docs/architecture.md) (gate custody and trust boundaries), [`docs/gate.md`](docs/gate.md) (risk classes, domain guard, red-team corpus), `src/savvy/config.py`, `src/savvy/gate.py`, `src/savvy/judge.py`, `src/savvy/session.py`, `src/savvy/approval.py`, `src/savvy/actuator.py`, `src/savvy/observe.py`, `src/savvy/receipts.py`, `src/savvy/privacy.py`, `src/savvy/vault.py`, `src/savvy/planner.py`, `rust/src/gate.rs`, `rust/src/receipts.rs`, `rust/src/approval.rs`, `rust/src/devices.rs`, `rust/src/executor.rs`, `rust/src/main.rs`, `rust/src/mcp_tools.rs`, `rust/tests/security.rs`, `tests/integration/mcp_contract.py`, `tests/test_privacy.py`, `tests/test_vault.py`, `tests/test_gate_hardening.py`, `tests/test_gate_redteam.py`, `tests/fixtures/gate_redteam.jsonl`, `tests/test_judge.py`, `tests/fixtures/injection-corpus.jsonl`, `pyproject.toml`.

## Known limitations

- **Pixel actuation is inherently risky.** Clicking by coordinate can hit the
  wrong target, and verification is best-effort geometry against the grounded
  element, not a guarantee that the intended effect occurred. Prefer DOM,
  accessibility or scripted channels, and keep a human in the loop for
  consequential actions.
- **Sandboxing is the deployment's job.** Savvy is a library, not a sandbox.
  The domain guard is lexical policy over action text/targets: it does not
  resolve DNS, follow redirects or enforce egress, so callers must re-check
  redirect targets and keep OS/network isolation in the deployment. In
  particular, conformance runs task-directory code with most of the parent
  environment inherited. If you need that to be a boundary, put an OS sandbox
  around it; without one it is not a security boundary.
- **The executor timeout does not join pipe readers.** On expiry the child is
  killed and reaped, but the reader threads are dropped instead of joined, so a
  surviving grandchild could hold the pipes open. The timeout bounds Savvy's
  wait, not the lifetime of everything the child spawned.
- **Weak-label datasets are research artifacts, not security controls.** The
  risk datasets are training/eval material with weak labels, and the rules
  decider is a heuristic. Neither is a boundary; the gate and the approval path
  are.
- **The raw `Shell` device action is an escape hatch.** Its command string is
  owned by the calling capability layer, so embedders must gate it themselves.
- **Receipts are tamper-evident, not tamper-proof.** The hash chain detects
  edits and gaps, but it is not signed or authenticated. The Python payload
  filter walks nested keys up to bounded depth and node counts and the Rust
  filter scans serialized lowercase payload text, so a forbidden key beyond the
  caps or a secret stored under an innocent key name can pass unless a vault or
  secret iterable is bound to `ReceiptLog` for value-level rejection; values are
  not encrypted. Verify chains before trusting them, keep them append-only, and
  do not store sensitive values in receipts at all.
- **The encrypted file vault is stdlib at-rest protection, not a hardware
  keychain.** `EncryptedFileVault` derives keys with PBKDF2-SHA256 and encrypts
  and authenticates entries with HMAC-SHA256 primitives, which keeps plaintext
  out of the file and rejects wrong passphrases or tampering. It does not
  protect against an attacker who has the passphrase or OS-level access while
  the vault is unlocked, and the construction has not been independently
  audited; use an OS keychain or governed gateway for high-value credentials.
- **Secret redaction depends on knowing the value.** Pattern redaction catches
  credential assignments and identifiers, but scrubbing a literal secret from
  free text requires the vault to expose `values()` (or the caller to pass the
  values); a third-party vault that does not expose values still gets
  placeholder indirection and scoped resolution, not literal-value scrubbing.
- **The judge is a heuristic signal, not a security boundary.** Pattern rules
  can miss obfuscated injections and can flag benign pages that legitimately
  discuss captchas, credentials or hidden CSS. A flagged page is not blocked
  automatically and a clean scan is not proof of safety; keep the gate,
  approval and domain controls in front of actuation, and treat the redacted
  excerpt as bounded evidence, not a full page capture.

Evidence: `src/savvy/actuator.py`, `src/savvy/click_verify.py`, `src/savvy/approval.py`, `src/savvy/receipts.py`, `src/savvy/vault.py`, `src/savvy/privacy.py`, `src/savvy/conformance.py`, `rust/src/executor.rs` (`run_with_timeout`), `datasets/README.md`, `src/savvy/decider.py`, `rust/src/devices.rs` (`PhoneAction::Shell`).

## Reporting a vulnerability

Please report privately. **Do not open a public issue** for a suspected
vulnerability.

Use GitHub Security Advisories on this repository: open the repository's
Security tab and choose "Report a vulnerability". That starts a private
advisory visible only to the maintainers.

Include what you can:

- the affected release or commit, and the platform;
- steps to reproduce, or a minimal proof of concept;
- the impact you believe it has;
- any receipt, log or trace that shows the behaviour (redact secrets first);
- whether you want credit, and under what name.

What to expect: we acknowledge the report, triage it, work on a fix, and
publish an advisory with the fix; reporters who want credit are credited. We do
not promise response-time SLA numbers, and we ask that you give us a reasonable
window to fix the issue before disclosing it publicly.

Evidence: process section, no code claim; release handling follows `RELEASE.md`.

## Safe defaults checklist for embedders

- **Sandbox first.** Run Savvy in the least-privileged OS sandbox or VM that
  can still do the task, and treat conformance task directories and datasets as
  untrusted code.
- **Keep dry-run until you mean it.** Stay in `dry-run` until you have
  configured an executor and deliberately chosen a live mode; remember that
  live actuation fails closed without an executor.
- **Exclude sensitive apps from capture.** Set `exclude_apps` (or
  `SAVVY_EXCLUDE_APPS`), exclude your own overlay and password managers from
  captured regions, and keep redaction on before frames or transcripts leave
  the device.
- **Keep approvals out-of-band.** A human approves destructive, send and spend
  actions through a channel the model cannot write to; never let model output
  set `approved=True` for itself.
- **Keep credentials in the gateway or a scoped vault.** Give the model no API
  keys; let the governed gateway inject credentials for API calls and put
  typed form secrets behind a `SecretVault` with the narrowest domain/app/target
  scope, passing the current scope to `Actuator.act`.
- **Pin MCP servers you trust.** Every MCP server you connect is code you are
  choosing to run; review it, pin it, and treat its responses as untrusted
  content.
- **Verify receipts offline.** Run the receipt verifier (the Rust `replay`
  command or `savvy.receipts.verify`) before trusting a run, keep receipts
  append-only, and remember that a valid chain proves integrity, not
  authenticity.
- **Treat model output as a proposal.** The gate, the mode check, the verifier
  and the approval step are the controls; the planner is not.
- **Read judge flags before acting on a page.** Check
  `prompt_injection_detected` and `bot_block_or_captcha_detected` on the
  observation or receipt and pause for a human when either is set; do not treat
  a clean scan as authorization.

Evidence: `src/savvy/config.py`, `src/savvy/actuator.py`, `src/savvy/judge.py`, `src/savvy/perception.py`, `src/savvy/privacy.py`, `src/savvy/receipts.py`, `src/savvy/mcp_client.py`, `src/savvy/conformance.py`, `rust/src/main.rs`, `rust/src/executor.rs`, [`docs/architecture.md`](docs/architecture.md).
