"""Explicitly live window-management CLI. All mutations stay dry-run by default."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Mapping, Sequence


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         runner=None) -> int:
    from .display_topology import TopologyError
    from .live_probe import LiveProbeError
    from .native_window import live_window_manager
    from .window_manager import WindowError

    parser = argparse.ArgumentParser(
        prog="savvy window",
        description="List and manage native windows. Requires SAVVY_LIVE=1; "
                    "dispatch additionally requires SAVVY_WINDOW_DISPATCH=1.")
    parser.add_argument("action", choices=("list", "focus", "move", "resize", "minimize"))
    parser.add_argument("target", nargs="?", help="window id, exact title, or unique title substring")
    parser.add_argument("--x", type=int, help="destination x, or display-relative x with --display")
    parser.add_argument("--y", type=int)
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("--display", help="destination display id (moves are display-relative)")
    parser.add_argument("--no-clamp", action="store_true", help="do not clamp an in-display destination")
    parser.add_argument("--approval-id", help="unsupported: opaque ids are always refused")
    parser.add_argument("--receipts", type=Path, help="hash-only window.action receipt log")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        from .receipts import ReceiptLog
        receipts = ReceiptLog(args.receipts) if args.receipts else None
        kwargs = {"receipts": receipts} if runner is None else {
            "receipts": receipts, "runner": runner,
        }
        manager = live_window_manager(env=env, **kwargs)
        if args.action == "list":
            result = [window.to_dict() for window in manager.list_windows(include_hidden=True)]
        elif args.action in {"focus", "minimize"}:
            if args.target is None:
                parser.error(f"{args.action} requires a target")
            operation = manager.focus if args.action == "focus" else manager.minimize
            result = operation(args.target, approval_id=args.approval_id).to_dict()
        elif args.action == "move":
            if args.target is None or args.x is None or args.y is None:
                parser.error("move requires a target, --x and --y")
            result = manager.move(args.target, args.x, args.y, display_id=args.display,
                                  clamp=not args.no_clamp, approval_id=args.approval_id).to_dict()
        else:
            if args.target is None or args.width is None or args.height is None:
                parser.error("resize requires a target, --width and --height")
            result = manager.resize(args.target, args.width, args.height, display_id=args.display,
                                    clamp=not args.no_clamp, approval_id=args.approval_id).to_dict()
    except (WindowError, TopologyError, LiveProbeError, OSError) as exc:
        print(f"window action refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    if args.action != "list" and result["status"] not in {"executed", "planned"}:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
