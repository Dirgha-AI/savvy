// Node checks for the paper grounding/statistics tooling backported from savvy-studio.
// Run with: node --test tests/test_paper_tools.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildPrompt,
  insideBox,
  modelFamily,
  parseNativePoint,
  stripReasoning,
} from '../scripts/grounding-prompts.mjs';
import {
  mcnemarExactP,
  pairedBootstrapCI,
  scorePredictions,
  verifyPaperMetrics,
  wilsonCI,
} from '../scripts/paper-stats.mjs';

test('grounding-prompts supports all 5 families, strips UI-TARS Thought, and defaults to xyxy', () => {
  assert.equal(modelFamily('ByteDance-Seed/UI-TARS-1.5-7B'), 'ui-tars-1.5');
  assert.equal(modelFamily('microsoft/Fara1.5-9B'), 'fara1.5');
  assert.equal(modelFamily('Qwen/Qwen3-VL-4B-Instruct'), 'qwen3-vl');
  assert.equal(modelFamily('Qwen/Qwen2.5-VL-7B-Instruct'), 'qwen2.5-vl');
  assert.equal(modelFamily('unknown-model'), 'generic');

  assert.ok(buildPrompt('Save button', 'ui-tars-1.5').includes('start_box'));
  assert.ok(buildPrompt('Save button', 'fara1.5').includes('left_click'));

  const noisy = "Thought: Find Save icon near top right.\nAction: click(start_box='(420,310)')";
  assert.equal(stripReasoning(noisy), "Action: click(start_box='(420,310)')");
  const uiTars = parseNativePoint(noisy, 'ui-tars-1.5', { width: 1920, height: 1080 });
  assert.equal(uiTars.ok, true);
  assert.equal(uiTars.reasoningStripped, true);
  assert.ok(Math.abs(uiTars.point.x - 806.4) < 0.01);
  assert.ok(Math.abs(uiTars.point.y - 334.8) < 0.01);

  const thinkBlock = " thinkingScanning (100,200) toolbar first</think>\nAction: click(start_box='(500,500)')";
  const uiTarsThink = parseNativePoint(thinkBlock, 'ui-tars-1.5', { width: 1000, height: 1000 });
  assert.equal(uiTarsThink.ok, true);
  assert.equal(uiTarsThink.point.x, 500);
  assert.equal(uiTarsThink.point.y, 500);

  const fara = parseNativePoint('left_click(250, 750)', 'fara1.5', { width: 2000, height: 1000 });
  assert.equal(fara.ok, true);
  assert.equal(fara.point.x, 500);
  assert.equal(fara.point.y, 750);

  const qwen3 = parseNativePoint('{"point_2d": [500, 250]}', 'qwen3-vl', { width: 1000, height: 1000 });
  assert.equal(qwen3.ok, true);
  assert.equal(qwen3.scale, 'norm1000');
  assert.equal(qwen3.point.x, 500);
  assert.equal(qwen3.point.y, 250);

  const qwen25 = parseNativePoint('{"point_2d": [806, 335]}', 'qwen2.5-vl', { width: 1920, height: 1080 });
  assert.equal(qwen25.ok, true);
  assert.equal(qwen25.scale, 'px');
  assert.equal(qwen25.point.x, 806);
  assert.equal(qwen25.point.y, 335);

  const generic = parseNativePoint('{"x": "344,221", "y": "0.5"}', 'generic', { width: 1920, height: 1080 });
  assert.equal(generic.ok, true);
  assert.equal(generic.rawPoint.x, 344);
  assert.equal(generic.rawPoint.y, 221);

  // Box defaults explicitly to xyxy (780..850, 310..370); under xywh it spans 780..1630, 310..680.
  assert.equal(insideBox({ x: 806, y: 335 }, [780, 310, 850, 370]), true);
  assert.equal(insideBox({ x: 1000, y: 500 }, [780, 310, 850, 370]), false);
  assert.equal(insideBox({ x: 1000, y: 500 }, [780, 310, 850, 370], { mode: 'xywh' }), true);
  assert.throws(() => insideBox({ x: 1, y: 1 }, [0, 0, 10, 10], { mode: 'bad-mode' }));
});

test('paper-stats computes Wilson CI, exact McNemar, bootstrap CI, scorer, and verifies all paper metrics', () => {
  assert.deepEqual(wilsonCI(15, 52), [0.1833, 0.4227]);
  assert.deepEqual(wilsonCI(650, 1581), [0.3871, 0.4356]);
  assert.equal(mcnemarExactP(11, 10), 1.0);
  assert.ok(Math.abs(mcnemarExactP(64, 47) - 0.1285) < 0.002);
  assert.ok(Math.abs(mcnemarExactP(130, 124) - 0.7538) < 0.002);
  assert.ok(mcnemarExactP(609, 56) < 1e-110);

  const ci = pairedBootstrapCI([1, 1, 0, 1, 0, 1], { resamples: 2000, seed: 42 });
  assert.ok(ci[0] <= ci[1] && ci[0] >= 0 && ci[1] <= 1);

  const scoredXyxy = scorePredictions(
    [
      { raw: '{"x": 0.5, "y": 0.5}', bbox: [400, 300, 600, 450], width: 1000, height: 1000 },
      { raw: 'no coordinates here', bbox: [0, 0, 100, 100], width: 1000, height: 1000 },
    ],
    { mode: 'xyxy', family: 'generic' },
  );
  assert.equal(scoredXyxy.strictCorrect, 0);
  assert.equal(scoredXyxy.parseFailures, 1);

  const scoredXywh = scorePredictions(
    [{ raw: '{"x": 0.5, "y": 0.5}', bbox: [400, 300, 600, 450], width: 1000, height: 1000 }],
    { mode: 'xywh', family: 'generic' },
  );
  assert.equal(scoredXywh.strictCorrect, 1);

  const audit = verifyPaperMetrics();
  assert.equal(audit.ok, true);
  assert.equal(audit.referencesVerified, 36);
  assert.equal(audit.passed, audit.total);
});
