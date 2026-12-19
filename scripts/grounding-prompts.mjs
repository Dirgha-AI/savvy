/**
 * Multi-family grounding prompt builder, native output parser, and box scorer.
 * Zero-dependency ESM module for Savvy's evaluation harness.
 *
 * Key hardening over the historical snapshot:
 * - Bounding-box containment defaults explicitly to "xyxy" (never silently "xywh").
 * - UI-TARS native parser strips preceding "Thought:" reasoning blocks before
 *   extracting click(start_box=...), resolving truncation/noise parse errors.
 * - Qwen3-VL / Fara1.5 native parsers accept [0, 1000] normalized coords;
 *   Qwen2.5-VL accepts absolute pixel point_2d coords.
 */

export const SUPPORTED_FAMILIES = Object.freeze([
  'generic',
  'qwen3-vl',
  'qwen2.5-vl',
  'fara1.5',
  'ui-tars-1.5',
]);

export function modelFamily(modelId = '') {
  const id = String(modelId).toLowerCase();
  if (id.includes('qwen3-vl') || id.includes('qwen3_vl')) return 'qwen3-vl';
  if (id.includes('qwen2.5-vl') || id.includes('qwen2_5_vl')) return 'qwen2.5-vl';
  if (id.includes('fara')) return 'fara1.5';
  if (id.includes('ui-tars') || id.includes('uitars')) return 'ui-tars-1.5';
  return 'generic';
}

export function buildPrompt(instruction, family = 'generic') {
  const clean = String(instruction ?? '').trim();
  switch (family) {
    case 'qwen3-vl':
      return `Locate "${clean}" on the screenshot. Reply with JSON {"point_2d": [x, y]} using normalized [0, 1000] coordinates.`;
    case 'qwen2.5-vl':
      return `Locate "${clean}" on the screenshot. Reply with JSON {"point_2d": [x, y]} using absolute pixel coordinates.`;
    case 'fara1.5':
      return `Click on "${clean}". Emit a tool call with left_click(x, y) in [0, 1000] display coordinates.`;
    case 'ui-tars-1.5':
      return `Click on "${clean}". Output Action: click(start_box='(x,y)') using [0, 1000] coordinates.`;
    case 'generic':
    default:
      return `Click on the ${clean}. Reply with ONLY a JSON object {"x": <0-1>, "y": <0-1>} giving the click point in normalized coordinates.`;
  }
}

/**
 * Strip UI-TARS "Thought: ..." / <think>...</think> reasoning preamble before parsing.
 */
export function stripReasoning(raw) {
  let text = String(raw ?? '');
  text = text.replace(/<think>[\s\S]*?<\/think>/gi, ' ');
  const actionIdx = text.search(/\bAction\s*:/i);
  if (actionIdx >= 0) {
    text = text.slice(actionIdx);
  } else {
    const thoughtIdx = text.search(/\bThought\s*:/i);
    if (thoughtIdx >= 0) {
      const clickIdx = text.search(/\b(?:click|left_click|double_click|right_click)\s*\(/i);
      if (clickIdx > thoughtIdx) text = text.slice(clickIdx);
    }
  }
  return text.trim();
}

function parseNumberPair(str) {
  const nums = String(str).match(/-?\d+(?:\.\d+)?/g);
  if (!nums || nums.length < 2) return null;
  const x = Number(nums[0]);
  const y = Number(nums[1]);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return { x, y };
}

/**
 * Extract candidate points from generic JSON replies (handles mixed string forms
 * like {"x": "344,221", "y": "0.5"} as documented in Section 3.3 of the paper).
 */
export function extractGenericCandidates(raw) {
  const text = String(raw ?? '');
  const candidates = [];

  // 1. Innermost JSON-like objects
  const objRe = /\{[^{}]*\}/g;
  let m;
  while ((m = objRe.exec(text)) !== null) {
    const block = m[0];
    try {
      const parsed = JSON.parse(block);
      if (parsed && typeof parsed === 'object' && 'x' in parsed && 'y' in parsed) {
        if (typeof parsed.x === 'string' && parsed.x.includes(',')) {
          const pair = parseNumberPair(parsed.x);
          if (pair) {
            candidates.push(pair);
            continue;
          }
        }
        const x = Number(parsed.x);
        const y = Number(parsed.y);
        if (Number.isFinite(x) && Number.isFinite(y)) {
          candidates.push({ x, y });
          continue;
        }
      }
      if (parsed && Array.isArray(parsed.point_2d) && parsed.point_2d.length >= 2) {
        const x = Number(parsed.point_2d[0]);
        const y = Number(parsed.point_2d[1]);
        if (Number.isFinite(x) && Number.isFinite(y)) {
          candidates.push({ x, y });
          continue;
        }
      }
    } catch {
      // Fall through to loose regex extraction
    }
    const xyRe = /"x"\s*:\s*"?(-?\d+(?:\.\d+)?)(?:\s*,\s*(-?\d+(?:\.\d+)?))?"?\s*,\s*"y"\s*:\s*"?(-?\d+(?:\.\d+)?)"?/i;
    const xm = block.match(xyRe);
    if (xm) {
      if (xm[2] !== undefined) {
        candidates.push({ x: Number(xm[1]), y: Number(xm[2]) });
      } else {
        candidates.push({ x: Number(xm[1]), y: Number(xm[3]) });
      }
    }
  }

  // 2. Fallback: consecutive number pairs in raw text
  if (candidates.length === 0) {
    const pairRe = /(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)/g;
    while ((m = pairRe.exec(text)) !== null) {
      const x = Number(m[1]);
      const y = Number(m[2]);
      if (Number.isFinite(x) && Number.isFinite(y)) candidates.push({ x, y });
    }
  }

  return candidates;
}

/**
 * Normalize a parsed coordinate point into absolute pixel space for an image of (width, height).
 */
export function toPixels(point, width = 1920, height = 1080, scale = 'auto') {
  if (!point || !Number.isFinite(point.x) || !Number.isFinite(point.y)) return null;
  if (scale === 'norm1') return { x: point.x * width, y: point.y * height, scale: 'norm1' };
  if (scale === 'norm1000') return { x: (point.x / 1000) * width, y: (point.y / 1000) * height, scale: 'norm1000' };
  if (scale === 'px') return { x: point.x, y: point.y, scale: 'px' };

  // Auto scale (matches Section 3.3 documentation)
  if (point.x >= 0 && point.x <= 1 && point.y >= 0 && point.y <= 1) {
    return { x: point.x * width, y: point.y * height, scale: 'norm1' };
  }
  if (
    point.x >= 0 && point.x <= 1000 &&
    point.y >= 0 && point.y <= 1000 &&
    (point.x > width || point.y > height)
  ) {
    return { x: (point.x / 1000) * width, y: (point.y / 1000) * height, scale: 'norm1000' };
  }
  return { x: point.x, y: point.y, scale: 'px' };
}

/**
 * Parse a model reply according to its family-specific native protocol.
 * Returns { ok, family, point, rawPoint, scale, reasonedStripped, reason }.
 */
export function parseNativePoint(raw, family = 'generic', { width = 1920, height = 1080 } = {}) {
  const fam = SUPPORTED_FAMILIES.includes(family) ? family : modelFamily(family);
  const original = String(raw ?? '');

  if (fam === 'ui-tars-1.5') {
    const cleaned = stripReasoning(original);
    const hadReasoning = cleaned.length < original.trim().length;
    const boxMatch = cleaned.match(/start_box\s*=\s*['"]?\s*[\(\[]\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)/i)
      || cleaned.match(/(?:click|left_click)\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)/i);
    if (!boxMatch) {
      return { ok: false, family: fam, point: null, rawPoint: null, scale: 'norm1000', reasoningStripped: hadReasoning, reason: 'no click(start_box=...) match' };
    }
    const rawPoint = { x: Number(boxMatch[1]), y: Number(boxMatch[2]) };
    const point = toPixels(rawPoint, width, height, 'norm1000');
    return { ok: true, family: fam, point, rawPoint, scale: 'norm1000', reasoningStripped: hadReasoning, reason: null };
  }

  if (fam === 'fara1.5') {
    const m = original.match(/left_click[^0-9-]*(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)/i)
      || original.match(/"coordinate"\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]/i);
    if (!m) {
      return { ok: false, family: fam, point: null, rawPoint: null, scale: 'norm1000', reasoningStripped: false, reason: 'no left_click coordinate match' };
    }
    const rawPoint = { x: Number(m[1]), y: Number(m[2]) };
    const point = toPixels(rawPoint, width, height, 'norm1000');
    return { ok: true, family: fam, point, rawPoint, scale: 'norm1000', reasoningStripped: false, reason: null };
  }

  if (fam === 'qwen3-vl' || fam === 'qwen2.5-vl') {
    const scale = fam === 'qwen3-vl' ? 'norm1000' : 'px';
    const pm = original.match(/"point_2d"\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]/i);
    if (pm) {
      const rawPoint = { x: Number(pm[1]), y: Number(pm[2]) };
      const point = toPixels(rawPoint, width, height, scale);
      return { ok: true, family: fam, point, rawPoint, scale, reasoningStripped: false, reason: null };
    }
    const cands = extractGenericCandidates(original);
    if (cands.length === 0) {
      return { ok: false, family: fam, point: null, rawPoint: null, scale, reasoningStripped: false, reason: 'no point_2d or numeric pair found' };
    }
    const rawPoint = cands[0];
    const point = toPixels(rawPoint, width, height, scale);
    return { ok: true, family: fam, point, rawPoint, scale, reasoningStripped: false, reason: null };
  }

  // Generic JSON mode
  const cands = extractGenericCandidates(original);
  if (cands.length === 0) {
    return { ok: false, family: 'generic', point: null, rawPoint: null, scale: 'auto', reasoningStripped: false, reason: 'no parseable candidate point' };
  }
  const rawPoint = cands[0];
  const px = toPixels(rawPoint, width, height, 'auto');
  return { ok: true, family: 'generic', point: px, rawPoint, scale: px.scale, candidates: cands, reasoningStripped: false, reason: null };
}

/**
 * Check if a click point lies inside a bounding box.
 * Defaults explicitly to mode = "xyxy" (fail closed on unknown mode).
 */
export function insideBox(point, bbox, { mode = 'xyxy' } = {}) {
  if (!point || !Array.isArray(bbox) || bbox.length !== 4) return false;
  const { x, y } = point;
  const [a, b, c, d] = bbox.map(Number);
  if (![x, y, a, b, c, d].every(Number.isFinite)) return false;

  if (mode === 'xyxy') {
    const x1 = Math.min(a, c);
    const y1 = Math.min(b, d);
    const x2 = Math.max(a, c);
    const y2 = Math.max(b, d);
    return x >= x1 && x <= x2 && y >= y1 && y <= y2;
  }
  if (mode === 'xywh') {
    if (c < 0 || d < 0) return false;
    return x >= a && x <= a + c && y >= b && y <= b + d;
  }
  throw new Error(`Unsupported bbox mode "${mode}". Use "xyxy" or "xywh".`);
}
