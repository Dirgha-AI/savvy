# Testing

Savvy tests are hermetic by default: no network, no real screen, no microphone, no device
and no downloaded model. Real-OS automation is always opt-in and lives in separate
acceptance scripts.

## Commands

Run from the repository root.

**Python suite** (stdlib `unittest`, Python 3.11+):

```bash
PYTHONPATH=src python -m unittest discover -s tests
```

PowerShell:

```powershell
$env:PYTHONPATH = "src"; python -m unittest discover -s tests
```

One module or one test while you work:

```bash
PYTHONPATH=src python -m unittest tests.test_savvy -v
PYTHONPATH=src python -m unittest tests.test_parity -v
```

Gate hardening and the red-team corpus:

```bash
PYTHONPATH=src python3 tests/test_gate_hardening.py
PYTHONPATH=src python3 tests/test_gate_redteam.py
PYTHONPATH=src python3 tests/test_adversarial_gate.py
PYTHONPATH=src python3 tests/test_gate_embodied.py
```

**Rust suite:**

```bash
cargo test --manifest-path rust/Cargo.toml
```

**Rust lint (as in CI):**

```bash
cargo clippy --manifest-path rust/Cargo.toml -- -D warnings
```

**Benchmark regression gate** (the same command CI runs; exits non-zero on a score drop
or a task regression):

```bash
PYTHONPATH=src python -m savvy.benchmark tests/fixtures/bench/pack-50.jsonl \
    --baseline tests/fixtures/bench/baseline.json
```

See [benchmark-harness.md](benchmark-harness.md) for the pack format and scoring rules.

**Contract tests against the release binary:** `tests/integration/mcp_contract.py` and
`tests/test_mcp_cross.py` spawn the release binary and skip themselves if it is absent.
Build it first, or point `SAVVY_BIN` at an existing binary (`tests/test_mcp_cross.py`
defaults to `savvy.exe`, so on Linux and macOS set `SAVVY_BIN`):

```bash
cargo build --release --manifest-path rust/Cargo.toml
PYTHONPATH=src python -m unittest tests.integration.mcp_contract
PYTHONPATH=src python -m unittest tests.test_mcp_cross
```

`rust/tests/perf.rs` asserts timing budgets and can fail on a loaded machine; rerun it
alone before treating a failure as a regression.

## Rules for tests

- **No real OS automation by default.** Tests must not click, type, capture the screen,
  open a microphone or touch a real device. Use fake transports, fake capture sources,
  scripted runners and temp directories.
- **Live perception is opt-in.** `tests/test_live_perception.py` skips itself unless
  `SAVVY_LIVE=1` is set on Windows. The ordinary hermetic CI jobs never set it. Set it
  only on your own machine or a disposable acceptance runner when you mean to read the
  real screen, and clean up any state you create.
- **No network.** Never construct real HTTP/SSE/WebSocket transports in unit tests; use
  `FakeTransport`, `FakeAxTransport`, `FakeAtspiTransport`, `FakeDuplexTransport`, or a
  loopback fake server. Browser tests use fakes; the optional CDP/extension tests use
  local loopback or a headless smoke only where marked.
- **No heavy imports.** Importing `savvy` or `savvy.plugs` must not pull in optional
  runtimes. Tests assert laziness with `sys.modules`. Simulate a missing dependency with
  `unittest.mock.patch.dict(sys.modules, {name: None})` instead of assuming it is
  uninstalled.
- **Deterministic.** Fixed inputs, no wall-clock assumptions, no ordering between tests.
  A flaky test is a bug in the test.
- **Assert the refusal path first.** For safety-relevant changes, test what is blocked,
  denied, rolled back or rejected, not only the happy path.

## Where to add tests

| Change | Tests to add or update |
|---|---|
| Plug registry, new plug kind | `tests/test_plugs.py` (slug validation, duplicate, `replace`, entry points, laziness); protocol-specific test with a fake |
| Gate rule, risk class, mode allowlist, credential detection | `tests/test_adversarial_gate.py`, `tests/test_exec_terminal.py`, `tests/test_e2e_dryrun.py`, `tests/test_gate_embodied.py` (shared fixture `tests/fixtures/gate_embodied.tsv` read by `rust/tests/gate_embodied.rs`); mirror in `rust/src/gate.rs` and `rust/tests/security.rs` / `fuzz.rs` when core parity applies |
| Judge injection/bot-block signals or corpus cases | `tests/test_judge.py`, `tests/fixtures/injection-corpus.jsonl`, `tests/test_api.py`, `tests/test_actuator.py`, `tests/test_observe.py`; keep the adversarial detection rate >=90% and benign false positives low |
| Grammar verb, alias or normalization | `tests/fixtures/parity.tsv` (consumed by `tests/test_parity.py` and `rust/tests/parity.rs`), `tests/test_planner.py`, inline tests in `rust/src/grammar.rs` |
| Receipt fields, payload filter, hashing, schema | `tests/test_savvy.py` (`ReceiptTests`), `tests/test_receipts_nested.py`, `tests/test_receipt_schema.py`, `tests/test_receipts_crosscore.py` (pinned Rust fixture in `tests/fixtures/rust-receipt.jsonl`), `schema/receipt.schema.json`, `rust/src/receipts.rs`; regenerate the fixture with the ignored Rust `write_fixture` test if hashing changes |
| Receipt v1 (JCS, Ed25519, anchors) | `tests/test_jcs.py`, `tests/test_ed25519.py`, `tests/test_receipt_v1.py`, `tests/test_anchor.py`, `tests/fixtures/{jcs,ed25519,receipt_v1}_vectors.json`, `schema/receipt-v1.schema.json` |
| Replay determinism / golden traces | `tests/test_clock.py`, `tests/test_replay.py`, `tests/test_replay_golden.py`, `tests/golden/traces/`; run `PYTHONPATH=src python -m savvy.golden` (`--update` only explicitly after review) |
| MCP server tool, schema or dispatch | `tests/integration/mcp_contract.py`, `tests/test_mcp_server.py`, `rust/tests/mcp_tools.rs`, `rust/tests/cli_contract.rs`, and the Python client tests `tests/test_mcp_client.py` / `tests/test_mcp_cross.py` |
| MCP client behavior | `tests/test_mcp_client.py` with a `FakeTransport` (malformed JSON, mismatched id, error reply, tool error) |
| Planner or transport | `tests/test_planner.py` with a fake streaming transport; no real endpoint |
| Actuator, approval or replay | `tests/test_actuator.py`, `tests/test_approval.py`, `tests/test_replay.py`, `tests/test_e2e_dryrun.py`; Rust counterparts in `rust/tests/approval.rs` and `rust/src/executor.rs` |
| Verifier | `tests/test_verify_layer.py`, `tests/test_gui_actor_verify.py`; cross-core parity in `rust/tests/verify_crosscore.rs` |
| Drivers | `tests/test_drivers_ax.py`, `tests/test_drivers_atspi.py`, `tests/test_uia.py`, `tests/test_wda.py`, `tests/test_android.py`, `tests/test_screen_win.py`; fakes only |
| A11y adapters, conformance and license scan | `tests/test_a11y_adapters.py` (shared conformance suite over `tests/fixtures/a11y/`), `tests/test_license_scan.py`, `scripts/license_scan.py`; fake JSON/text transports only |
| Browser paths | `tests/test_browser_dom.py`, `tests/test_browser_device.py`, `tests/test_browser_cdp.py`, `tests/test_browser_blood.py`, `tests/test_browser_extension.py`, `tests/test_browser_executor.py` |
| NOCA controller plugs, transport or trace import | `tests/test_noca_transport.py`, `tests/test_noca_controllers.py`, `tests/test_noca_trace.py`, `tests/test_noca_plugs.py`; loopback fake service in `tests/fixtures/noca/` (see [noca-integration.md](noca-integration.md)) |
| Voice loop, barge-in, local backends | `tests/test_voice_loop.py`, `tests/test_voice_offline.py`, `tests/test_voice_backends.py`, `tests/test_voice_local.py`, `tests/test_voice_sherpa.py`, `tests/test_voice_realtime.py`, `tests/test_audio_win.py`, `tests/test_dictation.py`, `tests/test_code_dictation.py` |
| Privacy, memory, skills, macros, app map | `tests/test_privacy.py`, `tests/test_memory.py`, `tests/test_skills.py`, `tests/test_skill_conformance.py`, `tests/test_macros.py`, `tests/test_app_map.py` |
| Conformance, policy manifest, EnvRisk | `tests/test_conformance.py`, `tests/test_policy_manifest.py`, `tests/test_envrisk.py`, `tests/test_envrisk_runner.py` |
| Benchmark harness, task packs, fixture executors, regression gate | `tests/test_benchmark.py`; pack and baseline in `tests/fixtures/bench/` |
| CLI, onboarding, release scripts | `tests/test_cli_onboarding.py`, `tests/test_run_demo.py`, `tests/test_sbom.py`, `rust/tests/cli_contract.rs` |

## CI workflows

| Workflow | Runs |
|---|---|
| `.github/workflows/ci-fast.yml` | Blocking pull-request gate: `cargo clippy -D warnings`, Python compile check, `cargo test --locked`, Python unittest on Ubuntu, licence audit, benchmark regression gate, version truth, `scripts/license_scan.py`, the diff secret scan and the review guard |
| `.github/workflows/ci-heavy.yml` | Post-merge heavy suite on `main`, nightly and dispatch: Python unittest on Ubuntu/Windows/macOS, TwinSight 3.11/3.12, the counterfactual gate, the release dry-run artifact and the P0 post-merge regression issue |
| `.github/workflows/acceptance-linux.yml` | Headless Linux AT-SPI acceptance with Xvfb, D-Bus and a GTK fixture; uploads the dump and smoke log as the `atspi-live-dump` artifact |
| `.github/workflows/acceptance-macos.yml` | Live macOS AX acceptance against TextEdit on the Intel runner pool (`macos-15-intel`); uploads the dump and smoke log as the `ax-live-dump` artifact |
| `.github/workflows/acceptance-windows.yml` | Live Windows UIA acceptance against a WinForms fixture (observe + real SendInput click) and a real Chrome page worked through the CDP transport + `DomDriver`; uploads both dumps and smoke logs as the `windows-live-dump` artifact |
| `.github/workflows/acceptance-cdp.yml` | Linux real-Chromium CDP acceptance: launch and attach, navigate, fill, real `Backspace` key event, click and DOM readback; runs the receipted live browser command and uploads `cdp-live-evidence` |
| `.github/workflows/publish-pypi.yml` | Build sdist + wheel, `twine check`, and publish to PyPI through trusted publishing on a GitHub release |

## Test matrix

| Platform | Live acceptance (real OS work) | Real work covered | Synthetic / hermetic coverage |
|---|---|---|---|
| Linux | `acceptance-linux.yml`: Xvfb + D-Bus + AT-SPI bus + `scripts/gtk_fixture.py` (real GTK window); `scripts/linux_atspi_acceptance.sh` -> `scripts/atspi_smoke.py --live` -> `savvy.drivers.atspi` | Live AT-SPI perception of a real desktop app: root tree, roles, names, bounds and states of a label, text entry, button and check box | `tests/test_drivers_atspi.py`, `tests/test_atspi_smoke.py`, `tests/test_gtk_fixture.py`, `tests/fixtures/a11y/atspi.json` (injected D-Bus payloads, no display) |
| Linux browser | `acceptance-cdp.yml`: preinstalled headless Chrome, `CdpTransport` + `DomDriver` against a loopback fixture, then `savvy live-browser --live` | Real WebSocket attach, navigation verification, DOM snapshot, fill, `Backspace` keypress, mouse click and state readback; receipt verification and owned-profile cleanup | `tests/test_browser_cdp.py`, `tests/test_browser_dom.py`, `tests/test_live_browser.py` (loopback fake by default; real browser opt-in) |
| macOS | `acceptance-macos.yml`: TextEdit fixture + System Events (JXA) walk; `scripts/macos_ax_acceptance.sh` -> `scripts/ax_smoke.py --live --app TextEdit` -> `savvy.drivers.ax` | Live AX perception of a real macOS app: app/window, fixture text, element count and parsed AX snapshot | `tests/test_drivers_ax.py`, `tests/test_ax_smoke.py`, `tests/fixtures/a11y/ax.json` (fake AX transports, no Accessibility grant) |
| Windows | `acceptance-windows.yml`: WinForms fixture + live UI Automation walk (observe, then click "Press Me" through `WindowsSendInput` and read the changed label); Chrome fixture page through `CdpTransport` + `DomDriver` (snapshot -> fill -> click) | Live UIA perception and a real SendInput click with UIA re-read on a Windows desktop; real Chrome page working through the DOM driver | `tests/test_uia.py`, `tests/test_windows_acceptance.py`, `tests/test_browser_cdp.py`, `tests/test_browser_dom.py`, `tests/test_screen_win.py`, `tests/fixtures/a11y/uia.json` (injected dumps, fake CDP servers) |
| All platforms | — | — | `tests/` unittest suite (unittest on Ubuntu in `ci-fast`; Ubuntu/Windows/macOS in `ci-heavy`), benchmark regression gate, gate/red-team corpora, golden traces, licence and SBOM checks |

**Real vs synthetic:** tests under `tests/` are hermetic by default; the two real-browser smoke classes skip unless explicitly enabled with `SAVVY_LIVE=1` and an installed Chrome/Chromium. Only the dedicated `acceptance-*.yml` workflows and their `scripts/*_acceptance.*` or live-browser drivers touch a real OS, on disposable GitHub-hosted runners. The fixture windows and pages are synthetic inputs to the live drivers; the perception, parsing, keypress/clicking and verification paths are the shipping code.

## Acceptance scripts and evidence

Acceptance scripts perform real OS automation on a disposable runner or a host you control.
They are not part of the default test suite.

**Linux AT-SPI** (`scripts/linux_atspi_acceptance.sh [out-dir]`):

- Requires Xvfb, `dbus-run-session`, `at-spi2-core`, `python3-gi` and `gir1.2-gtk-3.0`.
- Starts an Xvfb display, the AT-SPI bus and `scripts/gtk_fixture.py`, runs
  `scripts/atspi_smoke.py --live --save <out>/dump.json`, then verifies the raw dump through
  `savvy.drivers.atspi`.
- Writes `dump.json` and `smoke.txt` to the out directory (default
  `/tmp/savvy-atspi-acceptance`). The CI job uploads that directory as the
  `atspi-live-dump` artifact.

**macOS AX** (`scripts/macos_ax_acceptance.sh [out-dir]`):

- Requires macOS, `python3`, `osascript` and Accessibility permission for the invoking
  process. Run it only on a throwaway runner or Mac: its cleanup quits TextEdit without
  saving.
- Creates a deterministic TextEdit document, runs `scripts/ax_smoke.py --live --app TextEdit
  --save <out>/ax-dump.json`, then verifies the dump through `savvy.drivers.ax`.
- Writes `ax-dump.json` and `smoke.txt` to the out directory (default
  `/tmp/savvy-ax-acceptance`). The CI job uploads it as the `ax-live-dump` artifact.

**Windows UIA** (`scripts/windows_uia_acceptance.py [--out DIR] [--no-click] [--timeout N] [--depth N] [--seconds N]`):

- Requires Windows with an interactive desktop, `powershell.exe` (`System.Windows.Automation`)
  and `python`. Run it only on a throwaway runner: it moves the real cursor over the TopMost fixture window.
- Starts `scripts/windows_uia_fixture.ps1` (a WinForms window with deterministic labels),
  polls the live UIA tree through `savvy.drivers.uia.dump_text`, verifies the controls wholly
  inside the fixture window's bounds via `parse_dump`/`find`, then clicks "Press Me" through
  `savvy.os_input_win.WindowsSendInput` and waits for the "Button clicked" label.
  `--no-click` stops after observation.
- Writes `uia-dump.json`, `smoke.txt` and (when clicked) `uia-after-click.json` to the out dir.
  Offline smoke (any OS): `python scripts/uia_smoke.py --dump-file uia-dump.json`.

**Windows browser** (`scripts/windows_browser_acceptance.py [--out DIR] [--chrome PATH]
[--headed] [--timeout 20]`):

- Requires Chrome/Chromium (`SAVVY_CHROMIUM`, `--chrome`, or a standard install path).
- Serves a deterministic loopback fixture page, launches Chrome with remote debugging, then uses
  `CdpTransport` + `DomDriver` to snapshot, fill "Savvy name" with `ada`, click and verify `clicked:ada`.
- Writes `dom-snapshot.json` (after the click wait) and `smoke.txt` to the out directory.

**Real Chromium CDP** (`tests.test_browser_cdp.RealChromiumTransportTests`):

- Opt in locally with `SAVVY_LIVE=1` and Chrome/Chromium installed. Run
  `PYTHONPATH=src python -m unittest tests.test_browser_cdp.RealChromiumTransportTests -v`.
  The test covers navigation, fill, `Backspace`, click and DOM readback through the actual
  stdlib WebSocket transport; the default test run still uses loopback fakes only.
- `acceptance-cdp.yml` runs the same test on Linux, then
  `python -m savvy.live_browser --live --out "$RUNNER_TEMP/cdp-browser"` to exercise the
  receipted launch/perceive/fill/press/click/cleanup path. It uploads `cdp-live-evidence`
  (`report.json` + `receipts.jsonl`). See [live-browser.md](live-browser.md) for details.

**Evidence locations:**

- Acceptance dumps, smoke logs and browser receipts live in the workflow run artifacts (`atspi-live-dump`,
  `ax-live-dump`, `windows-live-dump`, `cdp-live-evidence`), not in the repository.
- Model and evaluation receipts live in `modal/receipts/`; reported numbers with sources
  and caveats live in [benchmarks.md](benchmarks.md).
- Release `doctor` logs and checksums live in the build output under `dist/` and are
  attached to releases; see [RELEASE.md](../RELEASE.md).

- **Live OS display/window probes are opt-in.** `savvy.live_probe` (used by
  `detect_topology()` and `WindowManager(topology)` defaults) refuses to run
  unless `SAVVY_LIVE=1` is set, and its parsers accept an injected runner so
  `tests/test_live_probe.py` stays hermetic.
