#!/usr/bin/env python
"""Windows UIA smoke: one UI Automation dump through the driver, offline or live.

Offline (any OS, no Windows desktop needed):

    python scripts/uia_smoke.py --dump-file dump.json [--limit 10]

Live (Windows with an interactive desktop):

    python scripts/uia_smoke.py --live [--save dump.json] [--limit 10]
                                [--depth 6] [--timeout 30] [--print-script]

Offline mode reads a saved JSON dump, parses it with
``savvy.drivers.uia.parse_dump`` and prints the summary and the first N
elements. Live mode runs the driver's PowerShell walker
(``System.Windows.Automation``) against the desktop, optionally saves the raw
dump, and prints the same summary.

Exit codes: 0 when the dump parsed (offline) or parsed with at least one
element (live); 1 when the file was unreadable or malformed, or the live dump
produced no elements; 2 when ``--live`` is used off Windows.
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.drivers.uia import (  # noqa: E402
    MAX_ELEMENTS, _PS_SCRIPT, dump_text, parse_dump,
)

DEFAULT_LIMIT = 10
DEFAULT_DEPTH = 6
DEFAULT_TIMEOUT = 30


def format_report(elements: list[dict], limit: int = DEFAULT_LIMIT) -> str:
    """Multi-line summary: counts and the first N parsed elements."""
    lines = [f"elements: {len(elements)}"]
    for element in elements[:max(0, limit)]:
        lines.append(
            f"#{element['ref']} {element['role']} {element['name']!r} "
            f"bounds={element['bounds']} enabled={element['enabled']}")
    return "\n".join(lines)


def load_dump(path: Path) -> list[dict]:
    """Read one JSON dump and parse it with the UIA driver."""
    return parse_dump(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse a saved UIA dump, or walk the live Windows desktop.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dump-file", type=Path,
                      help="saved JSON dump to parse (offline, any OS)")
    mode.add_argument("--live", action="store_true",
                      help="walk the real Windows UI Automation tree")
    parser.add_argument("--save", type=Path, help="live mode: write the raw dump here")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"elements to print (default {DEFAULT_LIMIT})")
    parser.add_argument("--depth", type=int, default=DEFAULT_DEPTH,
                        help=f"live walk depth cap (default {DEFAULT_DEPTH})")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"live walk timeout in seconds (default {DEFAULT_TIMEOUT})")
    parser.add_argument("--print-script", action="store_true",
                        help="print the PowerShell walker and exit 0")
    args = parser.parse_args(argv)

    if args.print_script:
        print(_PS_SCRIPT)
        return 0
    if not args.live and args.dump_file is None:
        parser.error("one of --dump-file, --live or --print-script is required")

    if args.live:
        if platform.system() != "Windows":
            print("live UIA walk needs Windows (got %s)" % platform.system(),
                  file=sys.stderr)
            return 2
        raw = dump_text(max_depth=args.depth, timeout_s=args.timeout)
        if not raw.strip():
            print("live UIA walk produced no output (powershell missing or UIA failed)",
                  file=sys.stderr)
            return 1
        if args.save:
            args.save.parent.mkdir(parents=True, exist_ok=True)
            args.save.write_text(raw, encoding="utf-8")
            print(f"saved {args.save}")
    else:
        try:
            raw = Path(args.dump_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"cannot read dump {args.dump_file}: {exc}", file=sys.stderr)
            return 1
        try:
            json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"malformed UIA dump {args.dump_file}: {exc}", file=sys.stderr)
            return 1

    elements = parse_dump(raw)
    print(format_report(elements, min(args.limit, MAX_ELEMENTS)))
    if args.live and not elements:
        print("FAIL: live UIA dump produced 0 elements", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
