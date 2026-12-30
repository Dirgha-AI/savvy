#!/usr/bin/env bash
# Headless Linux AT-SPI acceptance: real GTK window -> live AT-SPI dump -> Savvy driver.
#
# Requires: Xvfb, dbus-run-session, at-spi2-core, python3-gi, gir1.2-gtk-3.0, gir1.2-atspi-2.0.
# Exit 0 only when the live dump parses AND the fixture's controls are present.
# Usage: bash scripts/linux_atspi_acceptance.sh [out-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-/tmp/savvy-atspi-acceptance}"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

# One D-Bus session for the bus launcher, the app and the smoke.
# Re-exec through bash: the checkout has no executable bit on this script, so
# dbus-run-session cannot exec "$0" directly (it fails with EACCES in CI).
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && command -v dbus-run-session >/dev/null 2>&1; then
  exec dbus-run-session -- bash "$0" "$@"
fi

mkdir -p "$OUT_DIR"
DISPLAY_NUM="${SAVVY_XVFB_DISPLAY:-:99}"
XVFB_PID=""
BUS_PID=""
APP_PID=""

cleanup() {
  [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null || true
  [ -n "$BUS_PID" ] && kill "$BUS_PID" 2>/dev/null || true
  [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null || true
}
trap cleanup EXIT

# Start a private X server unless something is already on the display.
if ! DISPLAY="$DISPLAY_NUM" xdpyinfo >/dev/null 2>&1; then
  Xvfb "$DISPLAY_NUM" -screen 0 1024x768x24 >/dev/null 2>&1 &
  XVFB_PID=$!
  sleep 1
fi
export DISPLAY="$DISPLAY_NUM"

# Make sure the AT-SPI bus is up (NO_AT_BRIDGE=0 forces the bridge on).
export NO_AT_BRIDGE=0
BUS_LAUNCHER="/usr/libexec/at-spi-bus-launcher"
if [ -x "$BUS_LAUNCHER" ]; then
  "$BUS_LAUNCHER" --launch-immediately >/dev/null 2>&1 &
  BUS_PID=$!
  sleep 1
fi

# The GTK window registers on the AT-SPI bus asynchronously, so a dump taken a
# fixed two seconds after launch can see the desktop with no application
# children (run 52278578710: nodes 1, elements 0). Poll until the expected
# controls appear, keeping the last dump and smoke output for the failure.
python3 "$ROOT/scripts/gtk_fixture.py" --seconds 45 >/dev/null 2>&1 &
APP_PID=$!

check_dump() {
  python3 - "$OUT_DIR/dump.json" <<'PY'
import json
import sys
from pathlib import Path

dump = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
text = json.dumps(dump)
expected = ["AT-SPI Acceptance Fixture", "Hello from AT-SPI", "Press Me", "A checkbox"]
missing = [name for name in expected if name not in text]
if missing:
    print("waiting for live AT-SPI controls:", ", ".join(missing))
    raise SystemExit(1)
PY

SAVVY_LIVE=1 python3 tests/fixtures/a11y_observer_acceptance.py \
  --platform linux --expect "Press Me" --expect "Hello from AT-SPI" \
  --expect "A checkbox" \
  | tee "$OUT_DIR/observer.txt"
}

deadline=$(( $(date +%s) + 30 ))
while :; do
  if python3 "$ROOT/scripts/atspi_smoke.py" --live --save "$OUT_DIR/dump.json" --limit 20 \
    > "$OUT_DIR/smoke.txt" 2>&1 && check_dump; then
    cat "$OUT_DIR/smoke.txt"
    echo "PASS: live AT-SPI dump contains all 4 expected controls"
    exit 0
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    cat "$OUT_DIR/smoke.txt" || true
    echo "FAIL: live AT-SPI dump is missing expected controls after 30s" >&2
    exit 1
  fi
  sleep 2
done
