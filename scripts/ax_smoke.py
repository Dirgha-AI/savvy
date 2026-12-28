#!/usr/bin/env python
"""macOS AX smoke: one accessibility dump through the driver, offline or live.

Offline (any OS, no macOS needed):

    python scripts/ax_smoke.py --dump-file dump.json [--limit 10]

Live (macOS with Accessibility permission for the invoking process):

    python scripts/ax_smoke.py --live [--app TextEdit] [--save dump.json]
                               [--limit 10] [--depth 8] [--max-nodes 800]
                               [--print-script]

Offline mode reads a saved JSON dump, parses it with
``savvy.drivers.ax.parse_ax_dump`` and prints the summary, the reasons
anything was dropped, and the first N elements.

Live mode runs a JXA (``osascript -l JavaScript``) program that walks the
application's UI elements through System Events, emitting the driver's AX
JSON shape (``app``, ``window``, ``AXRole``, ``AXTitle``, ``AXValue``,
``AXEnabled``, ``AXPosition``/``AXSize``, ``AXChildren``). The app name,
depth and node budget are passed as ``run(argv)`` arguments -- never spliced
into the JavaScript source. ``--print-script`` prints the JXA program and
exits 0 on any OS.

Exit codes: 0 when the dump parsed (offline) or parsed with at least one
element (live); 1 when the file/script output was unreadable or malformed,
or the live dump produced no elements; 2 when ``--live`` is used off macOS.
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.drivers.ax import (  # noqa: E402
    AxNode, AxParseError, AxSnapshot, parse_ax_dump, to_elements,
)

DEFAULT_LIMIT = 10
DEFAULT_DEPTH = 8
DEFAULT_MAX_NODES = 800
# A hosted macOS runner can take longer than 90 s to walk TextEdit's AX tree
# under load (run 52278578681 timed out at 90 s); the job cap is 15 minutes.
LIVE_TIMEOUT_SECONDS = 180

# JXA program run with `osascript -l JavaScript -e <JXA> -- app depth max`.
# argv[0] is the application process name ("" = frontmost process),
# argv[1] the depth cap, argv[2] the node budget. Nothing is interpolated
# into this source: every user value arrives through run(argv).
JXA_SCRIPT = r"""ObjC.import('Foundation');

function run(argv) {
  var args = argv || [];
  if (args.length > 0 && args[0] === "--") {
    args = args.slice(1);
  }
  var appName = args.length > 0 ? String(args[0]) : "";
  var maxDepth = args.length > 1 ? parseInt(String(args[1]), 10) : 8;
  var maxNodes = args.length > 2 ? parseInt(String(args[2]), 10) : 800;
  if (!(maxDepth >= 0)) { maxDepth = 8; }
  if (!(maxNodes >= 1)) { maxNodes = 800; }

  function safe(fn, fallback) {
    try {
      var value = fn();
      return (value === undefined || value === null) ? fallback : value;
    } catch (err) {
      return fallback;
    }
  }
  function toText(value) {
    if (value === undefined || value === null) { return ""; }
    try { return String(value); } catch (err) { return ""; }
  }
  function toInt(value) {
    var n = Number(value);
    return isFinite(n) ? Math.round(n) : null;
  }
  function toBool(value) {
    if (typeof value === "boolean") { return value; }
    if (typeof value === "number") { return value !== 0; }
    var s = toText(value).toLowerCase();
    return s === "true" || s === "1" || s === "yes";
  }
  function pairOf(getter) {
    var raw = safe(getter, null);
    if (!raw || typeof raw.length !== "number" || raw.length < 2) { return null; }
    var a = toInt(raw[0]);
    var b = toInt(raw[1]);
    if (a === null || b === null) { return null; }
    return [a, b];
  }
  function makeNode(el, roleOverride) {
    var role = toText(safe(function () { return el.role(); }, "")).trim();
    var node = {
      AXRole: roleOverride || role || "AXUnknown",
      AXTitle: toText(safe(function () { return el.title(); }, "")),
      AXValue: toText(safe(function () { return el.value(); }, "")),
      AXEnabled: toBool(safe(function () { return el.enabled(); }, true)),
      AXChildren: []
    };
    var pos = pairOf(function () { return el.position(); });
    var size = pairOf(function () { return el.size(); });
    if (pos && size) {
      node.AXPosition = { x: pos[0], y: pos[1] };
      node.AXSize = { width: size[0], height: size[1] };
    }
    return node;
  }

  var se = Application('System Events');
  var procs = [];
  try {
    procs = se.applicationProcesses();
  } catch (err) {
    throw new Error("cannot list application processes (System Events / Accessibility permission?): " + err);
  }

  var target = null;
  var fallback = null;
  var wanted = appName.toLowerCase();
  for (var i = 0; i < procs.length; i++) {
    var p = procs[i];
    var pname = toText(safe(function () { return p.name(); }, ""));
    if (appName) {
      if (pname === appName) { target = p; break; }
      if (!fallback && pname.toLowerCase() === wanted) { fallback = p; }
    } else if (safe(function () { return p.frontmost(); }, false) === true) {
      target = p;
      break;
    }
  }
  if (!target && fallback) { target = fallback; }
  if (!target) {
    throw new Error(appName ? "application process not found: " + appName
                            : "no frontmost application process found");
  }

  var appTitle = toText(safe(function () { return target.name(); }, "")) || appName || "unknown";
  var root = makeNode(target, "AXApplication");
  root.AXRole = "AXApplication";
  var built = 1;
  var queue = [{ el: target, node: root, depth: 0 }];

  while (queue.length > 0 && built < maxNodes) {
    var item = queue.shift();
    if (item.depth >= maxDepth) { continue; }
    var kids = safe(function () { return item.el.uiElements(); }, []);
    var count = (kids && typeof kids.length === "number") ? kids.length : 0;
    for (var j = 0; j < count && built < maxNodes; j++) {
      var kid = kids[j];
      if (!kid) { continue; }
      var childNode = makeNode(kid, "");
      item.node.AXChildren.push(childNode);
      built += 1;
      queue.push({ el: kid, node: childNode, depth: item.depth + 1 });
    }
  }

  var windowTitle = "";
  for (var k = 0; k < root.AXChildren.length; k++) {
    var child = root.AXChildren[k];
    if (child.AXRole === "AXWindow" && child.AXTitle) {
      windowTitle = child.AXTitle;
      break;
    }
  }

  var out = {
    app: appTitle,
    window: windowTitle || appTitle,
    AXRole: "AXApplication",
    AXTitle: appTitle,
    AXValue: root.AXValue,
    AXEnabled: root.AXEnabled,
    AXChildren: root.AXChildren
  };
  if (root.AXPosition && root.AXSize) {
    out.AXPosition = root.AXPosition;
    out.AXSize = root.AXSize;
  }
  return JSON.stringify(out);
}
"""


# -- pure helpers ---------------------------------------------------------
def _build_script() -> str:
    """The constant JXA program; user values travel through argv only."""
    return JXA_SCRIPT


def count_nodes(node: AxNode) -> int:
    """Nodes in a parsed tree, root included."""
    return 1 + sum(count_nodes(child) for child in node.children)


def drop_reasons(node: AxNode) -> list[str]:
    """Every recorded drop reason in the tree, with role and title."""
    reasons: list[str] = []
    if node.drop_reason is not None:
        label = node.title or node.value
        reasons.append(f"{node.role}({label!r}): {node.drop_reason}")
    for child in node.children:
        reasons.extend(drop_reasons(child))
    return reasons


def format_report(snapshot: AxSnapshot, limit: int = DEFAULT_LIMIT) -> str:
    """Multi-line summary: app, window, counts, drop reasons, first N elements."""
    elements = to_elements(snapshot)
    reasons = drop_reasons(snapshot.root)
    lines = [
        f"app: {snapshot.app or '-'}",
        f"window: {snapshot.window or '-'}",
        f"nodes: {count_nodes(snapshot.root)}",
        f"elements: {len(elements)}",
        f"reasons: {len(reasons)}",
    ]
    for reason in reasons[:5]:
        lines.append(f"  ! {reason}")
    if len(reasons) > 5:
        lines.append(f"  ! ... {len(reasons) - 5} more")
    for element in elements[:max(0, limit)]:
        lines.append(f"#{element.ref} {element.role} {element.name!r} "
                     f"bounds={element.bounds} enabled={element.enabled}")
    return "\n".join(lines)


def load_dump(path: Path) -> dict:
    """Read one JSON dump; raises OSError/JSONDecodeError on bad input."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


# -- live walk (macOS only: osascript + System Events / JXA) ----------------
def live_argv(app: str = "", depth: int = DEFAULT_DEPTH,
              max_nodes: int = DEFAULT_MAX_NODES) -> list[str]:
    """osascript argv list; user values are separate args, never source."""
    return [
        "osascript", "-l", "JavaScript", "-e", _build_script(),
        "--", str(app or ""), str(int(depth)), str(int(max_nodes)),
    ]


def walk_live(app: str = "", depth: int = DEFAULT_DEPTH,
              max_nodes: int = DEFAULT_MAX_NODES,
              timeout: float = LIVE_TIMEOUT_SECONDS) -> dict:
    """Run the JXA walker with osascript (no shell) and return the raw dump."""
    try:
        proc = subprocess.run(
            live_argv(app, depth, max_nodes),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"osascript not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"osascript timed out after {timeout:g}s walking "
            f"{app or 'frontmost application'}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"osascript exited {proc.returncode}: {detail or 'no output'}")
    text = (proc.stdout or "").strip()
    if not text:
        raise RuntimeError("osascript produced no output (empty AX dump)")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"osascript output is not JSON: {exc}") from exc


# -- CLI ------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse a saved macOS AX dump, or walk the live AX tree "
                    "through System Events on macOS.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dump-file", type=Path,
                      help="saved JSON dump to parse (offline, any OS)")
    mode.add_argument("--live", action="store_true",
                      help="walk the real AX tree via osascript/JXA (macOS)")
    parser.add_argument("--app", default="",
                        help="live mode: application process name "
                             "(default: frontmost process)")
    parser.add_argument("--save", type=Path,
                        help="live mode: write the raw dump here")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"elements to print (default {DEFAULT_LIMIT})")
    parser.add_argument("--depth", type=int, default=DEFAULT_DEPTH,
                        help=f"live walk depth cap (default {DEFAULT_DEPTH})")
    parser.add_argument("--max-nodes", type=int, default=DEFAULT_MAX_NODES,
                        help=f"live walk node cap (default {DEFAULT_MAX_NODES})")
    parser.add_argument("--print-script", action="store_true",
                        help="print the JXA program and exit 0 (no osascript)")
    args = parser.parse_args(argv)

    if args.print_script:
        print(_build_script())
        return 0
    if not args.live and args.dump_file is None:
        parser.error("one of --dump-file, --live or --print-script is required")

    if args.live:
        system = platform.system()
        if system != "Darwin":
            print(f"live AX requires macOS (Darwin); this host is {system}. "
                  "Use --dump-file for offline parsing or --print-script to "
                  "inspect the JXA program.", file=sys.stderr)
            return 2
        try:
            dump = walk_live(app=args.app, depth=args.depth,
                             max_nodes=args.max_nodes)
        except RuntimeError as exc:
            print(f"live AX walk failed: {exc}", file=sys.stderr)
            return 1
        if args.save:
            args.save.parent.mkdir(parents=True, exist_ok=True)
            args.save.write_text(json.dumps(dump, indent=2, ensure_ascii=False),
                                 encoding="utf-8")
            print(f"saved {args.save}")
    else:
        try:
            dump = load_dump(args.dump_file)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"cannot read dump {args.dump_file}: {exc}", file=sys.stderr)
            return 1

    try:
        snapshot = parse_ax_dump(dump)
    except AxParseError as exc:
        print(f"malformed AX dump: {exc}", file=sys.stderr)
        return 1

    print(format_report(snapshot, args.limit))
    if args.live and not to_elements(snapshot):
        print("live AX dump parsed but contains no elements with geometry",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
