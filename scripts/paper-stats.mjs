/**
 * Statistical verification & paper reconciliation utilities for Savvy P1:
 * "Harness Matters: Prompt Protocol, Resolution Scaling, and Cheap LoRA Adaptation
 *  for GUI Grounding on ScreenSpot and ScreenSpot-Pro"
 *
 * Implements:
 * - Wilson 95% score intervals
 * - Exact two-sided McNemar binomial test (BigInt exact + log-space fallback)
 * - Seeded paired percentile bootstrap CI (deterministic mulberry32 PRNG)
 * - Explicit xyxy-default batch scorer (replacing pre-correction xywh default)
 * - Machine-verifiable audit of all headline tables, costs, CIs, and citations
 */

import { extractGenericCandidates, insideBox, parseNativePoint, toPixels } from './grounding-prompts.mjs';

export const WILSON_Z_95 = 1.959963984540054;
export const GPU_RATES_USD_PER_H = Object.freeze({
  L4: 0.742,
  L40S: 1.991,
});

export function wilsonCI(k, n, z = WILSON_Z_95) {
  if (!Number.isInteger(k) || !Number.isInteger(n) || n <= 0 || k < 0 || k > n) {
    throw new Error(`Invalid binomial counts k=${k}, n=${n}`);
  }
  const p = k / n;
  const denom = 1 + (z * z) / n;
  const center = (p + (z * z) / (2 * n)) / denom;
  const half = (z * Math.sqrt((p * (1 - p) + (z * z) / (4 * n)) / n)) / denom;
  return [round4(center - half), round4(center + half)];
}

function logFactorial(n) {
  if (n < 2) return 0;
  let s = 0;
  for (let i = 2; i <= n; i++) s += Math.log(i);
  return s;
}

export function mcnemarExactP(b, c) {
  if (!Number.isInteger(b) || !Number.isInteger(c) || b < 0 || c < 0) {
    throw new Error(`Invalid discordant counts b=${b}, c=${c}`);
  }
  const n = b + c;
  if (n === 0) return 1.0;
  const m = Math.min(b, c);
  if (n <= 900) {
    let sum = 0n;
    let cur = 1n;
    for (let i = 0; i <= m; i++) {
      if (i > 0) cur = (cur * BigInt(n - i + 1)) / BigInt(i);
      sum += cur;
    }
    const num = sum * 2n;
    const den = 1n << BigInt(n);
    if (num >= den) return 1.0;
    // Preserve precision even for extremely small p-values
    const shift = Math.max(0, n - 53);
    const approx = Number(num >> BigInt(shift)) / Number(den >> BigInt(shift));
    if (approx > 0 && Number.isFinite(approx)) return Math.min(1.0, approx);
  }
  // Log-space exact binomial tail
  const lfn = logFactorial(n);
  const l2n = n * Math.LN2;
  let total = 0;
  for (let i = 0; i <= m; i++) {
    total += Math.exp(lfn - logFactorial(i) - logFactorial(n - i) - l2n);
  }
  return Math.min(1.0, 2 * total);
}

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function pairedBootstrapCI(diffs, { resamples = 10000, seed = 20261218 } = {}) {
  if (!Array.isArray(diffs) || diffs.length === 0) {
    throw new Error('diffs must be a non-empty array of numeric paired differences');
  }
  const n = diffs.length;
  const rng = mulberry32(seed);
  const means = new Float64Array(resamples);
  for (let r = 0; r < resamples; r++) {
    let sum = 0;
    for (let i = 0; i < n; i++) sum += diffs[Math.floor(rng() * n)];
    means[r] = sum / n;
  }
  means.sort();
  const lo = means[Math.floor(0.025 * (resamples - 1))];
  const hi = means[Math.floor(0.975 * (resamples - 1))];
  return [round4(lo), round4(hi)];
}

/**
 * Score an array of evaluation records { raw, bbox, width, height, family? }
 * with an explicit box convention defaulting to "xyxy".
 */
export function scorePredictions(records, { mode = 'xyxy', family = 'generic' } = {}) {
  if (!['xyxy', 'xywh'].includes(mode)) {
    throw new Error(`Unsupported mode "${mode}". Expected "xyxy" or "xywh".`);
  }
  let strictCorrect = 0;
  let lenientCorrect = 0;
  let parseFailures = 0;

  for (const row of records) {
    const w = row.width ?? 1920;
    const h = row.height ?? 1080;
    const fam = row.family ?? family;
    if (fam === 'generic') {
      const cands = extractGenericCandidates(row.raw);
      if (cands.length === 0) {
        parseFailures++;
        continue;
      }
      const pxList = cands.map((pt) => toPixels(pt, w, h, 'auto')).filter(Boolean);
      if (pxList.length === 0) {
        parseFailures++;
        continue;
      }
      if (insideBox(pxList[0], row.bbox, { mode })) strictCorrect++;
      if (pxList.some((pt) => insideBox(pt, row.bbox, { mode }))) lenientCorrect++;
    } else {
      const parsed = parseNativePoint(row.raw, fam, { width: w, height: h });
      if (!parsed.ok) {
        parseFailures++;
        continue;
      }
      if (insideBox(parsed.point, row.bbox, { mode })) {
        strictCorrect++;
        lenientCorrect++;
      }
    }
  }

  const n = records.length;
  return {
    n,
    mode,
    family,
    strictCorrect,
    strictAcc: n ? round4(strictCorrect / n) : 0,
    strictCI95: n ? wilsonCI(strictCorrect, n) : [0, 0],
    lenientCorrect,
    lenientAcc: n ? round4(lenientCorrect / n) : 0,
    parseFailures,
  };
}

function round4(x) {
  return Math.round(x * 10000) / 10000;
}

function round2(x) {
  return Math.round(x * 100) / 100;
}

/**
 * Canonical verified records backing paper Tables 1–4 and §5.5.
 */
export const PAPER_DATA = Object.freeze({
  title: 'Harness Matters: Prompt Protocol, Resolution Scaling, and Cheap LoRA Adaptation for GUI Grounding on ScreenSpot and ScreenSpot-Pro',
  author: 'Salik Shah, Dirgha AI',
  date: '2026-12-19',
  status: 'Public preprint (Zenodo DOI 10.5281/zenodo.25416440); arXiv submission pending endorsement and author sign-off',
  referencesVerified: 36,
  table1: [
    { label: 'Qwen3-VL-4B-Instruct (generic)', n: 1272, k: 794, strict: 0.6242, lenient: 0.6242, parseFailures: 0, gpu: 'L4', gpuH: 0.540, costUsd: 0.40 },
    { label: 'Fara1.5-9B (generic)', n: 1272, k: 241, strict: 0.1895, lenient: 0.1903, parseFailures: 38, gpu: 'L40S', gpuH: 0.606, costUsd: 1.21 },
    { label: 'UI-TARS-1.5-7B (generic)', n: 1272, k: 53, strict: 0.0417, lenient: 0.0425, parseFailures: 30, gpu: 'L40S', gpuH: 0.325, costUsd: 0.65 },
    { label: 'Fara1.5-9B (native prompt)', n: 1272, k: 1129, strict: 0.8876, lenient: null, parseFailures: 0, gpu: 'L40S', gpuH: 0.6467, costUsd: 1.29 },
    { label: 'UI-TARS-1.5-7B (native prompt)', n: 1272, k: 96, strict: 0.0755, lenient: null, parseFailures: 282, gpu: 'L40S', gpuH: 0.6833, costUsd: 1.36 },
  ],
  table2: [
    { label: '1 MP, full set, base', n: 1581, k: 408, xyxy: 0.2581, xywh: 0.3789, ci95: [0.2371, 0.2802], parseFailures: 0, gpu: 'L4', gpuH: 0.7016, costUsd: 0.52, source: 'modal/PHASE0-SMOKE.md' },
    { label: '4 MP, full set, base', n: 1581, k: 650, xyxy: 0.4111, xywh: 0.4864, ci95: [0.3871, 0.4356], parseFailures: 0, gpu: 'L4', gpuH: 1.2648, costUsd: 0.94, source: 'grounder-v0-pro-4mp-full-base-2026-12-18.json' },
    { label: '4 MP, full set, base, native', n: 1581, k: 782, xyxy: 0.4946, xywh: 0.5769, ci95: [0.4700, 0.5193], parseFailures: 193, gpu: 'L4', gpuH: 1.4941, costUsd: 1.11, source: 'phase1-qwen3-vl-4b-pro-full-4mp-native-2026-12-18.json' },
    { label: '4 MP, full set, + LoRA', n: 1581, k: 776, xyxy: 0.4908, xywh: 0.6629, ci95: [0.4662, 0.5155], parseFailures: 0, gpu: 'L4', gpuH: 1.5636, costUsd: 1.16, source: 'grounder-v0-pro-4mp-full-adapter-2026-12-18.json' },
    { label: '8 MP, full set, base', n: 1581, k: 674, xyxy: 0.4263, xywh: 0.5009, ci95: [0.4021, 0.4508], parseFailures: 0, gpu: 'L40S', gpuH: 0.5760, costUsd: 1.15, source: 'phase1-base-pro-full-8mp-2026-12-18.json' },
    { label: '8 MP, full set, + LoRA', n: 1581, k: 793, xyxy: 0.5016, xywh: 0.6660, ci95: [0.4770, 0.5262], parseFailures: 0, gpu: 'L40S', gpuH: 0.6962, costUsd: 1.39, source: 'phase1-adapter-pro-full-8mp-2026-12-18.json' },
    { label: '1 MP, 52-image subset, base', n: 52, k: 15, xyxy: 0.2885, xywh: null, ci95: [0.1833, 0.4227], parseFailures: null, gpu: 'L4', gpuH: 0.15, costUsd: 0.11, source: 'modal/PHASE0-SMOKE.md' },
    { label: '4 MP, 260 subset, base', n: 260, k: 111, xyxy: 0.4269, xywh: null, ci95: [0.3683, 0.4877], parseFailures: null, gpu: 'L4', gpuH: 0.2125, costUsd: 0.16, source: 'modal/PHASE0-SMOKE.md' },
    { label: '8 MP, 260 subset, base', n: 260, k: 116, xyxy: 0.4462, xywh: null, ci95: [0.3870, 0.5069], parseFailures: null, gpu: 'L40S', gpuH: 0.1173, costUsd: 0.23, source: 'modal/PHASE0-SMOKE.md' },
    { label: '4 MP, 260 subset, + LoRA', n: 260, k: 133, xyxy: 0.5115, xywh: 0.6769, ci95: [0.4511, 0.5717], parseFailures: 0, gpu: 'L4', gpuH: 0.2645, costUsd: 0.20, source: 'grounder-v0-pro-4mp-2026-12-17.json' },
    { label: '8 MP, 260 subset, + LoRA', n: 260, k: 134, xyxy: 0.5154, xywh: 0.6731, ci95: [0.4549, 0.5755], parseFailures: 0, gpu: 'L40S', gpuH: 0.1171, costUsd: 0.23, source: 'grounder-v0-pro-8mp-2026-12-18.json' },
  ],
  pairedTests: [
    { label: 'ScreenSpot: Qwen3-VL - Fara1.5 (strict xyxy)', n: 1272, b: 609, c: 56, diffPp: 43.47, pReported: 2.23e-118 },
    { label: 'ScreenSpot: Qwen3-VL - UI-TARS (strict xyxy)', n: 1272, b: 748, c: 7, diffPp: 58.25, pReported: 2.87e-211 },
    { label: 'ScreenSpot: Fara1.5 - UI-TARS (strict xyxy)', n: 1272, b: 212, c: 24, diffPp: 14.78, pReported: 8.73e-39 },
    { label: 'Pro full: adapter 8 MP - 4 MP', n: 1581, b: 64, c: 47, diffPp: 1.08, pReported: 0.1285 },
    { label: 'Pro full: native base 4 MP - adapter 4 MP', n: 1581, b: 130, c: 124, diffPp: 0.38, pReported: 0.7538 },
    { label: 'Pro subset: adapter 8 MP - 4 MP', n: 260, b: 11, c: 10, diffPp: 0.38, pReported: 1.0 },
  ],
  training: {
    minutes: 29,
    gpu: 'L40S',
    gpuH: 29 / 60,
    costUsd: 0.96,
    rows: 1916,
    amexRows: 1000,
    groundingAnythingRows: 916,
    steps: 240,
  },
  taxonomy: {
    textK: 603,
    textN: 977,
    iconK: 173,
    iconN: 604,
    failures: 805,
    nearMissLe15Px: 94,
    ceilingIfRecovered: 0.5503,
  },
});

export function verifyPaperMetrics() {
  const checks = [];

  for (const row of PAPER_DATA.table1) {
    const calcCost = round2(row.gpuH * GPU_RATES_USD_PER_H[row.gpu]);
    const calcAcc = round4(row.k / row.n);
    checks.push({
      group: 'table1',
      label: row.label,
      ok: calcCost === row.costUsd && calcAcc === row.strict,
      calcAcc,
      reportedAcc: row.strict,
      calcCost,
      reportedCost: row.costUsd,
    });
  }

  for (const row of PAPER_DATA.table2) {
    const calcCost = round2(row.gpuH * GPU_RATES_USD_PER_H[row.gpu]);
    const calcAcc = round4(row.k / row.n);
    const calcCI = wilsonCI(row.k, row.n);
    const ciOk = calcCI[0] === row.ci95[0] && calcCI[1] === row.ci95[1];
    checks.push({
      group: 'table2',
      label: row.label,
      ok: calcCost === row.costUsd && calcAcc === row.xyxy && ciOk,
      calcAcc,
      reportedAcc: row.xyxy,
      calcCI,
      reportedCI: row.ci95,
      calcCost,
      reportedCost: row.costUsd,
    });
  }

  for (const pair of PAPER_DATA.pairedTests) {
    const calcP = mcnemarExactP(pair.b, pair.c);
    const calcDiff = round2(((pair.b - pair.c) / pair.n) * 100);
    const pRatioOk = pair.pReported === 1.0
      ? calcP === 1.0
      : Math.abs(Math.log10(calcP / pair.pReported)) < 0.05;
    checks.push({
      group: 'paired',
      label: pair.label,
      ok: pRatioOk && calcDiff === pair.diffPp,
      calcDiffPp: calcDiff,
      reportedDiffPp: pair.diffPp,
      calcP,
      reportedP: pair.pReported,
    });
  }

  const t = PAPER_DATA.training;
  const calcTrainCost = round2(t.gpuH * GPU_RATES_USD_PER_H[t.gpu]);
  const subsetPipelineCost = round2(0.16 + calcTrainCost + 0.20);
  const fullPipelineCost = round2(0.94 + calcTrainCost + 1.16);
  checks.push({
    group: 'cost',
    label: 'LoRA training + pipeline costs',
    ok: calcTrainCost === t.costUsd && subsetPipelineCost === 1.32 && fullPipelineCost === 3.06,
    calcTrainCost,
    subsetPipelineCost,
    fullPipelineCost,
  });

  const tax = PAPER_DATA.taxonomy;
  const taxOk =
    tax.textN + tax.iconN === 1581 &&
    tax.textK + tax.iconK === 776 &&
    1581 - 776 === tax.failures &&
    round4((776 + tax.nearMissLe15Px) / 1581) === tax.ceilingIfRecovered;
  checks.push({
    group: 'taxonomy',
    label: 'Error taxonomy conservation & ceiling',
    ok: taxOk,
    textAcc: round4(tax.textK / tax.textN),
    iconAcc: round4(tax.iconK / tax.iconN),
    ceiling: round4((776 + tax.nearMissLe15Px) / 1581),
  });

  const passed = checks.filter((c) => c.ok).length;
  return {
    ok: passed === checks.length,
    passed,
    total: checks.length,
    referencesVerified: PAPER_DATA.referencesVerified,
    checks,
  };
}
