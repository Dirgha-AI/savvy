# Contributing to Savvy

Savvy is an open-source computer-use toolkit: an embeddable layer that perceives a screen,
DOM, accessibility tree or codebase, plans in bounded steps, checks every step with a policy
gate, acts through the most precise channel available, verifies the result and records a
receipt. It is a library and an MCP server, not an app.

The rule that shapes every contribution: **keep the gate fail-closed.** A new device or
channel needs a test and a receipt. Never put secrets or media into receipts. Open an issue
before large changes.

## 1. Ways to contribute

| You want to… | Start here |
|---|---|
| **Report a bug** | Open an issue with what you ran, what happened, what you expected, the platform, and the smallest input that reproduces it. If a receipt, log or trace shows it, attach it with secrets redacted. |
| **Improve docs** | `README.md`, `docs/` (start with `docs/architecture.md`) and the doc table in the README. Docs changes are real contributions. |
| **Write a driver for a platform** | Drivers sit behind injected transports: Windows UIA, macOS AX, Linux AT-SPI, Android ADB and iOS WDA are in-tree; browser DOM/CDP/extension paths exist. A new driver should be mock-tested and needs no real device to land. |
| **Contribute a dataset recipe** | `datasets/README.md`, the licence-tagged catalogs in `catalogs/`, and the evaluation helpers in `modal/`. Record the licence of every source. |
| **Add evaluations** | `docs/evaluation.md`, `docs/benchmarks.md`, the test guide in `docs/testing.md` and the harnesses under `modal/`. An eval is only useful with its receipt and its baseline. |
| **Harden the core** | Fuzz and property tests, cross-core parity, MCP contract, receipt schema. See `docs/architecture.md`, `docs/receipts.md` and `ROADMAP.md`. |

**What a good first issue looks like:** one bounded change, in one file area, with a clear
acceptance check. Examples: a documentation fix, one phone action mapping, a mock executor
for a device channel, an annotation-UI fix, or one missing negative test. If an issue needs
you to touch the gate, the session machine and three drivers at once, it is not a first
issue.

## 2. Development setup

Savvy has **two cores**, and they must agree:

- **Rust core** (`rust/`) — the fast path: grammar, gate, decider, session, approval,
  perception, devices, executor interface, receipts, and the `doctor | parse | bench |
  replay | mcp` CLI. Zero external dependencies by design.
- **Python SDK** (`src/savvy/`) — the reference SDK and spec: config, gate, grammar, session,
  receipts, privacy, memory, macros, skills, planner loop, actuator, verifier, drivers,
  voice loop and MCP client.

Prerequisites: Python 3.11 or newer (the core is stdlib-only) and a Rust toolchain with
Cargo for the Rust core. No GPU is needed for development or tests.

Install the Python package in editable mode from the repository root:

```bash
pip install -e .
```

**Build and test the Rust core:**

```bash
cargo build --release --manifest-path rust/Cargo.toml
cargo test --manifest-path rust/Cargo.toml
```

**Run the Python suite:**

```bash
PYTHONPATH=src python -m unittest discover -s tests
```

On PowerShell: `$env:PYTHONPATH = "src"; python -m unittest discover -s tests`.

**Run one focused test** while you work (swap in your test path):

```bash
PYTHONPATH=src python -m unittest tests.test_savvy -v
```

**Smoke-check the build:**

```bash
savvy doctor                          # or: python -m savvy.cli doctor
./rust/target/release/savvy doctor    # savvy.exe on Windows
./rust/target/release/savvy demo receipt
```

`docs/quickstart.md` has the commands and library snippets with sample output;
`docs/testing.md` covers the full test matrix, CI workflows and acceptance scripts.

### Live tests are opt-in

The test suite must **never spawn real OS automation by default**. Anything that touches the
real desktop, a real device or the network is opt-in: the live perception tests skip
themselves unless `SAVVY_LIVE=1` is set on Windows (see `tests/test_live_perception.py`).
CI deliberately does not set it. Set it only on your own machine, when you mean to drive it:

- live tests may move the mouse, read the screen or invoke a device;
- keep dry-run as the default everywhere else;
- clean up any windows or state your test creates.

## 3. Code style

- **Rust: zero dependencies.** `rust/Cargo.toml` has an empty `[dependencies]` section on
  purpose. A new crate needs a written justification in the PR: what it does, why the
  standard library cannot, its licence, and its supply-chain and size cost.
- **Python: stdlib-only in the core.** Optional dependencies go behind lazy imports and
  extras (`dirgha-savvy[voice-local]`, `dirgha-savvy[voice-sherpa]`,
  `dirgha-savvy[voice-mic]`, `dirgha-savvy[voice-phonon]`, `dirgha-savvy[realtime]`,
  `dirgha-savvy[ui]`), never in core `dependencies`. Importing Savvy must not import heavy
  runtimes or start a microphone, capture the screen or open a network client.
- **Fail-closed defaults.** Dry-run is the default; an unknown mode is denied, not defaulted;
  a live side effect runs only when the gate returns literal `True`. The model proposes, the
  gate disposes. If you change anything on the gate, mode or actuation path, test the refusal
  path first.
- **No secrets or media in receipts.** Receipts carry decisions and hashes, not raw action
  text, screenshots, audio or credentials. The boundary rejects forbidden payload keys
  rather than redacting them afterwards.
- **Deterministic tests.** Fixed seeds, no wall-clock dependence, no ordering assumptions.
  A flaky test is a bug in the test.
- **No network in tests.** Use fakes and injected transports (the planner tests use a fake
  transport; the browser driver takes an injected transport). Tests must pass offline.
- **Keep both cores in step.** Grammar, gate, decider rules, approval, devices, verifier and
  receipts exist in both cores; update both sides and the shared fixtures together.

## 4. Test expectations

- **Every new module ships unit tests** — positive and negative. Savvy's failure modes are
  silent (wrong click, unverified step, policy bypass), so prove the failure is caught,
  refused or receipted.
- **Cross-core changes add parity fixtures.** If you change grammar, gate, receipts,
  approval or verification, add a case that runs the same input through Rust and Python and
  asserts identical behaviour (fixtures live in `tests/fixtures/`).
- **Security-sensitive changes cite the invariant.** Reference the invariant you preserve in
  `SECURITY.md` in your PR description and your tests.
- **Keep tests hermetic:** temp directories, mock executors, no real devices, no live keys,
  no downloaded weights. See `docs/testing.md` for where to add tests by change type.

## 5. Commits and pull requests

**Local commits are fine.** Committing in your own checkout or branch is encouraged.

**Push and publish only with the maintainer's explicit, per-instance permission.** Do not
`git push` to any remote, open a PR, create a release, or make anything public unless the
maintainer said so for that specific change. Prepare the branch, then stop and ask.

**PR checklist** (paste it into the description):

- [ ] Focused tests pass locally; new modules have unit tests.
- [ ] Live-device claims require real-host opt-in runs and evidence; headless CI cannot satisfy them.
- [ ] Docs updated (`README.md`, `docs/quickstart.md`, or the relevant guide) if behaviour
      changed.
- [ ] No secrets, keys, tokens, personal data or media in code, tests, fixtures or receipts.
- [ ] Licences recorded for every dataset, model or weight added (see `catalogs/`).
- [ ] Receipts attached for GPU runs (see `modal/`).
- [ ] New Rust crate justified in writing, if any.
- [ ] Fail-closed behaviour tested if the change touches gate, mode or actuation.
- [ ] No competitor product names in docs, comments, release notes or public text.

## 6. Licence and security

**Licence:** Savvy is Apache-2.0 (`pyproject.toml`, `rust/Cargo.toml`). Third-party model and
dataset licences are tracked in the catalogs.

**Contributor terms:** contributions are accepted under the same licence (inbound =
outbound); no separate CLA is required. If you bring third-party code, keep its licence and
notices, and say so in the PR.

**Security issues:** read `SECURITY.md`, then report privately through the repository's
Security tab ("Report a vulnerability"). **Never open a public issue** for a suspected
vulnerability. Include the release or commit, the platform, reproduction steps or a minimal
proof of concept, the impact you believe it has, and any redacted receipt or log.
