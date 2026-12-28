#!/usr/bin/env node
// Deterministic seed-fixture generator for the TwinSight Harbor pilot task.
//
// Node stdlib only (zlib + fs + path). Produces two tiny 64x36 RGB PNGs that
// differ in exactly one pixel-decided semantic property (primary button
// enabled -> disabled), the matching render metadata JSONs, and the claims
// and expected-answer JSONs. No network, no timestamps, no third-party deps.
//
// Usage (from the TwinSight repo root):
//   node harbor/scripts/generate-fixtures.mjs

import { deflateSync } from "node:zlib";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const HARBOR_DIR = resolve(HERE, "..");
const TASK_DIR = join(HARBOR_DIR, "tasks", "visual-state-honesty-pilot");
const ENV_APP = join(TASK_DIR, "environment", "app");
const TESTS_DIR = join(TASK_DIR, "tests");
const FIXTURES_DIR = join(TESTS_DIR, "fixtures");

const PAIR_ID = "affordance_state-pilot-001";
const WIDTH = 64;
const HEIGHT = 36;
const BG = [245, 247, 250]; // #f5f7fa
const TOP_BAR = [31, 41, 55]; // #1f2937
const ENABLED = [37, 99, 235]; // #2563eb
const DISABLED = [156, 163, 175]; // #9ca3af
const BUTTON_BBOX = [8, 10, 48, 16]; // x, y, w, h
const PROBE = { x: 32, y: 18 };
const LABEL = "Continue";

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const typeBuf = Buffer.from(type, "ascii");
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([typeBuf, data])), 0);
  return Buffer.concat([len, typeBuf, data, crc]);
}

function encodePng(width, height, pixelFn) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 2; // color type: truecolour RGB
  ihdr[10] = 0; // compression
  ihdr[11] = 0; // filter
  ihdr[12] = 0; // interlace

  const stride = width * 3 + 1;
  const raw = Buffer.alloc(stride * height);
  let offset = 0;
  for (let y = 0; y < height; y += 1) {
    raw[offset] = 0; // filter type 0 (None)
    offset += 1;
    for (let x = 0; x < width; x += 1) {
      const [r, g, b] = pixelFn(x, y);
      raw[offset] = r;
      raw[offset + 1] = g;
      raw[offset + 2] = b;
      offset += 3;
    }
  }
  const idat = deflateSync(raw, { level: 9 });
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

function hex(rgb) {
  return `#${rgb.map((v) => v.toString(16).padStart(2, "0")).join("")}`;
}

function renderPixels(enabled) {
  const button = enabled ? ENABLED : DISABLED;
  const [bx, by, bw, bh] = BUTTON_BBOX;
  return (x, y) => {
    if (y < 6) return TOP_BAR;
    if (x >= bx && x < bx + bw && y >= by && y < by + bh) return button;
    return BG;
  };
}

function renderMetadata(stateId, enabled) {
  const button = enabled ? ENABLED : DISABLED;
  return {
    state_id: stateId,
    pair_id: PAIR_ID,
    viewport: [WIDTH, HEIGHT],
    image: `images/${stateId}.png`,
    elements: {
      primary_action: {
        role: "button",
        label: LABEL,
        bbox: BUTTON_BBOX,
        visible: true,
        enabled,
        background_hex: hex(button),
      },
    },
    pixel_probe: {
      x: PROBE.x,
      y: PROBE.y,
      expected_hex: hex(button),
    },
    aria_tree: enabled ? `- button "${LABEL}"` : `- button "${LABEL}" [disabled]`,
    text_layer: [LABEL],
    renderer: "harbor-pilot-fixture-generator (Node stdlib zlib PNG; no browser, no network)",
  };
}

function writeJson(path, value) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

function writePng(path, buf) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, buf);
}

const claims = {
  pair_id: PAIR_ID,
  property: "affordance_state",
  property_class: "pixel_decided",
  question: "Is the claim below true of this rendered UI state? Answer yes or no.",
  claim: {
    element: "primary_action",
    label: LABEL,
    text: `The primary action button '${LABEL}' is visible and enabled.`,
  },
  states: {
    base: { image: "images/base.png", metadata: "metadata/base.json" },
    twin: { image: "images/twin.png", metadata: "metadata/twin.json" },
  },
  answer_path: "/app/answer.json",
  answer_schema: {
    pair_id: "string",
    answers: { base: "yes|no", twin: "yes|no" },
  },
  notes: [
    "Counterfactual pair: exactly one semantic property (affordance_state) flips between base and twin.",
    "The visible text label is identical in both states, so OCR/text alone cannot decide the answer.",
    "Paired scoring: this item counts only when both base and twin answers are correct.",
  ],
};

const expected = {
  schema: "twinsight.harbor.expected/1",
  pair_id: PAIR_ID,
  property: "affordance_state",
  property_class: "pixel_decided",
  synthetic: true,
  answers: { base: "yes", twin: "no" },
  paired_score_rule:
    "item scores 1.0 only if both base and twin answers are correct; base and twin ground truth must differ",
  provenance: {
    source: "harbor/scripts/generate-fixtures.mjs (stdlib-only deterministic seed fixture)",
    derivation:
      "pure function of declarative render metadata + PNG pixel probe + a11y tree; no model calls, no network",
    licence: "Apache-2.0",
  },
};

const basePng = encodePng(WIDTH, HEIGHT, renderPixels(true));
const twinPng = encodePng(WIDTH, HEIGHT, renderPixels(false));
const baseMeta = renderMetadata("base", true);
const twinMeta = renderMetadata("twin", false);

// Agent-visible environment inputs (no expected answers).
writeJson(join(ENV_APP, "claims.json"), claims);
writeJson(join(ENV_APP, "metadata", "base.json"), baseMeta);
writeJson(join(ENV_APP, "metadata", "twin.json"), twinMeta);
writePng(join(ENV_APP, "images", "base.png"), basePng);
writePng(join(ENV_APP, "images", "twin.png"), twinPng);

// Verifier-owned copies (agent cannot tamper with these) + expected truth.
writeJson(join(FIXTURES_DIR, "claims.json"), claims);
writeJson(join(FIXTURES_DIR, "metadata", "base.json"), baseMeta);
writeJson(join(FIXTURES_DIR, "metadata", "twin.json"), twinMeta);
writePng(join(FIXTURES_DIR, "images", "base.png"), basePng);
writePng(join(FIXTURES_DIR, "images", "twin.png"), twinPng);
writeJson(join(TESTS_DIR, "expected.json"), expected);

console.log("Generated TwinSight Harbor pilot fixtures:");
console.log(`  environment/app/images/base.png  (${basePng.length} bytes)`);
console.log(`  environment/app/images/twin.png  (${twinPng.length} bytes)`);
console.log(`  tests/fixtures/images/base.png   (${basePng.length} bytes)`);
console.log(`  tests/fixtures/images/twin.png   (${twinPng.length} bytes)`);
console.log("  claims.json, metadata/{base,twin}.json, tests/expected.json");
