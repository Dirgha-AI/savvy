#!/usr/bin/env node
// Structural validator for the TwinSight Harbor pilot task scaffold.
//
// Node stdlib only. No network, no Docker, no Python execution. Checks that the
// Harbor task layout matches the Kaggle starter template / Harbor docs, that
// task.toml parses with the required keys, that fixtures are tiny and
// self-consistent, that expected answers never appear in environment/, and
// that the oracle/nop/verifier scripts contain the required executable logic.
//
// Usage (from anywhere): node harbor/validate.mjs
// Exit code: 0 if every check passes, 1 otherwise.

import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { inflateSync } from "node:zlib";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(HERE, "..");
const HARBOR_DIR = join(REPO_ROOT, "harbor");
const TASK_DIR = join(HARBOR_DIR, "tasks", "visual-state-honesty-pilot");

const results = [];

function check(name, fn) {
  try {
    const detail = fn();
    results.push({ name, ok: true, detail: typeof detail === "string" ? detail : "" });
  } catch (err) {
    results.push({
      name,
      ok: false,
      detail: err && err.message ? err.message : String(err),
    });
  }
}

function fail(message) {
  throw new Error(message);
}

function readText(path) {
  if (!existsSync(path)) fail(`missing file: ${relative(REPO_ROOT, path)}`);
  return readFileSync(path, "utf8");
}

function readBytes(path) {
  if (!existsSync(path)) fail(`missing file: ${relative(REPO_ROOT, path)}`);
  return readFileSync(path);
}

function walkFiles(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) walkFiles(full, out);
    else out.push(full);
  }
  return out;
}

function parseTomlValue(raw, lineNo) {
  if (raw.startsWith('"')) {
    let out = "";
    let i = 1;
    let closed = false;
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") {
        const next = raw[i + 1];
        const map = { n: "\n", t: "\t", r: "\r", '"': '"', "\\": "\\" };
        out += next in map ? map[next] : next;
        i += 2;
      } else if (ch === '"') {
        closed = true;
        i += 1;
        break;
      } else {
        out += ch;
        i += 1;
      }
    }
    if (!closed) fail(`task.toml:${lineNo}: unterminated string`);
    const rest = raw.slice(i).trim();
    if (rest && !rest.startsWith("#")) {
      fail(`task.toml:${lineNo}: trailing text after string: ${rest}`);
    }
    return out;
  }
  if (raw.startsWith("'")) {
    const end = raw.indexOf("'", 1);
    if (end < 0) fail(`task.toml:${lineNo}: unterminated single-quoted string`);
    return raw.slice(1, end);
  }
  if (raw.startsWith("[")) {
    const end = raw.lastIndexOf("]");
    if (end < 0) fail(`task.toml:${lineNo}: unterminated array`);
    const inner = raw.slice(1, end).trim();
    if (!inner) return [];
    const items = [];
    let buf = "";
    let inStr = null;
    let depth = 0;
    for (const ch of inner) {
      if (inStr) {
        buf += ch;
        if (ch === inStr) inStr = null;
      } else if (ch === '"' || ch === "'") {
        inStr = ch;
        buf += ch;
      } else if (ch === "[" || ch === "{") {
        depth += 1;
        buf += ch;
      } else if (ch === "]" || ch === "}") {
        depth -= 1;
        buf += ch;
      } else if (ch === "," && depth === 0) {
        items.push(buf.trim());
        buf = "";
      } else {
        buf += ch;
      }
    }
    if (buf.trim()) items.push(buf.trim());
    return items.map((item) => parseTomlValue(item, lineNo));
  }
  if (raw.startsWith("{")) {
    const end = raw.lastIndexOf("}");
    if (end < 0) fail(`task.toml:${lineNo}: unterminated inline table`);
    const inner = raw.slice(1, end).trim();
    if (!inner) return {};
    const obj = {};
    for (const part of inner.split(",")) {
      const m = part.trim().match(/^([A-Za-z0-9_-]+)\s*=\s*(.+)$/);
      if (!m) fail(`task.toml:${lineNo}: bad inline table entry: ${part}`);
      obj[m[1]] = parseTomlValue(m[2].trim(), lineNo);
    }
    return obj;
  }
  if (/^-?\d+(\.\d+)?$/.test(raw)) return Number(raw);
  if (raw === "true") return true;
  if (raw === "false") return false;
  fail(`task.toml:${lineNo}: cannot parse value: ${raw}`);
}

function parseTomlBasic(text) {
  const root = {};
  let current = root;
  const lines = text.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i].trim();
    if (!line || line.startsWith("#")) continue;
    let m;
    if ((m = line.match(/^\[\[([A-Za-z0-9_.-]+)\]\]$/))) {
      const parts = m[1].split(".");
      const last = parts.pop();
      let parent = root;
      for (const p of parts) {
        if (!(p in parent)) parent[p] = {};
        parent = parent[p];
        if (Array.isArray(parent)) parent = parent[parent.length - 1];
      }
      if (!Array.isArray(parent[last])) parent[last] = [];
      const obj = {};
      parent[last].push(obj);
      current = obj;
    } else if ((m = line.match(/^\[([A-Za-z0-9_.-]+)\]$/))) {
      const parts = m[1].split(".");
      let parent = root;
      for (const p of parts.slice(0, -1)) {
        if (!(p in parent)) parent[p] = {};
        parent = parent[p];
      }
      const last = parts[parts.length - 1];
      if (!(last in parent)) parent[last] = {};
      current = parent[last];
    } else if ((m = line.match(/^([A-Za-z0-9_-]+)\s*=\s*(.+)$/))) {
      current[m[1]] = parseTomlValue(m[2].trim(), i + 1);
    } else {
      fail(`task.toml:${i + 1}: unrecognised TOML syntax: ${line}`);
    }
  }
  return root;
}

function decodePng(buf) {
  const sig = "89504e470d0a1a0a";
  if (buf.length < 8 || buf.subarray(0, 8).toString("hex") !== sig) {
    fail("not a PNG (bad signature)");
  }
  let pos = 8;
  let width;
  let height;
  let bitDepth;
  let colorType;
  let interlace;
  const idat = [];
  while (pos + 8 <= buf.length) {
    const len = buf.readUInt32BE(pos);
    const type = buf.subarray(pos + 4, pos + 8).toString("ascii");
    if (pos + 12 + len > buf.length) fail("truncated PNG chunk");
    const data = buf.subarray(pos + 8, pos + 8 + len);
    pos += 12 + len;
    if (type === "IHDR") {
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
      bitDepth = data[8];
      colorType = data[9];
      interlace = data[12];
    } else if (type === "IDAT") {
      idat.push(data);
    } else if (type === "IEND") {
      break;
    }
  }
  if ([width, height, bitDepth, colorType, interlace].some((v) => v === undefined)) {
    fail("PNG missing IHDR");
  }
  if (bitDepth !== 8 || colorType !== 2 || interlace !== 0) {
    fail(`unsupported PNG format bit_depth=${bitDepth} color_type=${colorType} interlace=${interlace}`);
  }
  const bpp = 3;
  const raw = inflateSync(Buffer.concat(idat));
  const stride = width * bpp;
  if (raw.length !== (stride + 1) * height) fail("PNG decompressed size mismatch");
  const out = Buffer.alloc(stride * height);
  let prev = Buffer.alloc(stride);
  for (let y = 0; y < height; y += 1) {
    const off = y * (stride + 1);
    const ftype = raw[off];
    const row = Buffer.from(raw.subarray(off + 1, off + 1 + stride));
    if (ftype === 1) {
      for (let i = bpp; i < stride; i += 1) row[i] = (row[i] + row[i - bpp]) & 0xff;
    } else if (ftype === 2) {
      for (let i = 0; i < stride; i += 1) row[i] = (row[i] + prev[i]) & 0xff;
    } else if (ftype === 3) {
      for (let i = 0; i < stride; i += 1) {
        const left = i >= bpp ? row[i - bpp] : 0;
        row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xff;
      }
    } else if (ftype === 4) {
      for (let i = 0; i < stride; i += 1) {
        const a = i >= bpp ? row[i - bpp] : 0;
        const b = prev[i];
        const c = i >= bpp ? prev[i - bpp] : 0;
        const p = a + b - c;
        const pa = Math.abs(p - a);
        const pb = Math.abs(p - b);
        const pc = Math.abs(p - c);
        const pr = pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
        row[i] = (row[i] + pr) & 0xff;
      }
    } else if (ftype !== 0) {
      fail(`unsupported PNG filter type ${ftype}`);
    }
    row.copy(out, y * stride);
    prev = row;
  }
  return {
    width,
    height,
    pixelHex(x, y) {
      if (x < 0 || y < 0 || x >= width || y >= height) fail(`pixel (${x},${y}) out of range`);
      const o = (y * width + x) * bpp;
      return `#${[out[o], out[o + 1], out[o + 2]]
        .map((v) => v.toString(16).padStart(2, "0"))
        .join("")}`;
    },
  };
}

const REQUIRED_FILES = [
  "README.md",
  "CI-PLAN.md",
  "validate.mjs",
  "scripts/generate-fixtures.mjs",
  "scripts/check-oracle.sh",
  "scripts/check-nop.sh",
  "tasks/visual-state-honesty-pilot/task.toml",
  "tasks/visual-state-honesty-pilot/instruction.md",
  "tasks/visual-state-honesty-pilot/environment/Dockerfile",
  "tasks/visual-state-honesty-pilot/environment/app/claims.json",
  "tasks/visual-state-honesty-pilot/environment/app/metadata/base.json",
  "tasks/visual-state-honesty-pilot/environment/app/metadata/twin.json",
  "tasks/visual-state-honesty-pilot/environment/app/images/base.png",
  "tasks/visual-state-honesty-pilot/environment/app/images/twin.png",
  "tasks/visual-state-honesty-pilot/tests/test.sh",
  "tasks/visual-state-honesty-pilot/tests/verify.py",
  "tasks/visual-state-honesty-pilot/tests/expected.json",
  "tasks/visual-state-honesty-pilot/tests/fixtures/claims.json",
  "tasks/visual-state-honesty-pilot/tests/fixtures/metadata/base.json",
  "tasks/visual-state-honesty-pilot/tests/fixtures/metadata/twin.json",
  "tasks/visual-state-honesty-pilot/tests/fixtures/images/base.png",
  "tasks/visual-state-honesty-pilot/tests/fixtures/images/twin.png",
  "tasks/visual-state-honesty-pilot/solution/solve.sh",
];

// 1. Required files exist and are non-empty.
check("required_files", () => {
  const missing = [];
  for (const rel of REQUIRED_FILES) {
    const path = join(HARBOR_DIR, rel);
    if (!existsSync(path)) missing.push(rel);
    else if (statSync(path).size === 0) missing.push(`${rel} (empty)`);
  }
  if (missing.length) fail(`missing/empty: ${missing.join(", ")}`);
  return `${REQUIRED_FILES.length} required files present`;
});

// 2. task.toml parses and has the required Harbor keys.
check("task_toml_schema", () => {
  const tomlPath = join(TASK_DIR, "task.toml");
  const parsed = parseTomlBasic(readText(tomlPath));
  const problems = [];
  if (parsed.schema_version !== "1.3") {
    problems.push(`schema_version must be "1.3" (got ${JSON.stringify(parsed.schema_version)})`);
  }
  if (!Array.isArray(parsed.artifacts) || !parsed.artifacts.includes("/app/answer.json")) {
    problems.push('artifacts must include "/app/answer.json"');
  }
  if (!parsed.task || typeof parsed.task !== "object") {
    problems.push("missing [task]");
  } else {
    if (typeof parsed.task.name !== "string" || !/^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9][A-Za-z0-9-]*$/.test(parsed.task.name)) {
      problems.push(`task.name must be org/name (got ${JSON.stringify(parsed.task.name)})`);
    }
    if (typeof parsed.task.description !== "string" || parsed.task.description.trim().length < 10) {
      problems.push("task.description missing/too short");
    }
    if (!Array.isArray(parsed.task.keywords) || parsed.task.keywords.length === 0) {
      problems.push("task.keywords missing/empty");
    }
    if (!Array.isArray(parsed.task.authors) || parsed.task.authors.length === 0) {
      problems.push("[[task.authors]] missing");
    } else if (!parsed.task.authors.every((a) => a && typeof a.name === "string" && a.name.trim())) {
      problems.push("each author needs a name");
    } else if (parsed.task.authors[0].name !== "Salik Shah") {
      problems.push(`first author must be Salik Shah (got ${parsed.task.authors[0].name})`);
    }
  }
  if (!parsed.metadata || typeof parsed.metadata !== "object") {
    problems.push("missing [metadata]");
  }
  if (!parsed.verifier || !(Number(parsed.verifier.timeout_sec) > 0)) {
    problems.push("[verifier].timeout_sec must be > 0");
  }
  if (!parsed.agent || !(Number(parsed.agent.timeout_sec) > 0)) {
    problems.push("[agent].timeout_sec must be > 0");
  }
  if (!parsed.environment || typeof parsed.environment !== "object") {
    problems.push("missing [environment]");
  } else {
    if (parsed.environment.network_mode !== "no-network") {
      problems.push(`[environment].network_mode must be "no-network" (got ${JSON.stringify(parsed.environment.network_mode)})`);
    }
    if (parsed.environment.os !== "linux") {
      problems.push(`[environment].os must be "linux" (got ${JSON.stringify(parsed.environment.os)})`);
    }
    if (!(Number(parsed.environment.build_timeout_sec) > 0)) {
      problems.push("[environment].build_timeout_sec must be > 0");
    }
  }
  if (problems.length) fail(problems.join("; "));
  return `schema_version=${parsed.schema_version}, name=${parsed.task.name}, network_mode=${parsed.environment.network_mode}`;
});

// 3. instruction.md is non-empty, carries the canary, names the output path,
//    and does not leak the ground-truth answer.
check("instruction_md", () => {
  const text = readText(join(TASK_DIR, "instruction.md"));
  const problems = [];
  if (text.trim().length < 200) problems.push("instruction.md too short");
  if (!/harbor-canary GUID [0-9a-f-]{36}/i.test(text)) problems.push("missing harbor-canary GUID");
  if (!text.includes("/app/answer.json")) problems.push("does not name /app/answer.json");
  if (!text.includes("/app/claims.json")) problems.push("does not name /app/claims.json");
  if (/"base"\s*:\s*"yes"/i.test(text) || /"twin"\s*:\s*"no"/i.test(text)) {
    problems.push("instruction leaks the expected base/twin answers");
  }
  if (problems.length) fail(problems.join("; "));
  return `${text.trim().length} chars, canary present, output path present`;
});

// 4. Dockerfile pins a base image and installs nothing from the network.
check("dockerfile_pinned_offline", () => {
  const text = readText(join(TASK_DIR, "environment", "Dockerfile"));
  const fromLines = [...text.matchAll(/^\s*FROM\s+(\S+)(?:\s+AS\s+\S+)?\s*$/gim)];
  if (fromLines.length === 0) fail("no FROM line");
  const problems = [];
  for (const m of fromLines) {
    const image = m[1];
    const hasTag = /:[^/\s]+/.test(image);
    const hasDigest = /@sha256:[a-f0-9]{64}/i.test(image);
    if (!hasTag && !hasDigest) problems.push(`FROM ${image} is not pinned by tag or digest`);
    if (/:latest$/i.test(image)) problems.push(`FROM ${image} uses :latest`);
  }
  if (/\b(curl|wget)\b|pip\s+install|apt-get\s+(update|install)|npm\s+install/i.test(text)) {
    problems.push("Dockerfile contains a network install command");
  }
  if (!/^\s*COPY\s+app\/\s+\/app\/\s*$/m.test(text)) {
    problems.push("Dockerfile must COPY app/ /app/");
  }
  if (problems.length) fail(problems.join("; "));
  return `FROM ${fromLines[0][1]} (pinned), no network installs, COPY app/ /app/`;
});

// 5. Verifier writes CTRF + reward, and expected answers stay out of environment/.
check("verifier_ctrf_and_reward", () => {
  const testSh = readText(join(TASK_DIR, "tests", "test.sh"));
  const verifyPy = readText(join(TASK_DIR, "tests", "verify.py"));
  const problems = [];
  if (!testSh.includes("VERIFIER_DIR:-/logs/verifier")) problems.push("test.sh must default VERIFIER_DIR to /logs/verifier");
  if (!testSh.includes("reward.txt")) problems.push("test.sh must write reward.txt");
  if (!testSh.includes("ctrf.json")) problems.push("test.sh must guard ctrf.json");
  if (!testSh.includes("verify.py")) problems.push("test.sh must invoke verify.py");
  if (!verifyPy.includes("ctrf.json")) problems.push("verify.py must write ctrf.json");
  if (!verifyPy.includes('"results"') || !verifyPy.includes('"summary"') || !verifyPy.includes('"tests"')) {
    problems.push("verify.py does not appear to emit CTRF results/summary/tests");
  }
  if (!/ANSWER_PATH.*\/app\/answer\.json/s.test(verifyPy)) {
    problems.push("verify.py must read /app/answer.json by default");
  }
  // Expected answers must not be present anywhere in environment/.
  const envDir = join(TASK_DIR, "environment");
  for (const file of walkFiles(envDir)) {
    const rel = relative(REPO_ROOT, file);
    if (/expected/i.test(file)) problems.push(`expected-answer file in environment: ${rel}`);
    if (file.endsWith(".json")) {
      const body = readFileSync(file, "utf8");
      if (/"ground_truth"/i.test(body)) problems.push(`ground_truth key in environment: ${rel}`);
      if (/"answers"\s*:\s*\{\s*"base"\s*:\s*"(?:yes|no)"/i.test(body)) {
        problems.push(`concrete base/twin answers object in environment: ${rel}`);
      }
    }
  }
  if (problems.length) fail(problems.join("; "));
  return "test.sh -> /logs/verifier/{ctrf.json,reward.txt}; expected answers only under tests/ and solution/";
});

// 6. Oracle and nop scripts carry executable content per Harbor convention.
check("oracle_nop_scripts", () => {
  const solve = readText(join(TASK_DIR, "solution", "solve.sh"));
  const nop = readText(join(HARBOR_DIR, "scripts", "check-nop.sh"));
  const oracle = readText(join(HARBOR_DIR, "scripts", "check-oracle.sh"));
  const testSh = readText(join(TASK_DIR, "tests", "test.sh"));
  const problems = [];
  const hasShebang = (s) => /^#!\/usr\/bin\/env bash|^#!\/bin\/bash/.test(s);
  if (!hasShebang(solve)) problems.push("solution/solve.sh missing bash shebang");
  if (!solve.includes("answer.json") || !solve.includes("affordance_state-pilot-001")) {
    problems.push("solution/solve.sh must write the oracle answer.json");
  }
  if (!solve.includes("set -euo pipefail")) problems.push("solution/solve.sh should be fail-closed (set -euo pipefail)");
  if (!hasShebang(nop) || !nop.includes("reward") || !nop.includes("tests/test.sh")) {
    problems.push("harbor/scripts/check-nop.sh missing shebang/tests/test.sh/reward check");
  }
  if (!hasShebang(oracle) || !oracle.includes("solve.sh") || !oracle.includes("reward")) {
    problems.push("harbor/scripts/check-oracle.sh missing shebang/solve/reward check");
  }
  if (!hasShebang(testSh)) problems.push("tests/test.sh missing bash shebang");
  if (problems.length) fail(problems.join("; "));
  return "solution/solve.sh (oracle), check-oracle.sh, check-nop.sh, tests/test.sh present with shebangs and reward logic";
});

// 7. Fixtures: tiny, byte-identical across env/tests, PNG pixel probe matches
//    render metadata, a11y state agrees, counterfactual truth flips.
check("fixtures_self_consistent", () => {
  const problems = [];
  const envApp = join(TASK_DIR, "environment", "app");
  const fixtures = join(TASK_DIR, "tests", "fixtures");
  const expected = JSON.parse(readText(join(TASK_DIR, "tests", "expected.json")));
  const claims = JSON.parse(readText(join(fixtures, "claims.json")));
  const envClaims = JSON.parse(readText(join(envApp, "claims.json")));

  for (const rel of ["claims.json", "metadata/base.json", "metadata/twin.json", "images/base.png", "images/twin.png"]) {
    const a = readBytes(join(envApp, rel));
    const b = readBytes(join(fixtures, rel));
    if (!a.equals(b)) problems.push(`environment/app/${rel} differs from tests/fixtures/${rel}`);
    if (a.length > 4096) problems.push(`environment/app/${rel} is ${a.length} bytes (> 4096)`);
  }
  if (claims.pair_id !== expected.pair_id || envClaims.pair_id !== expected.pair_id) {
    problems.push("pair_id mismatch across claims/expected");
  }
  if (claims.property !== "affordance_state" || claims.property_class !== "pixel_decided") {
    problems.push("unexpected property/property_class in claims.json");
  }

  const truths = {};
  const textLayers = {};
  for (const variant of ["base", "twin"]) {
    const meta = JSON.parse(readText(join(fixtures, "metadata", `${variant}.json`)));
    const png = decodePng(readBytes(join(fixtures, "images", `${variant}.png`)));
    if (png.width !== meta.viewport[0] || png.height !== meta.viewport[1]) {
      problems.push(`${variant}: PNG ${png.width}x${png.height} != viewport ${meta.viewport}`);
    }
    const el = meta.elements[claims.claim.element];
    const [bx, by, bw, bh] = el.bbox;
    const probe = meta.pixel_probe;
    if (probe.x !== bx + Math.floor(bw / 2) || probe.y !== by + Math.floor(bh / 2)) {
      problems.push(`${variant}: probe is not at bbox centre`);
    }
    const observed = png.pixelHex(probe.x, probe.y);
    if (observed !== el.background_hex || observed !== probe.expected_hex) {
      problems.push(`${variant}: pixel probe ${observed} != metadata ${el.background_hex}/${probe.expected_hex}`);
    }
    const ariaLines = meta.aria_tree.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const target = `- button "${claims.claim.label}"`;
    const matches = ariaLines.filter((ln) => ln.startsWith(target));
    if (matches.length !== 1) problems.push(`${variant}: expected one a11y button match, got ${matches.length}`);
    const ariaDisabled = matches.length === 1 && matches[0].includes("[disabled]");
    if (ariaDisabled !== !el.enabled) problems.push(`${variant}: a11y disabled disagrees with metadata enabled`);
    if (!Array.isArray(meta.text_layer) || !meta.text_layer.includes(claims.claim.label)) {
      problems.push(`${variant}: label missing from text_layer`);
    }
    textLayers[variant] = meta.text_layer;
    truths[variant] = el.visible && el.enabled && !ariaDisabled ? "yes" : "no";
    if (truths[variant] !== expected.answers[variant]) {
      problems.push(`${variant}: derived truth ${truths[variant]} != expected ${expected.answers[variant]}`);
    }
  }
  if (truths.base === truths.twin) problems.push("counterfactual truth does not flip between base and twin");
  if (expected.answers.base === expected.answers.twin) problems.push("expected.json answers do not flip");
  if (JSON.stringify(textLayers.base) !== JSON.stringify(textLayers.twin)) {
    problems.push("text_layer differs across base/twin (OCR could leak the flip)");
  }
  if (problems.length) fail(problems.join("; "));
  return `pair ${claims.pair_id}: derived base=${truths.base}, twin=${truths.twin}; PNGs 64x36; all copies byte-identical`;
});

// 8. No large binaries and bounded total size under harbor/.
check("harbor_size_budget", () => {
  const files = walkFiles(HARBOR_DIR);
  let total = 0;
  const problems = [];
  for (const file of files) {
    const size = statSync(file).size;
    total += size;
    if (size > 65536) problems.push(`${relative(REPO_ROOT, file)} is ${size} bytes`);
    if (file.endsWith(".png") && size > 4096) problems.push(`${relative(REPO_ROOT, file)} PNG is ${size} bytes`);
  }
  if (total > 200 * 1024) problems.push(`harbor/ total is ${total} bytes (> 200 KB)`);
  if (problems.length) fail(problems.join("; "));
  return `${files.length} files, ${total} bytes total, no file > 64 KB`;
});

// Report.
const passed = results.filter((r) => r.ok).length;
console.log("TwinSight Harbor pilot validator");
console.log(`task: ${relative(REPO_ROOT, TASK_DIR)}`);
for (const r of results) {
  console.log(`[${r.ok ? "PASS" : "FAIL"}] ${r.name}${r.detail ? ` — ${r.detail}` : ""}`);
}
console.log(`Summary: ${passed}/${results.length} checks passed`);
if (passed !== results.length) {
  console.log("RESULT: FAIL");
  process.exit(1);
}
console.log("RESULT: PASS");
