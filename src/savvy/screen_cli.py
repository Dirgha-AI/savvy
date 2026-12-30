"""``savvy capture`` CLI: gated live display capture (``--live``)."""
from __future__ import annotations

import argparse
import json
import sys

from .drivers import screen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy capture",
        description="Capture a display or Windows virtual desktop as a gray frame.")
    parser.add_argument("--live", action="store_true",
                        help="run the real OS capture (default: list installed tools)")
    parser.add_argument("--width", type=int, default=screen.DEFAULT_WIDTH)
    parser.add_argument("--height", type=int, default=screen.DEFAULT_HEIGHT,
                        help="output height")
    parser.add_argument("--json", action="store_true", help="print the capture summary as JSON")
    parser.add_argument(
        "--display", dest="display_id", default="primary",
        help="Windows Screen.DeviceName, 'primary' (default) or 'virtual' for all displays")
    args = parser.parse_args(argv)

    platform = screen.platform_name()
    if not args.live:
        print(f"capture: {platform}: dry run (pass --live to capture)")
        for tool, present in screen.available_tools(platform).items():
            print(f"  {tool}: {'installed' if present else 'missing'}")
        if not screen.candidates(platform, args.width, args.height):
            print(f"  no capture driver for platform {platform!r}")
        return 0
    try:
        result = screen.capture_with(
            args.width, args.height, gate=False,
            display_id=args.display_id, capture_form="env")
    except screen.CaptureError as exc:
        print(f"capture failed: {exc}", file=sys.stderr)
        return 1
    summary = result.to_dict()
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        selected = f"{summary['display_id']}, " if summary.get("display_id") is not None else ""
        print(f"captured {summary['width']}x{summary['height']} via {summary['tool']} "
              f"({selected}{summary['bytes']} gray bytes, "
              f"{summary['distinct_values']} distinct values, "
              f"sha256 {summary['sha256'][:12]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
