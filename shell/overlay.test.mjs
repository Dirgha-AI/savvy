// node --test shell/overlay.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  easeToward,
  cursorTrail,
  rippleFrame,
  placeTooltip,
  highlightBox,
  searchSnippet,
} from './overlay-lib.js';

test('easeToward: endpoints and midpoint', () => {
  assert.equal(easeToward(0, 100, 0.5), 50);
  assert.equal(easeToward(0, 100, 0), 0);
  assert.equal(easeToward(0, 100, 1), 100);
  assert.equal(easeToward(40, 40, 0.3), 40);
});

test('easeToward: factor is clamped to [0, 1]', () => {
  assert.equal(easeToward(10, 20, 2), 20);
  assert.equal(easeToward(10, 20, -3), 10);
});

test('easeToward: monotonic approach never overshoots', () => {
  let value = 0;
  for (let i = 0; i < 20; i += 1) {
    const next = easeToward(value, 100, 0.2);
    assert.ok(next > value, `step ${i} should grow`);
    assert.ok(next < 100, `step ${i} should stay below target`);
    value = next;
  }
});

test('cursorTrail: exact step count, endpoint and bounds', () => {
  const path = cursorTrail({ x: 0, y: 0 }, { x: 100, y: 50 }, 8);
  assert.equal(path.length, 8);
  assert.deepEqual(path.at(-1), { x: 100, y: 50 });
  for (const p of path) {
    assert.ok(p.x >= 0 && p.x <= 100);
    assert.ok(p.y >= 0 && p.y <= 50);
  }
});

test('cursorTrail: progress is monotonic and eased (slow start)', () => {
  const path = cursorTrail({ x: 0, y: 0 }, { x: 100, y: 100 }, 10);
  let last = 0;
  for (const p of path) {
    assert.ok(p.x > last, 'x must advance every step');
    last = p.x;
  }
  // smoothstep is symmetric: the first and last steps are slower than the average.
  assert.ok(path[0].x < 10, 'slow start');
  assert.ok(100 - path.at(-2).x < 10, 'slow landing');
});

test('cursorTrail: steps clamp and identical endpoints', () => {
  assert.equal(cursorTrail({ x: 5, y: 5 }, { x: 9, y: 9 }, 0).length, 1);
  const still = cursorTrail({ x: 7, y: 8 }, { x: 7, y: 8 }, 4);
  for (const p of still) assert.deepEqual(p, { x: 7, y: 8 });
});

test('rippleFrame: clamps and fades out', () => {
  const start = rippleFrame(0);
  assert.equal(start.opacity, 1);
  assert.equal(start.radius, 6);
  assert.deepEqual(rippleFrame(-1), start);
  assert.equal(rippleFrame(1).opacity, 0);
  assert.deepEqual(rippleFrame(4), rippleFrame(1));
});

test('rippleFrame: radius grows and opacity falls monotonically', () => {
  let prev = rippleFrame(0);
  for (let t = 0.1; t <= 1.0001; t += 0.1) {
    const cur = rippleFrame(t);
    assert.ok(cur.radius > prev.radius, 'radius must grow');
    assert.ok(cur.opacity <= prev.opacity, 'opacity must not grow');
    prev = cur;
  }
});

test('placeTooltip: prefers below-right in a roomy viewport', () => {
  const spot = placeTooltip({ x: 100, y: 100, w: 50, h: 20 }, { w: 120, h: 40 }, { w: 800, h: 600 });
  assert.deepEqual(spot, { x: 158, y: 128, flippedX: false, flippedY: false });
});

test('placeTooltip: flips left and above at the edges', () => {
  const right = placeTooltip({ x: 760, y: 100, w: 30, h: 20 }, { w: 120, h: 40 }, { w: 800, h: 600 });
  assert.equal(right.flippedX, true);
  assert.equal(right.x, 760 - 120 - 8);
  const bottom = placeTooltip({ x: 100, y: 560, w: 50, h: 20 }, { w: 120, h: 40 }, { w: 800, h: 600 });
  assert.equal(bottom.flippedY, true);
  assert.equal(bottom.y, 560 - 40 - 8);
});

test('placeTooltip: clamps into a cramped viewport', () => {
  const spot = placeTooltip({ x: 40, y: 20, w: 30, h: 10 }, { w: 80, h: 40 }, { w: 100, h: 60 });
  assert.ok(spot.x >= 8 && spot.x + 80 <= 92, `x within margins, got ${spot.x}`);
  assert.ok(spot.y >= 8 && spot.y + 40 <= 52, `y within margins, got ${spot.y}`);
});

test('highlightBox: rounded path around a padded rect', () => {
  const d = highlightBox({ x: 10, y: 20, w: 100, h: 40 }, 5);
  assert.match(d, /^M 17 15 /);
  assert.ok(d.includes('H 103'));
  assert.ok(d.includes('A 12 12'));
  assert.ok(d.endsWith('Z'));
  assert.equal((d.match(/A /g) || []).length, 4);
});

test('highlightBox: pad zero and radius clamp for small rects', () => {
  const d = highlightBox({ x: 0, y: 0, w: 20, h: 10 }, 0);
  assert.match(d, /^M 5 0 /);
  assert.ok(d.includes('A 5 5'));
  assert.ok(d.includes('H 15'));
});

test('highlightBox: negative sizes are normalised', () => {
  assert.equal(
    highlightBox({ x: 110, y: 60, w: -100, h: -40 }, 4),
    highlightBox({ x: 10, y: 20, w: 100, h: 40 }, 4),
  );
  assert.equal(highlightBox({ x: 0, y: 0, w: -4, h: -2 }, 0), highlightBox({ x: -4, y: -2, w: 4, h: 2 }, 0));
});

const INDEX = [
  { ref: 1, name: 'Search field', purpose: 'Finds the search input on the page' },
  { ref: 2, name: 'Save button', purpose: 'Saves the current search query and closes the dialog' },
  { ref: 3, name: 'Settings', purpose: 'Opens preferences' },
  { ref: 4, name: 'Search', purpose: 'Runs a web search in a new tab' },
];

test('searchSnippet: exact name beats token matches', () => {
  const rows = searchSnippet(INDEX, 'Search', 10);
  assert.equal(rows[0].ref, 4);
  assert.equal(rows[0].score, 3);
  const rest = rows.slice(1);
  assert.deepEqual(rest.map((r) => r.ref), [1, 2]);
  for (const row of rest) assert.equal(row.score, 2);
});

test('searchSnippet: all tokens 2, any token 1, misses dropped', () => {
  const all = searchSnippet(INDEX, 'search query', 10);
  assert.equal(all[0].ref, 2);
  assert.equal(all[0].score, 2);
  assert.ok(all.slice(1).every((r) => r.score === 1));
  const any = searchSnippet(INDEX, 'zzz settings', 10);
  assert.deepEqual(any.map((r) => [r.ref, r.score]), [[3, 1]]);
  assert.deepEqual(searchSnippet(INDEX, 'nonexistent', 10), []);
});

test('searchSnippet: empty query, whitespace query and zero limit', () => {
  assert.deepEqual(searchSnippet(INDEX, '', 10), []);
  assert.deepEqual(searchSnippet(INDEX, '   ', 10), []);
  assert.deepEqual(searchSnippet(INDEX, 'search', 0), []);
});

test('searchSnippet: limit caps results', () => {
  assert.equal(searchSnippet(INDEX, 'search', 2).length, 2);
  assert.equal(searchSnippet(INDEX, 'search', 99).length, 3);
});

test('searchSnippet: case-insensitive and stable on ties', () => {
  assert.deepEqual(searchSnippet(INDEX, 'SEARCH', 10), searchSnippet(INDEX, 'search', 10));
  const rows = searchSnippet(INDEX, 'search', 10);
  const tied = rows.filter((r) => r.score === 2).map((r) => r.ref);
  assert.deepEqual(tied, [...tied].sort((a, b) => a - b));
});

test('searchSnippet: snippet is name plus purpose trimmed to 80 chars', () => {
  const long = 'x'.repeat(200);
  const [row] = searchSnippet([{ ref: 9, name: 'Long entry', purpose: long }], 'long');
  assert.ok(row.snippet.startsWith('Long entry \u2014 '));
  const purposePart = row.snippet.slice('Long entry \u2014 '.length);
  assert.equal(purposePart.length, 80);
  assert.ok(purposePart.endsWith('\u2026'));
  const [short] = searchSnippet([{ ref: 9, name: 'Short', purpose: 'Does a thing' }], 'short');
  assert.equal(short.snippet, 'Short \u2014 Does a thing');
});

test('searchSnippet: tolerates a malformed index', () => {
  assert.deepEqual(searchSnippet(null, 'search'), []);
  assert.deepEqual(searchSnippet([null, 'bad', { ref: 1 }], 'anything'), []);
  assert.deepEqual(searchSnippet([{ ref: 1, name: 'Only name' }], 'only'), [
    { ref: 1, name: 'Only name', score: 2, snippet: 'Only name' },
  ]);
});
