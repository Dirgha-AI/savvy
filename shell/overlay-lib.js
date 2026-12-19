// Pure geometry, easing and ranking helpers for the Savvy overlay.
// ESM only: no DOM access, no dependencies. shell/overlay.html inlines the same
// maths (module imports are blocked when the page runs from file://) and
// shell/overlay.test.mjs exercises every export with `node --test`.

function number(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function clamp01(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(0, n));
}

function round(value) {
  return Math.round(value * 1000) / 1000;
}

/** One easing step from `current` toward `target`; `factor` is clamped to [0, 1]. */
export function easeToward(current, target, factor) {
  const from = number(current);
  const to = number(target, from);
  return from + (to - from) * clamp01(factor);
}

/**
 * Interpolated glide path from `from` to `to` ({x, y} points).
 * Returns exactly `steps` points: the first just after `from`, the last exactly `to`,
 * spaced with smoothstep easing so the cursor accelerates and settles.
 */
export function cursorTrail(from, to, steps) {
  const count = Math.max(1, Math.floor(number(steps, 1)));
  const x0 = number(from && from.x);
  const y0 = number(from && from.y);
  const x1 = number(to && to.x, x0);
  const y1 = number(to && to.y, y0);
  const path = [];
  for (let i = 1; i <= count; i += 1) {
    const t = i / count;
    const eased = t * t * (3 - 2 * t);
    path.push({ x: x0 + (x1 - x0) * eased, y: y0 + (y1 - y0) * eased });
  }
  return path;
}

/** Click ripple at time `t` in [0, 1]: expanding radius, fading opacity. */
export function rippleFrame(t) {
  const p = clamp01(t);
  const eased = 1 - (1 - p) * (1 - p);
  return {
    radius: 6 + 30 * eased,
    opacity: 1 - p,
  };
}

const TOOLTIP_GAP = 8;
const TOOLTIP_MARGIN = 8;

/**
 * Clamped tooltip placement for an anchor rect ({x, y, w, h}), a tooltip size
 * ({w, h}) and the viewport ({w, h}). Prefers below-right of the anchor, flips
 * above/left when it would leave the viewport, then clamps to the margin.
 */
export function placeTooltip(anchor, tipSize, viewport) {
  const ax = number(anchor && anchor.x);
  const ay = number(anchor && anchor.y);
  const aw = number(anchor && anchor.w);
  const ah = number(anchor && anchor.h);
  const tw = Math.max(0, number(tipSize && tipSize.w));
  const th = Math.max(0, number(tipSize && tipSize.h));
  const vw = Math.max(1, number(viewport && viewport.w, 1));
  const vh = Math.max(1, number(viewport && viewport.h, 1));

  let x = ax + aw + TOOLTIP_GAP;
  let flippedX = false;
  if (x + tw > vw - TOOLTIP_MARGIN) {
    x = ax - tw - TOOLTIP_GAP;
    flippedX = true;
  }
  x = Math.min(Math.max(TOOLTIP_MARGIN, x), Math.max(TOOLTIP_MARGIN, vw - tw - TOOLTIP_MARGIN));

  let y = ay + ah + TOOLTIP_GAP;
  let flippedY = false;
  if (y + th > vh - TOOLTIP_MARGIN) {
    y = ay - th - TOOLTIP_GAP;
    flippedY = true;
  }
  y = Math.min(Math.max(TOOLTIP_MARGIN, y), Math.max(TOOLTIP_MARGIN, vh - th - TOOLTIP_MARGIN));

  return { x, y, flippedX, flippedY };
}

/**
 * SVG path data for a rounded rectangle circling `rect` ({x, y, w, h}) expanded
 * by `pad` on every side. Negative widths/heights are normalised. Suitable for
 * both an SVG `d` attribute and `new Path2D(d)` on a canvas.
 */
export function highlightBox(rect, pad = 0) {
  const x0 = number(rect && rect.x);
  const y0 = number(rect && rect.y);
  const w0 = number(rect && rect.w);
  const h0 = number(rect && rect.h);
  const p = Math.max(0, number(pad));
  const x = (w0 < 0 ? x0 + w0 : x0) - p;
  const y = (h0 < 0 ? y0 + h0 : y0) - p;
  const w = Math.abs(w0) + p * 2;
  const h = Math.abs(h0) + p * 2;
  const r = Math.max(0, Math.min(12, w / 2, h / 2));
  if (r === 0) {
    return `M ${round(x)} ${round(y)} H ${round(x + w)} V ${round(y + h)} H ${round(x)} Z`;
  }
  return [
    `M ${round(x + r)} ${round(y)}`,
    `H ${round(x + w - r)}`,
    `A ${round(r)} ${round(r)} 0 0 1 ${round(x + w)} ${round(y + r)}`,
    `V ${round(y + h - r)}`,
    `A ${round(r)} ${round(r)} 0 0 1 ${round(x + w - r)} ${round(y + h)}`,
    `H ${round(x + r)}`,
    `A ${round(r)} ${round(r)} 0 0 1 ${round(x)} ${round(y + h - r)}`,
    `V ${round(y + r)}`,
    `A ${round(r)} ${round(r)} 0 0 1 ${round(x + r)} ${round(y)}`,
    'Z',
  ].join(' ');
}

const SNIPPET_PURPOSE_MAX = 80;

function trimmedPurpose(purpose) {
  const text = String(purpose == null ? '' : purpose).replace(/\s+/g, ' ').trim();
  if (text.length <= SNIPPET_PURPOSE_MAX) return text;
  return `${text.slice(0, SNIPPET_PURPOSE_MAX - 1).trimEnd()}\u2026`;
}

/**
 * Rank `index` entries ([{ref, name, purpose}]) against a query.
 * Scores: exact name match 3, every query token present 2, any token 1.
 * Returns [{ref, name, score, snippet}] best-first (stable on ties), capped at
 * `limit` (default 5). Empty queries and zero limits return [].
 * Snippet = name plus the purpose trimmed to 80 characters.
 */
export function searchSnippet(index, query, limit) {
  const entries = Array.isArray(index) ? index : [];
  const q = String(query == null ? '' : query).trim().toLowerCase();
  const max = Math.max(0, Math.floor(number(limit == null ? 5 : limit)));
  if (!q || max === 0) return [];
  const tokens = q.split(/\s+/).filter(Boolean);

  const hits = [];
  entries.forEach((entry, order) => {
    if (!entry || typeof entry !== 'object') return;
    const name = String(entry.name == null ? '' : entry.name);
    const purpose = String(entry.purpose == null ? '' : entry.purpose);
    const haystack = `${name} ${purpose}`.toLowerCase();
    let score = 0;
    if (name.trim().toLowerCase() === q) score = 3;
    else if (tokens.every((token) => haystack.includes(token))) score = 2;
    else if (tokens.some((token) => haystack.includes(token))) score = 1;
    if (score === 0) return;
    hits.push({ entry, order, score, name });
  });

  hits.sort((a, b) => b.score - a.score || a.order - b.order);
  return hits.slice(0, max).map(({ entry, score, name }) => {
    const purpose = trimmedPurpose(entry.purpose);
    return {
      ref: entry.ref,
      name,
      score,
      snippet: purpose ? `${name} \u2014 ${purpose}` : name,
    };
  });
}
