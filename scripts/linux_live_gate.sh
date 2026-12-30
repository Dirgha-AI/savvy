#!/usr/bin/env bash
# Linux live acceptance gate: Xvfb + D-Bus + AT-SPI bus -> savvy live-gate.
#
# Runs the real path on a headless desktop: the gate starts a GTK fixture
# window, reads the live AT-SPI tree, clicks and types through Savvy's OS
# input adapter (xdotool/ydotool), reads the state change back through AT-SPI
# and writes hash-chained receipts. Exit 0 only when every check passed.
# Usage: bash scripts/linux_live_gate.sh [out-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-/tmp/savvy-live-gate}"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

# Re-exec through bash: dbus-run-session cannot exec a non-executable script.
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && command -v dbus-run-session >/dev/null 2>&1; then
  exec dbus-run-session -- bash "$0" "$@"
fi

mkdir -p "$OUT_DIR"
DISPLAY_NUM="${SAVVY_XVFB_DISPLAY:-:99}"
XVFB_PID=""
BUS_PID=""

cleanup() {
  [ -n "$BUS_PID" ] && kill "$BUS_PID" 2>/dev/null || true
  [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null || true
}
trap cleanup EXIT

if ! DISPLAY="$DISPLAY_NUM" xdpyinfo >/dev/null 2>&1; then
  Xvfb "$DISPLAY_NUM" -screen 0 1024x768x24 >/dev/null 2>&1 &
  XVFB_PID=$!
  sleep 1
fi
export DISPLAY="$DISPLAY_NUM"

export NO_AT_BRIDGE=0
BUS_LAUNCHER="/usr/libexec/at-spi-bus-launcher"
if [ -x "$BUS_LAUNCHER" ]; then
  "$BUS_LAUNCHER" --launch-immediately >/dev/null 2>&1 &
  BUS_PID=$!
  sleep 1
fi

python3 -m savvy.live_gate --live --out "$OUT_DIR"
