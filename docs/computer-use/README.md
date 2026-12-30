# docs/computer-use — agent notes

Purpose: architecture and capability-gap documentation for Savvy's
computer-use engine (browser, desktop, terminal, phone, NOCA-compatible
controllers, verification, audit).

Files:
- `ARCHITECTURE.md` — module map, data flow, trust boundaries, diagrams.
- `GAP-MATRIX.md` — capability -> status -> file/test evidence; before/after
  status for the v2 branch. Keep it honest: what works, what is
  fixture/interface-only, what is missing.
- `NATIVE-ACTIONS.md` — native VLM action protocol, governed multi-step loop,
  history window, reflection, `call_user`, hybrid SDK actions, receipts/trace,
  `savvy run` and `savvy models`.
- `PROTOCOL.md` — versioned perception (`savvy.perception.v1`) and action
  (`savvy.action.v1`) wire schema, element-ref and normalized-point targets,
  observation staleness, batch atomicity, and binding to the policy gate.

Invariants for this directory:
- No competitor names in committed docs (neutral capability names only).
- Every row in `GAP-MATRIX.md` names at least one source file and one test.
- Status vocabulary: `Real`, `Partial`, `Mock-only`, `Missing`. `Real` means
  implemented code exercised by deterministic tests, not live-VM verified
  (live verification is its own row).

Test command for the new v2 modules:

```bash
python3 -m unittest discover -s tests -p 'test_noca_*.py'
python3 tests/test_tool_registry.py
python3 tests/test_input_adapters.py
python3 tests/test_post_action.py
python3 tests/test_evidence.py
python3 tests/test_wal.py
python3 tests/test_code_mode.py
python3 tests/test_safe_mode.py
python3 tests/test_native_actions.py
python3 tests/test_native_loop.py
python3 tests/test_model_profiles.py
python3 tests/test_native_cli.py
python3 tests/test_protocol.py
python3 tests/test_bounds_verifier.py
```
