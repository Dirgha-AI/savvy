#!/usr/bin/env bash
# Run the GUI task benchmark on a GPU box: base model, then Savvy checkpoint.
#
#   BASE_MODEL=/path/or/hf-id  SAVVY_MODEL=/path/or/hf-id  bash run_gpu.sh
#
# Each model is served greedily (BF16, transformers) by serve_vlm.py on
# 127.0.0.1:$PORT; the runner drives the live apps in Chromium on Xvfb and
# writes results, receipts and summary under $OUT_ROOT/{base,savvy}.
# This is the BF16/transformers path; the checked-in 27 Dec 2026 runs used
# llama-server with Q8_0 GGUF (see README.md). OUT_ROOT defaults to a fresh
# timestamped directory so a run never overwrites checked-in results.
set -euo pipefail

REPO=${REPO:-$(cd "$(dirname "$0")/../.." && pwd)}
OUT_ROOT=${OUT_ROOT:-$REPO/benchmarks/gui_tasks/results/run-$(date -u +%Y%m%d-%H%M%S)}
BASE_MODEL=${BASE_MODEL:?set BASE_MODEL to the base Qwen3-VL-4B model path or id}
SAVVY_MODEL=${SAVVY_MODEL:?set SAVVY_MODEL to the Savvy checkpoint path}
PY=${PY:-python3}
PORT=${PORT:-8000}
DISPLAY_NUM=${DISPLAY_NUM:-:99}
TASKS=${TASKS:-$REPO/benchmarks/gui_tasks/tasks.jsonl}
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"

run_one() {
  local label="$1" model="$2" out="$3"
  echo "=== $label: $model -> $out"
  "$PY" "$REPO/benchmarks/gui_tasks/harness/serve_vlm.py" --model "$model" --port "$PORT" \
      > "$OUT_ROOT/serve-$label.log" 2>&1 &
  local pid=$!
  trap 'kill $pid 2>/dev/null || true' RETURN
  for _ in $(seq 1 120); do
    if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
    if ! kill -0 "$pid" 2>/dev/null; then echo "model server died"; tail -20 "$OUT_ROOT/serve-$label.log"; exit 1; fi
    sleep 5
  done
  curl -fsS "http://127.0.0.1:$PORT/healthz"; echo
  "$PY" -m benchmarks.gui_tasks.harness.runner \
      --tasks "$TASKS" --out "$out" --policy http \
      --model-url "http://127.0.0.1:$PORT" --model-name "$label" \
      --display "$DISPLAY_NUM"
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  trap - RETURN
}

mkdir -p "$OUT_ROOT"
run_one base "$BASE_MODEL" "$OUT_ROOT/base"
run_one savvy "$SAVVY_MODEL" "$OUT_ROOT/savvy"
"$PY" -m benchmarks.gui_tasks.harness.score \
    --a "$OUT_ROOT/savvy" --b "$OUT_ROOT/base" --label-a Savvy --label-b Base \
    --out "$OUT_ROOT/comparison.md"
