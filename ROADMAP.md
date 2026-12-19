# Roadmap

Pending work in plain language. Checked boxes are done; unchecked boxes are open. Some items
need hardware, budget or maintainer approval and are grouped under Blocked.

## Now

- [ ] **Finish the missing grounding evaluations (Phase 1b).** The 4 MP matched-prompt
      adapter run stopped at step 129/150 with no checkpoint, and the paired base 4 MP
      full-set rerun never started. Needs the Modal workspace re-enabled, budget approval, a
      checkpoint interval below the step count, and the two runs executed and receipted.
- [ ] **Raise grounding quality.** The internal 0.55 engineering criterion on ScreenSpot-Pro
      is not met by any configuration yet (best adapted full-set result is below it). Next:
      add auto-labelled desktop rows, run another LoRA round with matched prompt and
      resolution, and re-evaluate on the full set.
- [ ] **Fair UI-TARS native-prompt number.** The native-prompt ScreenSpot run hit 282/1,272
      parse failures under a 256-token cap. Re-run with a longer output budget or strip
      reasoning ("Thought") text before parsing.
- [ ] **Remaining full-set evaluations.** Complete full-set ScreenSpot-Pro runs for the
      configurations still measured only on the 260-image subset.
- [ ] **Live macOS AX acceptance.** The AT-SPI-equivalent workflow and script exist; run
      `scripts/macos_ax_acceptance.sh` on the GitHub Actions macOS runner and record the
      artifact.
- [ ] **Live browser-extension session.** Exercise the optional Chrome extension bridge
      against an already logged-in browser profile. Today it is unit-tested against a
      loopback fake server only.
- [ ] **Wake-word and duplex voice end to end.** Wire wake-word detection, streaming STT
      partials, barge-in and a duplex provider into one runnable loop with a product shell.
- [ ] **PyPI trusted publishing and release assets.** The `publish-pypi.yml` workflow is
      prepared (OIDC, environment `pypi`). Still needed: a PyPI pending publisher for
      `dirgha-savvy`, a tagged GitHub release, attached wheel, sdist, SBOM, checksums and the
      Windows binary, and maintainer approval to publish.
- [ ] **Signed Windows releases.** Add code signing with a certificate; until then
      SmartScreen warns on first run of the Windows executable.
- [ ] **Dirgha Code integration.** P0 (MCP sidecar and `savvy_*` intent classification) is
      on a local branch `savvy/p0-mcp` and not merged. P1 vendor the Rust core crate behind a
      feature flag; P2 computer-use provider packages (product decision, see Blocked); P3 UI.
- [ ] **Overlay as a native window.** `shell/overlay.html` renders the cue layer; wrapping it
      in a transparent, click-through, always-on-top desktop window is pending.
- [ ] **Public open-source launch.** Harden privately first, then make
      `Dirgha-AI/savvy` public after maintainer approval.

## Next

- [ ] **Desktop executors.** The UIA, AX and AT-SPI drivers are read-only. One real-input
      path is proven in `scripts/drive_demo.py` (Notepad typing through the actuator in DRIVE
      mode); promote a general Windows executor and finish the macOS/Linux plans.
- [ ] **Phone executor and Android emulator.** Build the ADB executor plug; run
      `scripts/phone_smoke.py` on a real emulator or device. Blocked on device access, a cloud
      device token, or hardware virtualization (see Blocked).
- [ ] **iOS WDA executor.** The WDA client and action mapping exist with fake HTTP tests; the
      executor plug is not built.
- [ ] **Playwright browser transport smoke.** `PlaywrightTransport` is in-tree and tested
      against a fake page; add a smoke run against a real browser page.
- [ ] **CLI-Hub and sandbox terminal rungs.** Command builders exist; wire the hub executor
      and a sandboxed terminal rung behind the same gate.
- [ ] **EnvRisk sandbox harness.** The pure effect detector and scripted dry run exist; the
      real VM image is still a stub. Then run judge agreement and the decider bakeoff.
- [ ] **ONNX export for the decider.** Add an export path for edge inference and check parity
      against the training model.
- [ ] **Policy, licence and audit surfaces for enterprises.** License-class filtering, policy
      manifest coverage across channels, DLP redaction hooks, SSO integration and audit
      export.
- [ ] **Hero demo video.** A short recording of the real voice, gate, act, receipt flow.

## Later

- [ ] **Embodied device profile.** The device protocol accepts `embodied`; machine-profile
      gate rules and an executor are design-only.
- [ ] **Agent reinforcement learning.** Only after the evaluation suites have baselines.
- [ ] **Ownership and maintenance docs for a public contributor base.** Issue templates,
      release cadence and a published support policy.

## Blocked

- [ ] **Modal Phase 1b runs.** Modal workspace is disabled; needs the maintainer to re-enable
      it and approve the budget.
- [ ] **Phone lane.** No hardware virtualization on the development laptop; cloud emulators
      are unstable without acceleration; remote device lab access needs an account/token and
      manual handshake.
- [ ] **Computer-use provider integration decision.** Whether Dirgha Code ships built-in
      computer-use providers (P2) is a product decision.
- [ ] **Public push, release, PyPI upload and arXiv submission.** All are public acts and
      need explicit maintainer approval.
