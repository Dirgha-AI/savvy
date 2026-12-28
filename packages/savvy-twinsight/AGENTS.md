# AGENTS.md — Agent Guide for TwinSight

Guide for automated coding, review, and verification agents working in this repository.
TwinSight is a **counterfactual UI-agent evaluation engine and CI regression gate** that
generates paired screenshots (`Base` + `Twin`) with exactly one semantic UI property changed
and checks whether vision-language models read UI state or guess from priors.

---

## Package Map & When to Use What

| Path | Responsibility | When to Edit |
| :--- | :--- | :--- |
| `src/twinsight/spec/` | Strict Pydantic task schemas, archetypes, and the 8 semantic properties (6 pixel-decided, 2 text-variant) | Changing UI task definitions or property taxonomies |
| `src/twinsight/generate/` | Declarative counterfactual generator (`factory.py`), `derive_seed()` SHA-256 hashing (`--seed-mode hashed` vs legacy `offset`) | Modifying task synthesis, pair mutation rules, or deterministic RNG seeding |
| `src/twinsight/render/` | Offline Playwright Chromium renderer (`browser.py`, `templates.py`), pinned Liberation Sans font, zero-network routing, CDP `DOM.getBoxModel` capture | Changing visual UI archetypes, Chromium flags, or CDP geometry extraction |
| `src/twinsight/validate/` | Dual-oracle truth (`truth_dom.py`, `truth_spec.py`), Accessibility tree capture (`a11y.py`), zero-model control arms (`controls.py`), 8 pipeline gates + `M1`–`M5` fault-injection suite (`suite.py`) | Adding validation invariants, control arms, or fault-injection tests |
| `src/twinsight/runner/` | OpenRouter API client (`client.py`) with `allow_fallbacks: false` provider pinning, `--max-usd` caps, `--max-tokens` cache isolation, and synthetic stand-in runner | Modifying VLM evaluation execution, rate-limit backoff, or caching |
| `src/twinsight/score/` & `src/twinsight/report/` | Paired vs unpaired accuracy decomposition, Wilson CIs, McNemar paired tests, `d'` / `c`, failure map & gallery HTML/MD generators | Changing scoring decomposition or evaluation reports |
| `src/twinsight/audit/` | Stratified 80-pair human audit sampler, standalone offline review HTML generator, multi-rater Cohen's kappa scorer | Changing human audit sampling or inter-rater agreement scoring |
| `src/twinsight/gate.py`, `src/twinsight/manifest.py`, `src/twinsight/outcome.py` & `src/twinsight/__main__.py` | CI regression gate (`baselines/*.json`, digest/coverage/parse/3pp drift checks) and CLI entrypoint | Changing CLI flags or CI pass/fail thresholds |
| `scripts/bench_pipeline.py` | Reproducible throughput/latency micro-benchmark writing `reports/benchmarks.json` and `docs/BENCHMARKS.md` | Updating performance benchmarks |

---

## Non-Negotiable Scientific & Engineering Invariants

1. **Strict separation of synthetic vs live provenance (`synthetic: true` vs `false`).**
   Never compare a live VLM run against a synthetic baseline (`baselines/main.json` vs
   `baselines/live.json`), and never present synthetic stand-in numbers without an explicit
   `SYNTHETIC` label. `gate.py` enforces this boundary automatically.
2. **Dual-oracle agreement and Base -> Twin inversion.**
   Every kept pair must satisfy independent agreement between DOM hit-test geometry
   (`elementFromPoint()`, CDP `DOM.getBoxModel`), Accessibility tree state, and declarative
   spec logic (`truth_spec`), and the ground-truth answer must invert from Base to Twin.
   Any breaking change must still catch all `M1`–`M5` injected corruptions.
3. **Preserve dataset digest compatibility unless intentionally versioning.**
   `--seed-mode offset` is preserved as the default so `datasets/twinsight-v0.3` remains
   reproducible at digest `17a22379`. Use `--seed-mode hashed` for non-overlapping,
   domain-separated SHA-256 splits across arbitrary pair counts.
4. **Report pixel-decided vs text-variant tasks separately.**
   `density_counting` and `label_swap` are solvable by text alone (`control_ocr` = `100%`).
   Keep them visibly split from the six pixel-decided properties (`affordance_state`,
   `modal_occlusion`, `duplicate_label`, `scroll_dependence`, `focus_state`, `selection_state`).
5. **Preserve cache isolation and zero network leakage during rendering.**
   Renderer pages use `1280x720`, `deviceScaleFactor=1`, bundled Liberation Sans fonts,
   and abort external network requests. Runner cache keys include provider pin and
   `--max-tokens` so truncated responses cannot contaminate higher-budget reruns.
6. **Never commit API keys, audit keys or scratch caches.**
   Resolve `OPENROUTER_API_KEY` in-process only (the runner reads no local credential store); keep `.env`, `audit_key.json` and raw scratch caches out of git.

---

## Verification & Quality Gates

Run after every behavioral edit:

```bash
# 1. Full unit, geometry, CDP cross-check, seed-independence & audit calibration tests
python -m pytest -q --ignore=tests/test_render.py

# 2. Fast offline checks (no headless browser launch)
python -m pytest -q --ignore=tests/test_render.py

# 3. Verify committed offline baseline (37 CI regression checks)
python -m twinsight gate --run-name demo --dataset datasets/twinsight-v0.3 --baseline baselines/main.json

# 4. Verify committed live 3-VLM free comparative baseline (28 CI regression checks)
python -m twinsight gate --run-name live-benchmark --dataset datasets/twinsight-v0.3 --baseline baselines/live.json

# 5. Verify the per-file dataset manifest and provenance
python -m twinsight verify-manifest --dataset datasets/twinsight-v0.3

# 6. Full end-to-end offline pipeline rebuild + pipeline micro-benchmarks
python -m twinsight all --pairs 30 --synthetic blind --run-name demo
python scripts/bench_pipeline.py --pairs 2 --seed 7 --out-json reports/benchmarks.json --out-md docs/BENCHMARKS.md
```

### Docker Appliance Verification

```bash
docker build -t savvy-twinsight:ci .
docker run --rm --entrypoint python savvy-twinsight:ci -m pytest -q
```
