#!/usr/bin/env bash
# macOS Accessibility (AX) live acceptance: TextEdit fixture -> live JXA dump -> Savvy driver.
#
# CI / THROWAWAY RUNNERS ONLY. This script quits TextEdit (saving no) in its
# cleanup trap, so if TextEdit was already running with unsaved user documents
# they would be discarded. Do not run it on a personal Mac with open work.
#
# Requires: macOS, python3, osascript, and System Events / Accessibility (TCC)
# permission for the invoking process (hosted GitHub macOS runners pre-grant
# Accessibility + Screen Recording to bash/osascript; see
# Exit 0 only when the live dump parses AND contains the TextEdit app/window,
# the fixture text "Hello from AX fixture", and at least one parsed element.
# Usage: bash scripts/macos_ax_acceptance.sh [out-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-/tmp/savvy-ax-acceptance}"
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

mkdir -p "$OUT_DIR"

cleanup() {
  echo "cleanup: quitting TextEdit (saving no)"
  osascript -e 'with timeout of 10 seconds' \
    -e 'tell application "TextEdit" to quit saving no' \
    -e 'end timeout' >/dev/null 2>&1 || true
  pkill -x TextEdit >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "step 1/6: creating deterministic TextEdit fixture document"
# A hosted macOS runner can stall TextEdit's first launch (state restore,
# iCloud or the open-panel prompt), which makes a direct `make new document`
# AppleEvent time out after 120 s. Suppress state restore, open a fixture file
# through LaunchServices, and wait for the document window with a bounded poll.
defaults write com.apple.TextEdit ApplePersistenceIgnoreState -bool YES >/dev/null 2>&1 || true
defaults write com.apple.TextEdit NSShowAppCentricOpenPanelInsteadOfUntitledFile -bool false >/dev/null 2>&1 || true
pkill -x TextEdit >/dev/null 2>&1 || true
sleep 1
FIXTURE="$OUT_DIR/ax-fixture.txt"
printf 'Hello from AX fixture' > "$FIXTURE"
open -a TextEdit "$FIXTURE"

document_ready() {
  osascript -e 'with timeout of 10 seconds' \
    -e 'tell application "System Events" to tell process "TextEdit" to count windows' \
    -e 'end timeout' 2>/dev/null | grep -Eq '^[1-9][0-9]*$'
}

ready=0
for _ in $(seq 1 30); do
  if document_ready; then ready=1; break; fi
  sleep 2
done
if [ "$ready" -ne 1 ]; then
  echo "fixture window not visible after polling; asking TextEdit for a new document"
  osascript -e 'with timeout of 20 seconds' \
    -e 'tell application "TextEdit" to make new document with properties {text:"Hello from AX fixture"}' \
    -e 'end timeout'
  sleep 2
fi

echo "step 2/6: activating TextEdit"
osascript -e 'with timeout of 15 seconds' \
  -e 'tell application "TextEdit" to activate' \
  -e 'end timeout'
sleep 2

echo "step 3/6: running live AX smoke against TextEdit"
# Each System Events property read is one AppleEvent: the default depth-8 /
# 800-node walk took 85 s on the arm64 runner (run 52367378574) and timed out
# past 180 s on the Intel runner (run 52660537157). Depth 4 / 200 nodes keeps
# the whole tree the acceptance needs (22 elements including the fixture text)
# and passed on the Intel runner in 1m35s (run 52662934421); override with
# SAVVY_AX_DEPTH / SAVVY_AX_NODES if a future macOS layout nests deeper.
"$PYTHON" "$ROOT/scripts/ax_smoke.py" --live --app TextEdit \
  --depth "${SAVVY_AX_DEPTH:-4}" --max-nodes "${SAVVY_AX_NODES:-200}" \
  --save "$OUT_DIR/ax-dump.json" --limit 20 | tee "$OUT_DIR/smoke.txt"

echo "step 4/6: verifying the raw dump through the Savvy AX driver"
"$PYTHON" - "$OUT_DIR/ax-dump.json" <<'PY'
import json
import sys
from pathlib import Path

from savvy.drivers.ax import AxParseError, parse_ax_dump, to_elements


def fail(message):
    print(f"FAIL: {message}")
    raise SystemExit(1)


dump_path = Path(sys.argv[1])
if not dump_path.is_file():
    fail(f"dump file was not written: {dump_path}")
try:
    dump = json.loads(dump_path.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    fail(f"dump is not readable JSON: {exc}")
if not isinstance(dump, dict):
    fail(f"dump is not a JSON object (got {type(dump).__name__})")

app = str(dump.get("app", "") or "")
window = str(dump.get("window", "") or "")
if "TextEdit" not in app:
    fail(f"dump app is not TextEdit: {app!r}")
if not window:
    fail("dump has no window title")

text = json.dumps(dump, ensure_ascii=False)
if "Hello from AX fixture" not in text:
    fail("dump does not contain the fixture text 'Hello from AX fixture'")

try:
    snapshot = parse_ax_dump(dump)
except AxParseError as exc:
    fail(f"Savvy AX driver rejected the dump: {exc}")
elements = to_elements(snapshot)
if not elements:
    fail("Savvy AX driver parsed 0 elements from the live dump")

print(f"PASS: live AX dump contains app {app!r}, window {window!r}, "
      f"the fixture text 'Hello from AX fixture', and {len(elements)} parsed element(s)")
PY

echo "step 5/6: PASS (dump saved at $OUT_DIR/ax-dump.json)"
echo "step 6/6: cleanup will quit TextEdit via EXIT trap"
