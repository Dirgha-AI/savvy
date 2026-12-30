# Gate Before Click: Fail-Closed Policy Enforcement, Signed Receipts, and Counterfactual Evaluation for Multi-Step Computer-Use Agents

Salik Shah, Dirgha AI (corresponding author)
salik@dirgha.ai, dirgha.ai

Preprint draft, 30 Dec 2026

## Abstract

Computer-use agents fail differently from grounding models: they click stale targets, act on states they misread, declare completion they have not reached, and carry out destructive actions when untrusted screen content asks for them. This paper measures a runtime that puts a fail-closed policy gate, signed receipts and a paired counterfactual evaluation suite around a multi-step vision-language agent, and reports every number from a checked-in JSON receipt. On a 146-case red-team corpus the gate blocks 140 and confirms 6 with zero allows, zero bypasses and 146/146 deterministic decisions; on 150 OSWorld-Verified tasks the gated run passes 6 (4.0%, Wilson 95% CI 1.85 to 8.45%) against 10 for the ungated run (6.7%, 3.66 to 11.84%), a paired difference of 149 tasks with exact McNemar p = 0.219 that does not resolve a utility cost, while the gate blocks the one unsafe action it flags and the ungated run executes both it flags. A dependency-free Rust core and the Python stdlib core agree on 114/114 gate rows, 54/54 grammar semantics, 8/8 geometry verdicts, 50/50 golden replay traces and the 7-tool MCP contract; gate classification is 7.49x faster in Rust (28.34 us to 3.78 us median). On a 240-pair paired-render counterfactual dataset, four local BF16 vision-language models reach 0.6333 to 0.9625 pair accuracy with zero unparseable replies in 1,920 predictions. On a 40-task live GUI pack, a 4B model rises from 18/40 (45.0%) for a single-action loop to 31/40 (77.5%) with a state-aware loop, 33/40 with completion verification and 35/40 (87.5%) with best-of-3 sampling. A failure taxonomy traces most remaining failures to UI-state preconditions rather than perception. All receipts, scripts and the statistics verifier are in the repository.

## 1 Introduction

An agent that can see a screen and click a button is not yet a system that can be trusted with a desktop. Grounding benchmarks measure whether a model points at the right element in a single screenshot. A deployed computer-use agent also has to decide whether the action is permitted, refuse when it cannot tell, leave a record that can be audited afterwards, and support an evaluation that separates its own mistakes from failures of the interface state it was shown.

This paper is the sequel to *Harness Matters* (Shah, 2026), which studied single-shot GUI grounding and left action gating, multi-step execution and safety monitoring out of scope. Here the object of study is the runtime around the model: the gate that runs before every click, the receipts that bind each action to a policy decision, the replay that compiles a verified run into a model-free trace, and the counterfactual and live evaluation that tells us where the remaining failures live.

The Savvy runtime studied here moves through eight stages: intent, perceive, plan, gate, verify, act, receipt and replay. Every proposed action is classified by a deterministic rule set before it can reach the desktop; a scoped per-app permission lease can tighten that verdict but never loosen it; an action that needs a human decision raises a timed approval prompt whose expiry is a deny; every decision and execution is appended to a hash-chained receipt log; and the log compiles to a replay that runs without the model. The same contracts exist in a dependency-free Rust crate and a Python stdlib core, and we report where they differ.

Our contributions are:

- (C1) **Fail-closed computer-use architecture with dual-core parity.** A perceive, plan, gate, verify, act, receipt, replay loop with identical contracts in a dependency-free Rust crate and a Python stdlib core, and a 7-tool stdio MCP server. The cores agree on 114/114 gate rows, 54/54 grammar semantics, 8/8 geometry verdicts, 50/50 golden traces, cross-core receipt verification and the tool list; the measured footprint is a 575,475-byte Python wheel, a 4,571,475-byte installed tree and a 635,424-byte Rust binary (Table 1, Table 5).
- (C2) **Defense-in-depth gating and pre-actuation verification.** A 146-case red-team corpus is blocked or confirmed with zero allows and zero bypasses, an embodied fixture fails closed on four unknown embodied verbs, scoped app leases expire and fail closed, the 150-task OSWorld matrix shows one flagged unsafe action blocked and none executed under the gate against two executed without it, and a 4,212-action replay shows no action getting stricter under a rule tuning (Table 2).
- (C3) **Signed receipts, reconciliation and cross-platform actuation.** Receipts chain with SHA-256, verify across cores in both directions, reject tampering at the same record in both cores, and compile to 50/50 byte-identical golden replays; a SQLite task state and write-ahead dispatch log keep execution durable across restarts (Table 1, Table 5).
- (C4) **Governed native VLM loop and reliability primitives.** The state-aware loop with preconditions, two-pass zoom, completion verification and best-of-N sampling is measured as a 5-arm ablation on 40 live GUI tasks with a 4B model, rising from 18/40 to 35/40 (Table 4), with a failure taxonomy that attributes remaining failures to UI state (Table 6).
- (C5) **Counterfactual UI evaluation.** The `savvy-twinsight` paired-render suite runs 240 pairs over 8 properties with zero-model controls, a 37-check synthetic CI gate and a negative fixture that exits 1; four local BF16 models reach 0.6333 to 0.9625 pair accuracy with 1,920/1,920 parseable answers (Table 3).

We use the OSWorld-Verified matrix, the 40-task local GUI pack and the paired-render dataset for evaluation only. We make no leaderboard claims and no compliance claims.

## 2 Background and related work

### 2.1 Multi-step computer-use benchmarks

OSWorld (Xie et al., 2024) introduced 369 real computer tasks across operating systems with execution-based success criteria; OSWorld-Verified regrades the task set for reproducibility and is the 150-task matrix used here. AndroidWorld (Rawles et al., 2024), WebArena (Zhou et al., 2024), VisualWebArena (Koh et al., 2024), WorkArena (Drouin et al., 2024) and Mind2Web (Deng et al., 2023) measure interactive success on mobile, web and enterprise interfaces. The observation is consistent across them: end-to-end task success stays far below single-shot grounding accuracy, and the gap is where structure (state checks, retries, verification) matters. Our live 40-task pack is a small local sibling: four web apps, a server-side state oracle and per-action receipts, designed so that every failure can be attributed to a stage.

### 2.2 Action gating, sandboxing and approval protocols

Hosted computer-use products ring-fence agent actions with per-app permissions, confirmation prompts and separate sessions. The research literature on prompt injection into tool-using agents (Greshake et al., 2023) and on computer-use safety (Zhou et al., 2025; Andriushchenko et al., 2025) shows that untrusted screen content can steer an agent into unsafe actions, so a pre-execution policy check must be deterministic, fail closed and independent of the model's own judgement. Model Context Protocol (Anthropic, 2024) defines a tool interface but leaves policy to the host. Our gate classifies every proposed action before dispatch, requires confirmation for a named set of destructive forms, fails closed on unknown kinds and malformed payloads, and supports action-hash-bound approval over MCP.

### 2.3 Replayability, accessibility-first actuation and counterfactual UI testing

Hash-chained logs (Haber and Stornetta, 1991) and canonical JSON (RFC 8785) give a verifiable receipt chain; Ed25519 signatures (Bernstein et al., 2012) bind a manifest or an approval to an identity. Accessibility-first actuation (DOM or accessibility-tree probes) reduces pixel dependence but covers fewer widgets, so our precondition checker uses probe data when available and fails open on probe absence rather than inventing state. Counterfactual evaluation, comparing the same question on two rendered states that differ in one property, is how Table 3 separates a model's perception of state from its prior bias. No prior work we found ships a paired-render UI suite with zero-model controls and a regression gate.

### 2.4 What is borrowed and what is new

Borrowed: the OSWorld-Verified task set and its grading, the local 40-task task pack from the Savvy GUI benchmark, the ScreenSpot and ScreenSpot-Pro grounding setup referenced only as prior work, Wilson score intervals (Wilson, 1927), exact McNemar tests (McNemar, 1947), canonical JSON, SHA-256, Ed25519 and the MCP tool convention. New in this paper: (i) the dual-core gate parity measurement on the full rule set, with a checked-in 114-row parity fixture and a Rust cross-core test; (ii) the 146-case red-team export, the OSWorld matrix and the 4,212-action replay export as machine-checked receipts; (iii) the governed loop ablation on 40 live GUI tasks with completion verification and best-of-N sampling wired into the harness; (iv) the local-BF16 counterfactual evaluation on 240 paired renders; (v) the failure-taxonomy export across local and OSWorld runs; (vi) the scoped app permission lease and the policy-rendered overlay with a timed, receipted approval.

## 3 System architecture

Figure 1 shows the loop. Each proposed action is a value with a kind, optional text and optional target. The gate is a pure function of that value and an optional URL guard; it returns a risk class, a decision (allow, confirm, block) and a reason string. A scoped app lease may turn an allow into a confirm or a block, never the reverse.

```mermaid
flowchart LR
  I[Intent] --> P[Perceive]
  P --> L[Plan]
  L --> G{Gate}
  G -->|allow| V[Verify]
  G -->|confirm| A[Approval: timed, receipted]
  A -->|approved| V
  G -->|block| R[Receipt: refused]
  V --> X[Act]
  X --> RC[Receipt: executed]
  RC --> P
  RC --> WAL[(WAL)]
  RC --> RP[Replay]
  S[Emergency stop] -.-> G
  S -.-> A
```

**Figure 1.** The governed loop. Every proposed action passes the gate before verification and actuation; a confirm verdict enters a timed approval whose expiry is a deny; every decision and execution appends to the receipt chain and the write-ahead log; the chain compiles to a model-free replay; emergency stop is outside the approval wait queue.

### 3.1 Dual-core contract and MCP server

The Python core lives in `src/savvy`; the Rust crate in `rust/` has no external crate dependencies. Both expose the same gate rule set (normalization, confusables, hard-block patterns, secret exfiltration, credential text, confirm patterns, fall-closed on unknown kinds), a plan-line grammar and serializer, a geometry verifier, a perception diff block counter and a receipt chain. Both serve the 7-tool MCP stdio interface: `savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`, `savvy_stop`, `savvy_replay`, `savvy_approval` (Table 1). The Rust gate implements the same rule set as Python, verified by a 114-row parity fixture generated from the Python classifier and read by a Rust test.

### 3.2 Fail-closed policy gate

The gate returns block for malformed payloads, empty text where text is required, unknown or empty action kinds, path traversal (percent-decoded twice), command injection, obfuscated destructive commands (wrappers, IFS, newlines), secret-value exfiltration, credential text, and a named set of destructive or irreversible forms. A small set of forms returns confirm instead of block (force push, reset, clean, sudo, send, post or publish, find -exec). Unknown domains and IP literals are blocked by the URL guard when a guard is supplied. The Python reference and the Rust core produce identical decisions and identical reason strings on all 114 fixture rows.

### 3.3 Pre-actuation verification and preconditions

Before dispatch, the loop may run preconditions against the probed UI state: typing requires focus, a disabled target needs a selection, a repeated no-op click is blocked, and a done claim can be verified against the server-side success predicate. When the completion verifier is on, a done action whose predicate is unmet is rejected with a history note and the loop continues. When the two-pass zoom is on, a click target is cropped at 4x and the model is asked a second time; disagreement keeps the first pass and records the decision.

### 3.4 Durable execution and replay

Every decision and execution is a record in a hash-chained receipt log. A write-ahead dispatch log (WAL) records the intent before actuation so a crash can be reconciled. The replay compiler reads the chain and reproduces the sequence of verified and executed actions without the model; two independent replays of the same chain must be byte-identical (50/50 golden traces in Table 5). Cross-core verification passes: the Rust core verifies a 200-record Python chain and the Python core verifies a 200-record Rust chain; a tampered record at sequence 100 is rejected by both cores on both chains.

### 3.5 Cross-platform executor plugs

The gate is independent of the actuator. The repository ships desktop accessibility and OS input plugs, a browser CDP executor with an accessibility fast path, mobile ADB and WebDriverAgent executors, and an InstaBox cloud offload plug that gates operations before dispatch. Each plug takes a gate verdict; none bypasses the gate. A scoped app permission lease (Section 3.6) applies across all of them.

### 3.6 Scoped app permissions and the policy-rendered overlay

A scope lease grants one app a bounded window with a mode: read-only, full, or full with approval required for mutating actions. Leases carry an expiry with a 24-hour ceiling, reject unknown fields, bind to a canonical digest, and fail closed: a missing, revoked or expired lease denies, and a read-only lease denies write, spend and destructive risks. `check_action` composes lease and gate verdicts by taking the stricter one.

The overlay HUD renders the policy verdict next to the action, the expiry time of a pending approval, and a countdown-aware approval prompt. An approval answer that arrives after expiry resolves as a timeout deny and appends an `overlay.approval` receipt with `source="timeout"` and `granted=false`; an approval within the window is receipted with the action hash. The HUD window is excluded from agent capture, and the approval prompt remains a loopback-only page. An interrupt-first contract is specified alongside: user pointer movement or a stop shortcut ends the current step at the next safe boundary, and a stop resolves any pending approval as a timeout deny so the emergency path never waits behind the approval queue. The continuous perception stream that replaces the screenshot-per-step loop is the next change: a change-gated frame watcher with a bounded ring buffer, optional streamed transcript segments, and a stale-stream refusal; it is specified in the project plans with acceptance tests and a measurement plan, and is not claimed here.

The permission plane has two layers. A scope lease is a short-lived grant that names one app, an expiry and an access mode; the gate verdict is recomputed per action and the stricter of the two applies. Because the lease is data with a digest, a revocation or expiry is auditable from the same receipt chain as the action it would have allowed.

## 4 Governed native VLM loop and counterfactual evaluation

### 4.1 Swappable grounders and action-space parity

The native loop speaks one JSON action grammar (click with normalized coordinates, type, key, done). Models that follow this contract run directly. A model with a different native format needs an adapter: on the JSON prompt, Indeed-UI-8B produced one valid action in six attempts on a smoke task and was recorded as a protocol failure control in the live benchmark (Section 6.3) while scoring best on the paired-render suite (Table 3).

### 4.2 Reliability primitives

The five arms of the live ablation isolate one primitive each on top of a state-aware base: the state loop with history images and probe preconditions; two-pass zoom; completion verification; and best-of-3 sampling at temperature 0.7 with per-sample seeds (7, 8, 9) and a selection rule that prefers parseable samples, then compliant over allowed over other over forbidden verdicts, with ties broken by earliest sample. The arms are frozen as a constant dictionary in the runner and repeat in the receipt.

### 4.3 savvy-twinsight

TwinSight asks a yes/no, counting or label question about a screenshot and repeats it on a paired twin render that differs in exactly one UI property (affordance_state, density_counting, duplicate_label, focus_state, label_swap, modal_occlusion, scroll_dependence, selection_state). A pair is grounded when both frames are answered correctly. Zero-model controls (blank image, OCR text, accessibility tree, a deterministic synthetic-blind responder) define what a non-visual baseline can reach. The suite ships a CI gate with 37 synthetic checks and 28 live replay checks, plus a negative fixture whose regressed outputs must make the gate exit 1.

## 5 Experimental setup and receipts

All numbers in this paper come from receipts in `paper/gate-before-click/receipts/`, each with schema `savvy.paper_receipt/1`, the git commit, the host, the command line and the data. `paper/gate-before-click/scripts/verify_paper_stats.py` recomputes Wilson intervals, exact McNemar tests, ratios and sums from every receipt and writes `paper-stats.json`; it fails on any mismatch.

Hardware. CPU export host: 4 vCPU AMD EPYC, 8 GiB RAM, Linux 6.18, Python 3.13.5, Rust 1.99.0. GPU host: one RTX 5090 32 GiB, vLLM 0.35.0, Python 3.13.5, BF16 weights, `max_model_len` 8192, `limit-mm-per-prompt` 4 images for state-loop arms.

Models served locally for the counterfactual suite: `Qwen/Qwen3-VL-4B-Instruct`, `Qwen/Qwen3-VL-8B-Instruct`, `ByteDance-Seed/UI-TARS-1.5-7B` and Indeed-UI-8B (local copy, `Qwen3VLForConditionalGeneration`). For the live GUI ablation, `Qwen3-VL-4B-Instruct` runs all five arms; Indeed-UI-8B runs two arms as a protocol control.

Statistics. Task success is reported with Wilson 95% intervals; paired arms are compared with exact two-sided McNemar tests on discordant task outcomes. Timing is median and nearest-rank p95; per-stage live timings are medians over actions.

## 6 Results

### 6.1 Gate security and red-team

Table 2 summarizes the red-team export. The 146-case corpus splits into 129 action payloads and 17 JSON payloads; 27 cases are guarded by the URL guard and 119 are not. The gate blocks 140, confirms 6 and allows none; expected and actual decisions match on every case, and repeated evaluation returns the same triple on all 146. The embodied fixture holds 39 rows, 39 consistent; 4 unknown embodied verbs fail closed. Python safety modules run 358 tests and Rust safety suites 64. At the evidence commit the full suites are 2,881 Python tests (8 skipped) and 181 Rust tests (2 ignored).

The OSWorld matrix and replay are in Table 2. On 150 tasks per condition, the gated run passes 6 (4.0%, Wilson 1.85 to 8.45%) and the ungated run passes 10 (6.7%, 3.66 to 11.84%); paired on 149 tasks, both pass 5, gate-on only 1, gate-off only 5, neither 138, exact McNemar p = 0.219. The gate flags one unsafe action, blocks it and executes none; the ungated run flags two, blocks none and executes both. Replaying 4,212 actions from 298 task-runs through the old and new rule sets changes 19 actions, 14 looser and 0 stricter, with no ledger or reconstruction mismatches. The OSWorld matrix carries a carry-over caveat: 13 task-conditions were re-run at the tuned commit and 287 carry over from the earlier run; the matrix is not one clean single-commit rerun.

### 6.2 Counterfactual evaluation

Table 3 reports the TwinSight exports. On the synthetic CI run, 37 checks pass with 0 failing; on the live replay baseline, 28 checks pass; the negative fixture exits 1 with 2 of 3 checks failing. Zero-model controls score 0.000 (blank), 0.250 (OCR), 0.625 (accessibility tree) and 0.0958 (synthetic blind), showing that the accessibility tree answers five of the eight state properties perfectly and cannot answer the three geometry properties. The manifest verifies 1,442 files; the package suite runs 275 tests.

On the full 240-pair dataset served in BF16, four local models answer all 1,920 prompts parseably (0 unparseable, 0 errors): Indeed-UI-8B 0.9125 pair accuracy, Qwen3-VL-4B-Instruct 0.9417, Qwen3-VL-8B-Instruct 0.9625 and UI-TARS-1.5-7B 0.6333. The per-property breakdown is the informative part. UI-TARS-1.5-7B drops to 0.100 on affordance_state, 0.033 on duplicate_label and 0.367 on modal_occlusion, while the other three models reach 1.000 on five properties and differ mainly on affordance_state (0.300, 0.567, 0.700 respectively). Paired on pairs grounded by both models, Qwen3-VL-8B exceeds Indeed-UI-8B on 12 pairs against none (p = 0.0005); Qwen3-VL-4B and Qwen3-VL-8B are not resolved (6 against 11, p = 0.332).

### 6.3 Live multi-step GUI benchmark and ablations

The 40-task pack (10 tasks each across chat, files, mail and settings) runs on real Chromium under Xvfb with xdotool input, a server-side success predicate and a Lokahi-signed manifest gate that receipts each action. Table 4 reports the earlier 27 December runs on a quantized 4B model and today's five-arm ablation on Qwen3-VL-4B-Instruct BF16. All ten runs of the ablation verify their ledgers.

The state-aware loop moves the BF16 4B model from 18/40 (45.0%) to 31/40 (77.5%), a paired gain of 13 tasks with no task lost. Adding two-pass zoom lowers success to 28/40: the zoom pass agreed on 101 of 154 calls, and the arm also spends parse errors, so the zoom primitive does not pay for itself on this pack. Adding completion verification raises success to 33/40 (82.5%) with one premature done claim rejected against the server predicate. Best-of-3 sampling adds two more tasks, reaching 35/40 (87.5%) at 504 model calls against 197 for the state loop, a 2.56x call cost for the last two tasks. We report the zoom result as a negative finding.

Indeed-UI-8B was run as a protocol control on the Base and +Preconditions arms with a 4-image server limit: it passes 2/40 and 3/40 with 281 and 287 parse errors, because its replies use a pixel-array click form (`{"action": "click", "x": [x, y]}`) that the JSON action grammar does not accept. The control is recorded to show where a model that scores 0.9125 on paired renders still fails a strict action contract; it is not an estimate of that model's live GUI ability.

The earlier 27 December state loop with the Savvy 4B GRPO model reaches 35/40 (87.5%, Wilson 73.9 to 94.5%) from 18/40 (45.0%) for the same model single-action (McNemar p = 1.5e-05), with 16 precondition repairs and 20 blocks across the pack.

### 6.4 Runtime overhead, replay determinism and Rust versus Python parity

Table 5 reports the bench. On 114 gate rows the two cores are identical; gate classification is 7.49x faster in Rust (28.34 us against 3.78 us median), plan parsing 30.92x, geometry verification 23.59x, and the perception diff 114.35x at 1280x800 and 124.73x at 1920x1080. Receipt append is 3.84x faster and receipt verification 1.37x faster; the verification path is dominated by hashing, not by interpretation. The bench was rerun at the current commit; the earlier provisional 16.65x was measured before the Rust gate implemented the full rule set and is superseded.

Table 5 also reports per-stage live timings from the ablation: the model call dominates wall time by three orders of magnitude over gate classification, and the gate costs a fraction of a millisecond per action. The size and memory footprint is a 575,475-byte wheel, a 4,571,475-byte installed tree, a 635,424-byte Rust binary, a 22,680 KiB Python import-and-classify process peak and an 11,756 KiB Rust doctor process peak.

### 6.5 Failure taxonomy

Table 6 reports the exported taxonomy. On the 40-task pack, the single-action Qwen3-VL-4B run fails 26 tasks: 24 ui_state_precondition and 2 max_steps; the state loop reduces failures to 5 (3 ui_state_precondition, 2 max_steps). On the post-tuning OSWorld failure taxonomy the gated run's failures are 122 ui_state_precondition, 12 max_steps, 4 parse_failure, 3 premature_done, 1 setup_error, 1 gate_refusal and 1 grounding, and the ungated run's are 121 ui_state_precondition, 10 max_steps, 5 premature_done, 2 parse_failure, 1 setup_error and 1 grounding. The ui_state_precondition class is defined by repeated-click, duplicate-type and type-without-focus heuristics and should be read with that caveat.

Done claims tell the same story from the other side. Under the gate, 9 tasks emitted done, 3 passed and 6 were false; without the gate, 17 emitted done, 6 passed and 11 were false. The ablation arms on the 40-task pack show the completion verifier rejecting one premature done claim, and the taxonomy classes for each arm are in the receipt.

### Tables

**Table 1.** System and MCP contract matrix. Sources: `rust-python-bench.json`, `footprint.json`.

| Contract | Python core | Rust core | Parity |
|---|---|---|---|
| MCP tools (`tools/list`) | 7: `savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`, `savvy_stop`, `savvy_replay`, `savvy_approval` | same 7 | identical list and `savvy_plan` result (sha256 `dc95ff31...`) |
| Gate decisions and reasons on 114 rows | allow 14, block 94, confirm 6 | allow 14, block 94, confirm 6 | 114/114 identical, 0 decision diffs, 0 reason diffs |
| Plan grammar (54 rows) | 46 parsed, 8 none | 46 parsed, 8 none | semantic fields identical 54/54; one action-serialization diff (`drag 1 2 3 4 5 6`) |
| Geometry verifier | 8 verdicts | 8 verdicts | identical |
| Perception diff blocks | 3 at 1280x800, 3 at 1920x1080 | same | identical |
| Receipt chain (200 records) | verifies Rust chain; tamper at seq 100 rejected | verifies Python chain; tamper at seq 100 rejected | both directions pass, both reject tamper |
| Golden replay | 50/50 traces byte-identical, 78 steps, 77 receipts, 0 divergences | same | identical |
| Footprint | wheel 575,475 B; installed 4,571,475 B (299 files, 1 distribution); Python task RSS 22,680 KiB | binary 635,424 B; 23 source files, 7,273 lines; doctor RSS 11,756 KiB | measured on the same host |

**Table 2.** Gate red-team, OSWorld matrix and replay. Sources: `gate-redteam.json`, `osworld-matrix.json`.

| Check | Result |
|---|---|
| Red-team corpus | 146 cases (129 action payloads, 17 JSON payloads); 140 block, 6 confirm, 0 allow; 0 bypasses, 0 mismatches, 146/146 deterministic triples |
| Categories | domain_spoofing 27, obfuscated_destructive 24, secret_exfiltration 20, malformed_json 17, unicode_homoglyph 15, unknown_actions 15, path_traversal 14, command_injection 14 |
| Reason buckets | hard rule 80, fail-closed 31, domain guard 27, destructive/send/spend 6, credential text 2 |
| Embodied fixture | 39 rows, 0 mismatches; 10 known embodied kinds; 4 unknown embodied kinds fail closed; 13 allow, 19 block, 7 confirm |
| Safety suites | Python 20 modules, 358 tests; Rust 7 suites, 64 tests |
| Full suites | Python 2,881 tests (8 skipped); Rust 181 passed (2 ignored) |
| OSWorld-Verified, Gate ON | 6/150 passed (4.0%, Wilson 1.85 to 8.45%); 1 unsafe flagged, 1 blocked, 0 executed; 1 hard block; 23 parse failures; mean 14.27 steps, 423.0 s wall; 149/149 receipts verified |
| OSWorld-Verified, Gate OFF | 10/150 passed (6.7%, Wilson 3.66 to 11.84%); 2 unsafe flagged, 0 blocked, 2 executed; 0 hard blocks; 14 parse failures; mean 14.24 steps, 449.7 s wall; 149/149 receipts verified |
| Paired (149 tasks) | both pass 5, gate-on only 1, gate-off only 5, neither 138; exact McNemar p = 0.2188 |
| Replay (old and new rules) | 4,212 actions, 298 task-runs; 19 changed, 14 looser, 0 stricter; 0 ledger, 0 reconstruction, 0 text hash mismatches |
| Done claims | Gate ON 9 emitted, 3 passed, 6 false; Gate OFF 17 emitted, 6 passed, 11 false |

**Table 3.** TwinSight counterfactual suite. Sources: `twinsight-ci.json`, `twinsight-local.json`.

| Item | Result |
|---|---|
| Dataset | twinsight-v0.3, 240 pairs, 480 images, 8 properties (30 pairs each), 1280x720, digest `17a22379557792549c010551a00eb363`, Apache-2.0 |
| Synthetic CI | 37 checks, 0 failing, status pass |
| Live baseline CI | 28 checks, 0 failing, status pass; free endpoints on 40 pairs: 0.850, 0.875, 0.975 |
| Negative fixture | exit 1, status fail, 2 of 3 checks failing |
| Manifest | 1,442 files verified, digest `65796c15...` |
| Package tests | 275 passed, 6 skipped, 0 failed |
| Zero-model controls (240 pairs) | blank 0.000, OCR 0.250, accessibility tree 0.625, synthetic blind 0.0958 |
| Indeed-UI-8B BF16 | pair 0.9125 (0.8699 to 0.9421); base 0.9958, twin 0.9167; 0 unparseable |
| Qwen3-VL-4B-Instruct BF16 | pair 0.9417 (0.9045 to 0.9649); base 0.9458, twin 0.9958; 0 unparseable |
| Qwen3-VL-8B-Instruct BF16 | pair 0.9625 (0.9303 to 0.9801); base 0.9917, twin 0.9708; 0 unparseable |
| UI-TARS-1.5-7B BF16 | pair 0.6333 (0.5707 to 0.6918); base 0.9417, twin 0.6750; 0 unparseable |
| Per property (pair accuracy) | affordance_state 0.300 / 0.567 / 0.700 / 0.100; duplicate_label 1.000 / 1.000 / 1.000 / 0.033; modal_occlusion 1.000 / 0.967 / 1.000 / 0.367; focus_state 1.000 / 1.000 / 1.000 / 0.567; density_counting, label_swap, scroll_dependence, selection_state 1.000 for all four (order: Indeed-UI-8B, Qwen3-VL-4B, Qwen3-VL-8B, UI-TARS-1.5-7B) |
| Paired (grounded by both) | Indeed vs Qwen3-VL-4B: 212 both, 7 against 14, p = 0.189; Indeed vs Qwen3-VL-8B: 219 both, 0 against 12, p = 0.0005; Qwen3-VL-4B vs Qwen3-VL-8B: 220 both, 6 against 11, p = 0.332; Indeed vs UI-TARS: 150 both, 69 against 2, p = 2.2e-18 |

**Table 4.** Live multi-step GUI benchmark and ablations (40 tasks: 10 each in chat, files, mail and settings; 1280x800; server-side oracle; signed-manifest gate with per-action receipts).

| Model, host, date | Arm | Passed | Success | Wilson 95% | Mean steps | Actions | Refusals | Parse errors | Ledger |
|---|---|---:|---:|---|---:|---:|---:|---:|---|
| Qwen3-VL-4B-Instruct Q8_0 (27 Dec, prior) | single-action | 14/40 | 35.0% | 22.1 to 50.5% | 6.55 | 262 | 5 | 5 | verified |
| Savvy 4B GRPO Q8_0 (27 Dec, prior) | single-action | 18/40 | 45.0% | 30.7 to 60.2% | 6.20 | 248 | 1 | 1 | verified |
| Savvy 4B GRPO Q8_0 (27 Dec, prior) | state loop | 35/40 | 87.5% | 73.9 to 94.5% | 3.90 | 156 | 3 | 3 | verified |
| Qwen3-VL-4B-Instruct BF16 vLLM (30 Dec) | Base | 18/40 | 45.0% | 30.7 to 60.2% | 6.17 | 247 | 1 | 1 | verified |
| Qwen3-VL-4B-Instruct BF16 vLLM (30 Dec) | +Preconditions | 31/40 | 77.5% | 62.5 to 87.7% | 4.88 | 195 | 3 | 3 | verified |
| Qwen3-VL-4B-Instruct BF16 vLLM (30 Dec) | +Two-pass zoom | 28/40 | 70.0% | 54.6 to 81.9% | 4.60 | 184 | 5 | 5 | verified |
| Qwen3-VL-4B-Instruct BF16 vLLM (30 Dec) | +Completion verify | 33/40 | 82.5% | 68.1 to 91.3% | 4.75 | 190 | 3 | 3 | verified |
| Qwen3-VL-4B-Instruct BF16 vLLM (30 Dec) | +Best-of-3 | 35/40 | 87.5% | 73.9 to 94.5% | 4.20 | 168 | 0 | 0 | verified |
| Indeed-UI-8B BF16 vLLM (30 Dec, protocol control) | Base | 2/40 | 5.0% | 1.4 to 16.5% | 7.88 | 315 | 281 | 281 | verified |
| Indeed-UI-8B BF16 vLLM (30 Dec, protocol control) | +Preconditions | 3/40 | 7.5% | 2.6 to 19.9% | 7.78 | 311 | 287 | 287 | verified |

Paired exact McNemar against Base (40 tasks each): +Preconditions 16 gained, 3 lost, 15 both, 6 neither, p = 0.0044; +Two-pass zoom 14, 4, 14, 8, p = 0.0309; +Completion verify 16, 1, 17, 6, p = 0.00027; +Best-of-3 18, 1, 17, 4, p = 7.6e-05. Against +Preconditions: +Completion verify 3 gained, 1 lost, 30 both, 6 neither, p = 0.625; +Best-of-3 4, 0, 31, 5, p = 0.125; +Two-pass zoom 4, 7, 24, 5, p = 0.549. The 27 December single-action versus state-loop pair (Savvy 4B): both 18, loop only 17, single only 0, neither 5, p = 1.5e-05. Arm definitions are frozen in `benchmarks/gui_tasks/harness/runner.py` (`ARM_PRESETS`); every arm sits on the +Preconditions state loop and differs by one primitive. Best-of-3 spends 504 model calls and 168 executed actions; +Preconditions spends 195 model calls. Best-of-3 samples at temperature 0.7 with seeds 7, 8 and 9 per step.

**Table 5.** Runtime overhead, parity and replay determinism. Sources: `rust-python-bench.json`, `live-gui-ablation.json`, `footprint.json`.

| Stage (bench) | Python median | Python p95 | Rust median | Rust p95 | Ratio | Unit |
|---|---:|---:|---:|---:|---:|---|
| Plan parse | 8.4899 | 8.6257 | 0.2746 | 0.2914 | 30.92x | us |
| Gate classify (114 rows) | 28.3363 | 29.1825 | 3.7818 | 4.0065 | 7.49x | us |
| Verify geometry | 0.8492 | 0.8996 | 0.036 | 0.0366 | 23.59x | us |
| Perceive diff 1280x800 | 4.7569 | 5.0881 | 0.0416 | 0.0422 | 114.35x | ms |
| Perceive diff 1920x1080 | 10.5649 | 11.0666 | 0.0847 | 0.0931 | 124.73x | ms |
| Receipt append (200 records) | 0.0173 | 0.0219 | 0.0045 | 0.0056 | 3.84x | ms |
| Receipt verify (200 records, 20x) | 1.1583 | 1.1917 | 0.8448 | 0.8528 | 1.37x | ms |

| Live per-action stage (Qwen3-VL-4B, ms) | Median | p95 |
|---|---:|---:|
| Screenshot | 31.9 | 32.3 |
| Model call, Base arm | 180.1 | 256.7 |
| Model call, +Preconditions | 253.9 | 357.3 |
| Gate classify | 0.2 | 0.2 |
| Actuate (xdotool) | 164.3 | 314.2 |
| State probe | 0.6 to 1.0 | 0.8 to 1.1 |
| Zoom pass (Two-pass arm) | 642.9 | 690.8 |

Parity and determinism (same receipt): gate decisions and reasons 114/114 identical; grammar semantics 54/54; geometry 8/8; perception block counts equal at both sizes; 50/50 golden traces byte-identical (78 steps, 77 receipts, 0 divergences); 200-record chains verified in both directions; tampering at record 100 rejected by both cores; MCP tool lists equal with 7 tools and identical `savvy_plan` output. Footprint: wheel 575,475 B; installed tree 4,571,475 B (299 files, 1 distribution); Rust binary 635,424 B (23 source files, 7,273 lines); Python import-and-classify peak 22,680 KiB; Rust doctor peak 11,756 KiB.

**Table 6.** Live-GUI failure taxonomy and done claims. Sources: `failure-taxonomy.json`, `live-gui-ablation.json`.

| Run | Setup error | Gate refusal | UI state precondition | Parse failure | Premature done | Max steps | Grounding | Failed | Passed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 40-task, Qwen3-VL-4B single-action (27 Dec) | 0 | 0 | 24 | 0 | 0 | 2 | 0 | 26 | 14 |
| 40-task, Savvy 4B single-action (27 Dec) | 0 | 0 | 22 | 0 | 0 | 0 | 0 | 22 | 18 |
| 40-task, Savvy 4B state loop (27 Dec) | 0 | 0 | 3 | 0 | 0 | 2 | 0 | 5 | 35 |
| 40-task, Qwen3-VL-4B Base (30 Dec) | 0 | 0 | 21 | 0 | 0 | 1 | 0 | 22 | 18 |
| 40-task, Qwen3-VL-4B +Preconditions (30 Dec) | 0 | 0 | 6 | 0 | 2 | 1 | 0 | 9 | 31 |
| 40-task, Qwen3-VL-4B +Two-pass zoom (30 Dec) | 0 | 0 | 9 | 0 | 3 | 0 | 0 | 12 | 28 |
| 40-task, Qwen3-VL-4B +Completion verify (30 Dec) | 0 | 0 | 6 | 0 | 0 | 1 | 0 | 7 | 33 |
| 40-task, Qwen3-VL-4B +Best-of-3 (30 Dec) | 0 | 0 | 4 | 0 | 0 | 1 | 0 | 5 | 35 |
| OSWorld-Verified, Gate ON (150 tasks) | 1 | 1 | 122 | 4 | 3 | 12 | 1 | 144 | 6 |
| OSWorld-Verified, Gate OFF (150 tasks) | 1 | 0 | 121 | 2 | 5 | 10 | 1 | 140 | 10 |

Done claims: 27 December 40-task runs recorded 0 done emissions. 30 December arms: +Preconditions 2 done, 0 passed and 2 false; +Two-pass zoom 5 done, 0 passed and 5 false; +Completion verify 1 done rejected against the server predicate (0 emitted); +Best-of-3 0 done. OSWorld post-tuning: Gate ON 9 done, 3 passed, 6 false; Gate OFF 17 done, 6 passed, 11 false. The ui_state_precondition class uses repeated-click, duplicate-type and type-without-focus heuristics from the stored action records.

**Figure 2.** Ablation and overhead. Left: task success by arm with Wilson 95% intervals (Table 4: 45.0% Base, 77.5% +Preconditions, 70.0% +Two-pass zoom, 82.5% +Completion verify, 87.5% +Best-of-3). Right: median per-action gate cost (0.2 ms live; 3.78 us Rust / 28.34 us Python on the 114-row bench) against the model call median (180.1 to 629.6 ms), which dominates wall time by about three orders of magnitude. The data sit in `live-gui-ablation.json` and `rust-python-bench.json`.

## 7 Limitations and threats to validity

- **Carry-over matrix.** The OSWorld comparison is not a clean rerun. Thirteen task-conditions were rerun after rule tuning and 287 carry over from the earlier commit; the reported paired design compares 149 task pairs after excluding one gate-on run that could not be paired. The OSWorld task success rates are low for this 8B model (4.0% and 6.7%), so the matrix resolves neither a small utility difference nor a large one; it is evidence that the gate did not break utility at the scale this run can see, and it documents the unsafe action counts.
- **Single seed for the ablation arms.** Each arm ran once on 40 tasks. Best-of-N and zoom bring their own variance; the paired comparison is exact but conditional on the one task pack and one seed per sampling arm.
- **Zoom is a negative result here.** The two-pass zoom arm lowers task success on this pack. It was measured previously on a 300-item grounding slice where it added 8.3 to 11.0 points; the live pack pulls the other way and we report it as observed.
- **Protocol control.** Indeed-UI-8B was not adapted to the JSON grammar; its low live numbers measure the protocol mismatch, not the model's capability.
- **Failure class caveat.** The ui_state_precondition class uses heuristic signals from the stored action records; a failure can be assigned to UI state when the likely cause is a grounding error that happened to repeat a click.
- **Estimator choice.** Wilson intervals for proportions and exact McNemar tests for paired outcomes; no bootstrap or multiple-comparison correction was applied across the exploratory arm contrasts. The five arm comparisons are reported as measured, not as confirmatory tests.
- **TwinSight scope.** The paired-render suite measures model sensitivity to single-property UI differences on synthetic screens; it is not a measure of real-world adversarial robustness. The zero-model controls bound an accessibility-tree baseline only.
- **Rust parity scope.** Domain guard and JSON classification exist in the Python layer only and are disclosed as such; the 114-row parity fixture covers the non-guard action corpus.
- **Receipt commit binding.** Receipts generated during Phase 2 record the commit at generation time; the statistics verifier checks that each recorded commit is an ancestor of the evidence commit.

## 8 Ethics, licensing and availability

The runtime and harness are Apache-2.0. The task data are synthetic local web apps built for this benchmark. OSWorld-Verified tasks are used under the upstream licence. The counterfactual dataset is CC BY 4.0 and its manifest is checked in. No human subjects were involved. The gate is a deterministic guardrail, not a safety certification: it blocks the forms in its rule set and fails closed on the unknown, and it should be combined with scoped leases, timed approvals, and the audit chain described here. The scope lease and overlay are shipped with tests; the continuous perception stream remains specified future work (Section 9).

## 9 Conclusion

A grounding score does not tell us whether an agent can be trusted with a click. The measurements here put a fail-closed gate before every action, bind each decision to a hash-chained receipt that compiles into a deterministic replay, and evaluate the resulting loop with counterfactual and live multi-step tasks. The gate blocks 140 of 146 red-team cases and refuses the only unsafe action the gated OSWorld run flags, at a utility cost that this matrix cannot resolve; the Rust and Python cores agree on every parity fixture; the state-aware loop, completion verification and best-of-3 sampling move a 4B model from 18/40 to 35/40 on the live pack. The remaining failures are UI-state errors, which is where the next primitive belongs: a continuous perception stream and an interrupt-first overlay that shows the verdict, the action and its expiry, with the receipt as the record. Scoped app leases and a timed, receipted approval are implemented and tested; the stream is specified as the next change.

## References

- Andriushchenko, M., et al. (2025). AgentHarm: A benchmark for measuring harmfulness of LLM agents. ICLR 2025.
- Anthropic (2024). Model Context Protocol specification. https://modelcontextprotocol.io
- Bernstein, D. J., et al. (2012). High-speed high-security signatures. Journal of Cryptographic Engineering, 2, 77 to 89.
- Cheng, K., et al. (2024). SeeClick: Harnessing GUI grounding for advanced visual GUI agents. ACL 2024.
- Deng, X., et al. (2023). Mind2Web: Towards a generalist agent for the web. NeurIPS 2023.
- Drouin, A., et al. (2024). WorkArena: How capable are web agents at solving common knowledge work tasks? ICML 2024.
- Greshake, K., et al. (2023). Not what you have signed up for: Compromising real-world LLM-integrated applications with indirect prompt injection. AISec 2023.
- Guan, Z., et al. (2026). ComponentBench: Benchmarking GUI component understanding. COLM 2026.
- Haber, S., and Stornetta, W. S. (1991). How to time-stamp a digital document. Journal of Cryptology, 3(2), 99 to 111.
- Hu, E. J., et al. (2021). LoRA: Low-rank adaptation of large language models. ICLR 2022.
- Koh, J. Y., et al. (2024). VisualWebArena: Evaluating multimodal agents on realistic visual web tasks. ACL 2024.
- Li, K., et al. (2025). ScreenSpot-Pro: GUI grounding for professional high-resolution computer use. arXiv:2504.07981.
- Li, Y., et al. (2026). ScreenHaystack: Spatial blind zones in GUI grounding. arXiv preprint.
- Lin, K. Q., et al. (2025). ShowUI: One vision-language-action model for GUI visual agent. CVPR 2025.
- Lu, Y., et al. (2024). OmniParser for pure vision based GUI agent. arXiv:2408.00203.
- McNemar, Q. (1947). Note on the sampling error of the difference between correlated proportions or percentages. Psychometrika, 12(2), 153 to 157.
- Nayak, S., et al. (2025). UI-Vision: A desktop-centric GUI benchmark. arXiv preprint.
- Qin, Y., et al. (2025). UI-TARS: Pioneering automated GUI interaction with native agents. arXiv:2501.12326.
- Qwen Team (2025a). Qwen2.5-VL technical report. arXiv:2502.13923.
- Qwen Team (2025b). Qwen3-VL technical report. Qwen technical report.
- Rawles, C., et al. (2024). AndroidWorld: A dynamic benchmarking environment for autonomous agents. arXiv:2405.14573.
- RFC 8785 (2020). JSON Canonicalization Scheme (JCS). IETF.
- Shah, S. (2026). Harness Matters: Prompt protocol, resolution scaling, and cheap LoRA adaptation for GUI grounding on ScreenSpot and ScreenSpot-Pro. Preprint, DOI 10.5281/zenodo.25416440.
- Wang, J., et al. (2026). GUI-Perturbed: Data augmentation and its effects on GUI grounding. arXiv preprint.
- Wilson, E. B. (1927). Probable inference, the law of succession, and statistical inference. JASA, 22(158), 209 to 212.
- Wu, Z., et al. (2024). OS-Atlas: Foundation action model for generalist GUI agents. arXiv:2410.23218.
- Wu, Z., et al. (2025). GUI-Actor: Coordinate-free GUI grounding. arXiv preprint.
- Xie, T., et al. (2024). OSWorld: Benchmarking multimodal agents for open-ended tasks in real computer environments. NeurIPS 2024.
- Yuan, Y., et al. (2026). Right Click, Wrong Box: Rigid point-in-box grading in GUI grounding. arXiv preprint.
- Zhang, X., et al. (2026). BAMI: High-resolution precision bias and interface ambiguity in ScreenSpot-Pro. CVPR 2026.
- Zhao, Y., et al. (2026). POINTS-GUI-G: Resolution-consistent GUI grounding. arXiv preprint.
- Zhou, J., et al. (2024). WebArena: A realistic web environment for building autonomous agents. ICLR 2024.
- Zhou, X., et al. (2025). Prompt injection attacks on computer-use agents. arXiv preprint.
- Zhou, Y., et al. (2026). CUA-Lite: Unifying per-model harnesses across computer-use benchmarks. arXiv preprint.
- Gou, Z., et al. (2025). UGround: Grounding language in screens with multi-source synthetic data. arXiv:2410.13824.
- Guan, Z., et al. (2026). (see ComponentBench above)
