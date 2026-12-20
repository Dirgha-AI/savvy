# Savvy paper P1 - Harness Matters

Public preprint, 19 Dec 2026. Author: Salik Shah, Dirgha AI. Published on Zenodo (DOI 10.5281/zenodo.25416440) and on GitHub. Not peer reviewed and not yet on arXiv; further submissions need Salik's explicit approval.

The manuscript reports receipted GUI-grounding harness experiments on ScreenSpot (original test split, n = 1,272) and ScreenSpot-Pro (n = 1,581): prompt protocol (generic JSON vs native formats), box convention (xyxy vs xywh), resolution caps (1, 4, 8 MP), a small LoRA adapter with its coordinate/format control, an error taxonomy, cost accounting, and an accessibility-tree auto-labelling note.

## Publication

- Zenodo (CC-BY-4.0; PDF and LaTeX source archive): https://zenodo.org/records/25416440, DOI `10.5281/zenodo.25416440`. Several versions exist, so cite the concept DOI `10.5281/zenodo.25415659`, which always resolves to the latest version.
- GitHub: https://github.com/Dirgha-AI/savvy (paper folder: https://github.com/Dirgha-AI/savvy/tree/main/paper).
- Not peer reviewed and not yet on arXiv (arXiv requires endorsement). Peer review is planned via TMLR on OpenReview, not yet submitted.

## Files

- `savvy-paper.md` - manuscript source (Markdown); verified evidence only.
- `main.tex` - arXiv-ready LaTeX source mirroring the Markdown manuscript. Compiled locally with Tectonic 0.17 to `savvy-paper.pdf` (18 pages; static checks pass, tables fit via `\resizebox`, no overfull hboxes).
- `savvy-paper.html` - **review copy regenerated directly from the finalized `savvy-paper.md`** via `scripts/build_paper.mjs` (Node.js zero-dep Markdown→HTML renderer with safe HTML escaping and `paper.css`). Includes links to `main.tex`, `savvy-paper.md`, `ARXIV-CHECKLIST.md`, and the stats audit script (`scripts/paper-stats.mjs`).
- `savvy-paper.pdf` - **compiled from the current `main.tex` with Tectonic 0.17 (18 pages)**, 19 Dec 2026.
- `paper.css` - print stylesheet for the review copies.
- `evidence/` - evidence documents and statistics JSON copied from the project record:
  - `P1-PHASE1-RESULTS-2026-12-18.md`
  - `P1-SCREENSPOT-SCORING-FIX-2026-12-18.md`
  - `P1-SPLIT-IDENTITY-2026-12-18.md`
  - `P1-METADATA-FACTS-2026-12-18.md`
  - `P1-STATS-ERROR-TAXONOMY-2026-12-18.md`
  - `p1-stats-2026-12-18.json`, `p1-stats-phase1-2026-12-18.json`
- `AUDIT-PROMPT.md` - ready-to-paste independent AI-audit prompt.
- `AUDIT-PACKET.md` - self-contained audit packet: intro, audit prompt, full manuscript, claim/receipt map, and limitations/open items.
- `AUDIT-GEMINI.md` - audit prompt plus the full manuscript only (for AI Studio upload).

Raw evaluation receipts are in `modal/receipts/`; the historical benchmark log is `modal/PHASE0-SMOKE.md`; the benchmark summary is `docs/benchmarks.md`.

## Publication plan

1. **Preprint on Zenodo (done, 19 Dec 2026).** CC-BY-4.0, with the PDF and LaTeX source archive. Cite
   the concept DOI `10.5281/zenodo.25415659` (always the latest version) rather than a per-version DOI.
2. **arXiv when endorsement is available.** Primary cs.AI or cs.SE, cross-list cs.HC. License
   CC-BY-4.0 or Apache-2.0 (to confirm). Needs an arXiv account and likely endorsement: arXiv requires
   endorsement before a first submission to arXiv or a new category. First-time submitters with an
   institutional email may be endorsed automatically after claiming papers, otherwise personal
   endorsement from an established arXiv author is required. arXiv tightened this policy in Jan 2026
   and 2026 reports also describe submission rate limits: check current policy before submitting.
   Nothing has been submitted to arXiv yet.
3. **Peer-reviewed venue.** TMLR via OpenReview is the planned first target (not yet submitted); a
   workshop or conference track is the alternative. Candidates to check (deadlines and venues change;
   no dates asserted here): NeurIPS Datasets & Benchmarks track; agents/GUI/computer-use workshops at
   CHI, ACL, ICLR, NeurIPS or ACM UIST/IUI. Pick a venue with a real peer-review record and a
   conflicts policy.
4. **Alternatives / mirrors only.** OpenReview-hosted workshops are fine. Hugging Face Papers and
   ResearchGate are mirrors only; the Zenodo record is canonical. No predatory journals.
5. **Pre-submission checklist.**
   - [ ] Confirm the corresponding-author email and ORCID (if wanted) before submission.
   - [x] Replace all 8 full-set 4 MP placeholders with the completed receipt numbers (18 Dec 2026; receipts in `modal/receipts/`).
   - [x] Compile `main.tex` locally with Tectonic 0.17 (18-page `savvy-paper.pdf`, 19 Dec 2026); tables fit and there are no overfull hboxes.
   - [x] Regenerate `savvy-paper.html` and `savvy-paper.pdf` from the current Markdown after final edits.
   - [ ] Reconcile `docs/benchmarks.md`, receipts, `evidence/` and the manuscript; reconcile the statistics script and JSON noted under Open items.
   - [ ] Confirm licences and third-party notices (Apache-2.0 code; dataset licences; no benchmark images redistributed).
   - [x] IP-hygiene pass on the manuscript: no closed competitor product names; only model/dataset/benchmark names and academic citations.
   - [ ] Resolve the remaining open evidence/reproducibility items below.
   - [ ] Salik reviews and gives explicit per-instance approval before any upload.

## Placeholders - resolved 18 Dec 2026 (values now in md and tex)

- Full-set ScreenSpot-Pro at 4 MP (n = 1,581), base Qwen3-VL-4B: xyxy accuracy 0.4111 (primary), xywh accuracy 0.4864 (wrong interpretation, secondary), 0 parse failures, 1.2648 GPU-h on L4 (~$0.94).
- Full-set ScreenSpot-Pro at 4 MP, grounder LoRA adapter: xyxy accuracy 0.4908, xywh accuracy 0.6629 (secondary), 0 parse failures, 1.5636 GPU-h on L4 (~$1.16).
- Receipts: `modal/receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json` and `modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json`.

## Resolved facts (18-19 Dec 2026)

- **ScreenSpot (original test split, n = 1,272; `bevaya/ScreenSpot`, corrected xyxy):** Qwen3-VL-4B 0.6242 strict / 0.6242 lenient (0 parse failures); Fara1.5-9B 0.1895 / 0.1903 (38); UI-TARS-1.5-7B 0.0417 / 0.0425 (30). Earlier xywh-inflated re-score values (0.6423 / 0.1918 / 0.1580) are superseded; documented in `evidence/P1-SCREENSPOT-SCORING-FIX-2026-12-18.md`.
- **ScreenSpot paired tests (corrected xyxy, n = 1,272):** Qwen-Fara +43.47 pts (95% CI +40.33 to +46.62; p = 2.23e-118); Qwen-UI-TARS +58.25 (+55.42 to +60.93; p = 2.87e-211); Fara-UI-TARS +14.78 (+12.58 to +16.98; p = 8.73e-39).
- **Native prompts (Phase 1):** Fara1.5-9B ScreenSpot 0.8876 xyxy strict (0 parse failures; +69.8 pts over generic 0.1895, 512-token cap); UI-TARS-1.5-7B ScreenSpot 0.0755 xyxy strict (282 parse failures under 256-token cap; +3.4 pts over generic 0.0417); Qwen3-VL-4B ScreenSpot-Pro full-set 4 MP 0.4946 xyxy (193 parse failures, 12.2%); Qwen2.5-VL-7B ScreenSpot-Pro 260 subset native 0.1962 (4 MP) -> 0.2346 (8 MP) (34 and 30 parse failures). See `evidence/P1-PHASE1-RESULTS-2026-12-18.md` and `modal/receipts/phase1-*.json`.
- **Full-set 8 MP (n = 1,581):** base 0.4263 xyxy / 0.5009 xywh (0 parse failures, 0.5760 GPU-h L40S, ~$1.15); adapter 0.5016 xyxy / 0.6660 xywh (0 parse failures, 0.6962 GPU-h L40S, ~$1.39). Paired adapter 8 MP minus 4 MP: +1.08 pts (95% CI -0.25 to +2.40; 64 vs 47 discordant; exact McNemar p = 0.13). Paired native-prompt base 4 MP minus generic-prompt adapter 4 MP: +0.38 pts (95% CI -1.64 to +2.34; 130 vs 124 discordant; p = 0.75). Wilson CIs and paired tests in `evidence/p1-stats-phase1-2026-12-18.json` and `evidence/P1-STATS-ERROR-TAXONOMY-2026-12-18.md`.
- **Subset runs (n = 260, 10 images per application group):** base 4 MP 0.4269, base 8 MP 0.4462; adapter 4 MP 0.5115, adapter 8 MP 0.5154; 52-image 1 MP subset base 0.2885. Historical aggregates in `modal/PHASE0-SMOKE.md`; adapter subset receipts `modal/receipts/grounder-v0-pro-4mp-2026-12-17.json` and `grounder-v0-pro-8mp-2026-12-18.json`.
- **Split identity:** `bevaya/ScreenSpot` reproduces original ScreenSpot v1 (1,272/1,272 instructions and boxes; same 610 images) and overlaps `OS-Copilot/ScreenSpot-v2` on 830/1,272 exact pairs (65.25%); 442 unmatched pairs per side; 144 ScreenSpot-v2-only images. Reported as ScreenSpot (original test split), not ScreenSpot-v2 (`evidence/P1-SPLIT-IDENTITY-2026-12-18.md`).
- **Metadata facts:** ms-swift v4 defaults (all-linear on LLM only, ViT/aligner frozen, dropout 0.05, seed 42), Qwen3-VL native [0,1000] coordinates, 26 evaluation groups = 23 apps + 3 OS-commons splits (196 images), `eval.yaml` lists 1,585 images vs 1,581 in receipts (4-image difference unexplained), training mix 1,000 AMEX-8k + 916 Grounding-Anything-GUI = 1,916 rows (52.2% AMEX-8k), 29 min on L40S ≈ $0.96 (`evidence/P1-METADATA-FACTS-2026-12-18.md`).
- **Error taxonomy (adapter@4 MP full set, xyxy):** text 61.72% (603/977) vs icon 28.64% (173/604); area <1,000 px^2 25.05% (135/539), 1k-5k 58.25% (445/764), 5k-25k 71.21% (183/257); 805 failures, 94 (11.68%) within 15 px; illustrative ceiling 55.03% (`evidence/P1-STATS-ERROR-TAXONOMY-2026-12-18.md`, `evidence/p1-stats-2026-12-18.json`).

## Reference verification log

Verified via web search / arXiv abstract fetch (titles, authors, IDs) or HTTP 200 on Hugging Face:

- LoRA, Hu et al. 2021 - https://arxiv.org/abs/2106.09685
- SeeClick, Cheng et al., ACL 2024 - https://arxiv.org/abs/2401.10935 (also aclanthology.org/2024.acl-long.505)
- OS-Atlas, Wu et al. 2024 - https://arxiv.org/abs/2410.23218
- ScreenSpot-Pro, Li et al. 2025 - https://arxiv.org/abs/2504.07981 (abstract fetch; 18.9% best-at-release, ScreenSeekeR 48.1%)
- AMEX, Chai et al. 2024 - https://arxiv.org/abs/2407.17490
- Qwen2.5-VL Technical Report - https://arxiv.org/abs/2502.13923
- Qwen3-VL Technical Report - https://arxiv.org/abs/2511.21631
- Model cards (HTTP 200): https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct, https://huggingface.co/microsoft/Fara1.5-9B, https://huggingface.co/ByteDance-Seed/UI-TARS-1.5-7B
- Dataset cards (HTTP 200): https://huggingface.co/datasets/likaixin/ScreenSpot-Pro, https://huggingface.co/datasets/OS-Copilot/ScreenSpot-v2, https://huggingface.co/datasets/bevaya/ScreenSpot, https://huggingface.co/datasets/zonghanHZH/AMEX-8k, https://huggingface.co/datasets/Miaosen/Grounding-Anything-GUI
- Added 19 Dec 2026 after arXiv abstract fetch: OSWorld (Xie et al.) https://arxiv.org/abs/2404.07972; AndroidWorld (Rawles et al.) https://arxiv.org/abs/2405.14573; Mind2Web (Deng et al.) https://arxiv.org/abs/2306.06070; OmniParser (Lu et al.) https://arxiv.org/abs/2408.00203
- arXiv endorsement policy: https://info.arxiv.org/help/endorsement.html and https://blog.arxiv.org/2026/01/21/attention-authors-updated-endorsement-policy
- Verified 19 Dec 2026 (all 36/36 references now verified): Refs 20-31 checked against arXiv/venue records:
  - 20 *Right Click, Wrong Box* (`arXiv:2610.36831`) — Yuan, Yao, Yang, Chen, Wang (clarified point-in-box grading penalizes functionally equivalent clicks, 0.2-1.8 pts, not sampling noise)
  - 21 *ComponentBench* (`arXiv:2608.18307`) — Guan, Lin, Cheng-Yue, Wang, Zhou (COLM 2026)
  - 22 *CUA-Lite* (`arXiv:2610.26071`) — Zhou et al.
  - 23 *ScreenHaystack* (`arXiv:2609.32036`) — Li, Sun, Deng, Zhao, Yeung-Levy, Zhang
  - 24 *BAMI* (`arXiv:2605.06664`) — Zhang, Zhang, Wang, Zheng, Cheng, et al. (CVPR)
  - 25 *POINTS-GUI-G* (`arXiv:2602.06391`) — Zhao et al. (noted continuous vision-encoder fine-tuning)
  - 26 *GUI-Perturbed* (`arXiv:2604.14262`) — Wang, Sikka, Mathur, Zhou, Nyachhyon, Guruprasad, et al.
  - 27 *UI-Vision* (`arXiv:2503.15661`) — Nayak et al.
  - 28 *OS-Harm* (`arXiv:2506.14866`) — Kuntz, Duzan, Zhao, Croce, Kolter, Flammarion, Andriushchenko (NeurIPS D&B Track, Spotlight)
  - 29 *Control OSWorld* (`arXiv:2610.03818`) — Maria Sanchez del Rio and Mikhail Terekhov (two authors)
  - 30 *DeskForge* (`arXiv:2610.02320`) — Gurbuz et al.
  - 31 *WinDOM* (`arXiv:2606.25964`) — Li-Chen, Zhou, Chen, Chauvin

## Code & verification tooling added (19 Dec 2026)

- `scripts/grounding-prompts.mjs` — multi-family grounding prompt builder & parser (`generic`, `qwen3-vl`, `qwen2.5-vl`, `fara1.5`, `ui-tars-1.5` with `Thought:` / `<think>` stripping) and `insideBox` defaulting explicitly to `xyxy`.
- `scripts/paper-stats.mjs` — zero-dependency Wilson 95% CI, exact two-sided McNemar test, seeded paired bootstrap CI, `xyxy`-default batch scorer, and `verifyPaperMetrics()` verifying Tables 1-4, paired tests, costs ($0.96 training; $1.32 subset / $3.06 full pipelines), and taxonomy conservation.
- `scripts/build_paper.mjs` — regenerates `paper/savvy-paper.html` from `paper/savvy-paper.md`, runs the paper metrics audit (`verifyPaperMetrics()`), and statically validates `paper/main.tex` (braces, environments, math delimiters, tabular column counts, 36 `\bibitem` entries, `\cite` cross-references).
- `scripts/build_arxiv_bundle.mjs` & `paper/ARXIV-CHECKLIST.md` — builds a clean Overleaf/arXiv submission bundle (`dist/arxiv-bundle/` + `dist/arxiv-bundle.tar.gz`) containing only `main.tex`, `00README.XXX` and `figures/` (five PNGs), with SHA-256 checksums and a step-by-step upload checklist.
- `docs/benchmarks.md` — removed stale uncited `"49-62%"` range and linked the new Node.js harness/stats modules.

## Open items / blocked

- **Paired tests awaiting a base re-run.** The base 4 MP full rerun for the paired adaptation test was never started (Modal workspace disabled mid-run), and base ScreenSpot-Pro row files for 1 MP full, 4 MP full, 4 MP subset and 8 MP subset were overwritten by the old result-filename scheme. Pending comparisons: base generic vs adapter full set, base 1 MP vs 4 MP full set, base 4 MP vs 8 MP subset, base vs adapter on the subset. Unblock: restore the Modal workspace; about $0.94 for the base 4 MP full rerun, about $1.85 for four base reruns.
- **Matched-prompt 4 MP adapter not trained.** Training aborted at step 129/150 with no checkpoint when the Modal workspace was disabled (about 1.11 L40S GPU-h, about $2.21). Unblock: restore the workspace and rerun with `--save_steps 50`; expected remaining cost about $1.0.
- **Not run before first submission.** Full-set 8 MP for the second model family (Qwen2.5-VL-7B is subset-only); native-prompt ScreenSpot runs for Qwen3-VL and Qwen2.5-VL; longer generation budget GPU rerun with Thought stripping for UI-TARS native (282/1,272 parse failures at the 256-token cap). Note: Thought stripping is now implemented in `scripts/grounding-prompts.mjs` for the next GPU run.
- **Historical evidence snapshots.** `evidence/P1-STATS-ERROR-TAXONOMY-2026-12-18.md` (Section 1) and `evidence/p1-stats-2026-12-18.json` (`historical_pre_correction_xywh`) record the old xywh ScreenSpot pass and are labelled superseded; they are not used for current claims. Corrected xyxy values and paired tests are independently verified by `scripts/paper-stats.mjs` (`node scripts/build_paper.mjs`).
- **Four base ScreenSpot-Pro rows have only checked-in log aggregates**, not JSON receipts: 1 MP full (0.2581), 52-image 1 MP subset (0.2885; Wilson 95% CI 0.1833-0.4227 filled in Table 2), 4 MP subset (0.4269), 8 MP subset (0.4462), all in `modal/PHASE0-SMOKE.md`. The manuscript states this.
- **Training duration has no machine-readable receipt.** 29 minutes ($0.96 L40S, harmonized across §5.4 and Table 4) comes from the project run notes and is corroborated by checkpoint-240 receipts and step arithmetic; the manuscript states this.
- **`eval.yaml` image count.** `eval.yaml` lists 1,585 images vs 1,581 in receipts (4-image difference unexplained and disclosed).
- **PDF visual check before arXiv upload.** `main.tex` compiles locally to an 18-page `savvy-paper.pdf` with Tectonic 0.17 (19 Dec 2026) and static checks pass via `scripts/build_paper.mjs`, but a page-by-page visual check (tables, figures, references) is still required before arXiv upload.
- **PDF review copy note.** `savvy-paper.html` is regenerated from `savvy-paper.md`; `savvy-paper.pdf` is compiled from `main.tex` with Tectonic 0.17 (18 pages, 19 Dec 2026) after the humanizer prose pass, and `dist/arxiv-bundle.tar.gz` is rebuilt from the same `main.tex`.
- **Evidence files are historical project records.** `paper/evidence/` files are copied from the project record; internal planning-doc names were removed where safe, and they are not part of the submitted manuscript.
## Figures and layout

`paper/figures/figure-1.png` ... `figure-5.png` are rendered from the AI Studio HTML figures and now included in `main.tex` (Figures 1-5). The LaTeX layout is A4 with 1 in margins, 11 pt NewTX serif, a centred 20 pt bold title, a centred author block ("Salik Shah", "Dirgha AI", salik@dirgha.ai and dirgha.ai), a labeled Abstract heading with a 10.2 pt abstract block, numbered 13 pt bold headings, colored hyperlinks, a running header on pages 2+, centred page numbers, booktabs tables, and captions in small bold-label style. `dist/arxiv-bundle.tar.gz` includes `main.tex`, `00README.XXX` and `figures/`.
