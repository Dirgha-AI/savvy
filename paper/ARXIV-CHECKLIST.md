# Overleaf & arXiv Upload Checklist — Savvy Paper P1

**Manuscript:** *Harness Matters: Prompt Protocol, Resolution Scaling, and Cheap LoRA Adaptation for GUI Grounding on ScreenSpot and ScreenSpot-Pro*  
**Author:** Salik Shah, Dirgha AI  
**Status:** Preprint public on Zenodo (DOI 10.5281/zenodo.25416440) and GitHub (https://github.com/Dirgha-AI/savvy/tree/main/paper); compiled locally with Tectonic 0.17 to an 18-page PDF. arXiv upload still waits on endorsement and Salik's approval: no upload happens without explicit author approval.

## 1. Build the clean submission bundle

Run from the repository root:

```bash
node scripts/build_arxiv_bundle.mjs
```

This creates:
- `dist/arxiv-bundle/` — clean staging folder containing **only** `main.tex`, `00README.XXX` (arXiv compiler manifest), `figures/` (five PNGs), and `BUILD-AND-SUBMIT.txt` (excluded: audit packets, internal evidence notes, benchmark images, and local runtime logs).
- `dist/arxiv-bundle.tar.gz` — ready-to-upload archive for arXiv or Overleaf.
- `dist/arxiv-bundle/SHA256SUMS.txt` — checksums of the exact uploaded files.

## 2. Compile & visually QA on Overleaf (or local TeX)

1. Create a new Overleaf project via **Upload Project** → select `dist/arxiv-bundle.tar.gz` (or upload `paper/main.tex` directly).
2. Confirm compiler is **pdfLaTeX** (TeX Live 2023+ recommended).
3. Click **Recompile** and check the log:
   - [ ] Zero fatal errors; no missing package warnings.
   - [ ] Author block, affiliation, date, and title render cleanly.
   - [ ] **Tables 1–4** fit within the page margins with no clipped columns or overfull `\hbox` overflows.
   - [ ] All **36 bibliography entries** render cleanly in order with clickable/unbroken URLs.
   - [ ] No orphan headings or awkwardly split tables.
4. Download the compiled PDF and compare it with the current local `paper/savvy-paper.pdf` (18 pages, compiled from `main.tex` with Tectonic 0.17 on 19 Dec 2026); only replace it if Overleaf's output differs.

## 3. Pre-submission verification (already passed vs author sign-off)

**Already verified locally:**
- [x] **36/36 references** verified against arXiv / venue / Hugging Face records (including Refs 20–31 corrections).
- [x] **24/24 statistical & cost checks** passing in `scripts/paper-stats.mjs` (`node scripts/build_paper.mjs`): Table 1–2 Wilson 95% CIs (including 52-image subset `0.1833–0.4227`), exact two-sided McNemar p-values, harmonized `$0.96` training cost (`$1.32` subset / `$3.06` full pipelines), and error taxonomy conservation.
- [x] Static LaTeX checks passed via `scripts/build_paper.mjs` (braces, environments, math delimiters, 4 tables, 36 `\bibitem` entries).
- [x] LaTeX compiled locally with Tectonic 0.17 to `paper/savvy-paper.pdf` (18 pages; no overfull hboxes; tables fit).
- [x] No benchmark images, secrets, or proprietary competitor product names inside `main.tex`.
- [x] Honest disclosures preserved for GPU-paused items (missing paired base 4 MP full rerun, aborted matched-prompt adapter at step 129/150, subset-only Qwen2.5-VL probe, 282 truncated UI-TARS outputs, log-only early ScreenSpot-Pro rows, and `eval.yaml` 1,585 vs 1,581 image count note).

**Requires author confirmation before upload:**
- [ ] Confirm corresponding-author email and optional ORCID in `paper/main.tex`.
- [ ] Confirm whether to add a short link to the public code repo (now public: https://github.com/Dirgha-AI/savvy).
- [ ] Check arXiv endorsement status for your account (`cs.AI` or `cs.SE`, cross-list `cs.HC`): https://info.arxiv.org/help/endorsement.html
- [ ] Choose arXiv license (**CC-BY-4.0** recommended for preprints, or **Apache-2.0** to match code).
- [ ] Confirm **arXiv submission metadata**:
  - **Primary category:** `cs.AI` (or `cs.SE`)
  - **Cross-list:** `cs.HC` (and optionally `cs.CV` / `cs.LG`)
  - **Title:** `Harness Matters: Prompt Protocol, Resolution Scaling, and Cheap LoRA Adaptation for GUI Grounding on ScreenSpot and ScreenSpot-Pro`
  - **Abstract:** Copy verbatim from `paper/savvy-paper.md` (plain ASCII, no Markdown).
  - **Comments field:** e.g. `Preprint; 36 references. Evaluation receipts and zero-dependency verification harness included in companion repository.`

## 4. Upload to arXiv

1. Upload `dist/arxiv-bundle.tar.gz` (source submission — arXiv builds from `main.tex`, do **not** upload a pre-rendered PDF as the sole source).
2. Inspect arXiv's auto-compiled preview PDF line-by-line (check Tables 1–4 and bibliography).
3. Submit only after your final sign-off.

## 5. Post-preprint GPU follow-up list (when GPUs are available again)

Rough total cost: **~$3–5** on Modal (`L4` / `L40S`).
1. **Base 4 MP full rerun** with unique row filenames (~$0.94) → unlocks paired base-vs-adapter stats on `n = 1,581`.
2. **UI-TARS-1.5-7B native ScreenSpot rerun** with higher token cap + `Thought:` stripping (already implemented in `scripts/grounding-prompts.mjs`).
3. **Matched-prompt 4 MP LoRA adapter** with `--save_steps 50` (~$1–2) → separates prompt/format alignment from true localization gains.
4. *(Optional)* Full-set 8 MP run for **Qwen2.5-VL-7B-Instruct** to upgrade the subset-only probe.
