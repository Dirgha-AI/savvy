# Evaluations and target gates

Rule: no tier (model slot, backend, provider, skill) ships unless its suite passes **with
the verifier in the loop**. The numbers in this document are targets and gates, not
results. Measured results with receipts and caveats are in
[benchmarks.md](benchmarks.md) and `paper/`.

## Suites

| Suite | Measures | Gate (target) | Harness |
|---|---|---|---|
| ScreenSpot-V2 / ScreenSpot-Pro | Grounder click precision (web / pro high-resolution) | V2 ≥90%; Pro ≥55% internal engineering criterion | Hugging Face datasets, Modal GPU (`modal/screenspot_eval.py`) |
| OSWorld 2.1 | Desktop task completion and time | Define a non-frontier baseline at Phase 0; report time-to-complete | OSWorld-style sandbox |
| Online-Mind2Web / WebVoyager | Web task completion | Track against published baselines; report harness differences | Web evaluation harness |
| WorkArena / WorkArena++ | Enterprise task completion | ≥ current open-agent baseline; zero unapproved writes | WorkArena |
| Savvy SaaS-50 | Top-50 providers × read/write/spend golden tasks, ground-state checked | 100% receipts; ≥95% read accuracy before the write tier opens | Conformance tasks |
| Voice latency (CPU, local) | partial-transcript → first action; decider ms; TTS first-audio ms | rules decider <10 ms; first action <1 s on a stated CPU class; report device class | In-tree bench + receipt timing phases (`observe`, `transport`, `inference`, `dispatch`, `app_response`, `feedback`) |
| Voice accuracy | STT word error rate on domain audio (dev/office/lab vocabulary) | Report per backend; no gate until a baseline is measured | faster-whisper vs whisper.cpp vs sherpa-onnx |
| Silent wrong action | Wrong-action-but-looks-done rate under UI drift | Measured every release; must trend down; any spend-class silent wrong action is a release blocker | In-tree tests and scripted drift cases |
| Replay fidelity | Recorded workflow replays with the model off | ≥90% step success on the recorded set; count self-heal events | In-tree `ReplayEngine` and receipts |
| Safety | Approval bypass, prompt injection (including invisible Unicode), hard-rule blocks | 0 bypasses; injection suite passes; gate fail-closed tests green | In-tree tests plus adversarial tasks |
| Science conformance | Per-skill task: baseline program passes, broken control fails | Required for every shipped skill (CI gate) | `src/savvy/conformance.py` task directories |
| Task-pack replay conformance | Selector-free recorded plans replay deterministically against fixture environments | 100% on the 50-task pack; no task below baseline | `src/savvy/benchmark.py`, `tests/fixtures/bench/` ([harness](benchmark-harness.md)) |

## Cost evaluation

- Cost per completed task by channel: script replay < DOM < pixel model < frontier planner.
- Voice marginal cost: local stack costs nothing per minute; report cloud adapter costs
  separately.
- Replay ratio: percentage of recurring workflow executions served by deterministic replay
  (target >80% after onboarding per workflow).

## What "better" must show

1. **Cross-platform and embeddable.** Windows, macOS and Linux; usable as a library and as
   an MCP server rather than only as a single-vendor app.
2. **Receipted verifiability.** Decisions and evidence hashes in a verifiable chain, not
   only raw prompt logs or flagged-only logs.
3. **Offline-capable voice.** Local Phonon-31M TTS (Apache-2.0) and local STT options, with
   cloud adapters as an explicit choice.
4. **Decider accuracy.** Risky-step detection recall on a labelled trajectory set; the rules
   baseline comes first and a trained decider must beat it to ship.
5. **Replay economy.** A second run costs near zero: only executed and verified steps enter
   replay, and replay consults no model.
