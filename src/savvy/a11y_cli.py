"""``savvy a11y`` CLI: gated live accessibility-tree perception (``--live``)."""
from __future__ import annotations

import argparse
import json
import sys

from .a11y_live import LiveA11y, LiveA11yError, backend_for, platform_name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy a11y",
        description="Read the live OS accessibility tree (UIA/AX/AT-SPI); dry run by default.")
    parser.add_argument("--live", action="store_true",
                        help="read the real accessibility tree (default: describe the backend)")
    parser.add_argument("--platform", choices=["linux", "macos", "windows"],
                        help="override the detected platform (testing aid)")
    parser.add_argument("--app", help="macOS: application process name (default: frontmost)")
    parser.add_argument("--max-depth", type=int, default=16)
    parser.add_argument("--max-nodes", type=int, default=5000)
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)

    platform = platform_name(args.platform)
    backend = backend_for(platform)
    if not args.live:
        if args.json:
            print(json.dumps({"dry_run": True, **backend}, sort_keys=True))
        else:
            print(f"a11y: {platform}: dry run (pass --live to read the tree)")
            print(f"  backend: {backend['backend']} ({backend['requires']})")
            if backend["backend"] == "none":
                print(f"  no live accessibility backend for {platform!r}")
        return 0

    a11y = LiveA11y(platform=platform, require_live=False, ax_app=args.app or "",
                    max_depth=max(args.max_depth, 1), max_nodes=max(args.max_nodes, 1))
    try:
        summary = a11y.summary(include_sample=not args.json)
    except LiveA11yError as exc:
        print(f"a11y failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"a11y: {summary['platform']}: {summary['elements']} elements via "
              f"{summary['source']} (digest {summary['digest'][:12]})")
        for item in summary["sample"]:
            print(f"  #{item['ref']} {item['role']} {item['name']!r} {item['bounds']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
