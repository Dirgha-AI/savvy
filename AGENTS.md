# AGENTS.md — Dirgha Computer Use (savvy)

Shared org rules: [Dirgha-AI/.github/AGENTS.md](https://github.com/Dirgha-AI/.github/blob/main/AGENTS.md). The stricter rule wins.

## Repository

- Module: Dirgha Computer Use (Dirgha module, separate repository; `savvy` package, alpha).
- What it does: screen-and-input control for agents, off by default and gated by approvals.
- Default branch: `main`. Tests: `python3 -m unittest discover -s tests`.
- Docs truth and freeze gate: `node scripts/docs-freeze-gate.mjs --repo . --name savvy` when the gate copy is present; narrative surface: `README.md`.
- Release: stay in `0.x.y` until every gate passes; tags `vX.Y.Z` are signed and immutable; pre-release tags `-rc.N` never publish to PyPI.
- No competitor names, no retracted figures, no secrets; category line and one-liner verbatim from the shared rules.

