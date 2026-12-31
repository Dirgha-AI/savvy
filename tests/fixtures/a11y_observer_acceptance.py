#!/usr/bin/env python3
"""Read-only real-application acceptance of LiveA11y -> Observer."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from savvy.a11y_live import LiveA11y  # noqa: E402
from savvy.observe import Observer  # noqa: E402


def verify_observer(a11y, expected_names) -> dict[str, object]:
    """Read through the real integration, requiring visible-named geometry."""
    names = tuple(str(name).strip() for name in expected_names)
    if not names or len(names) > 16 or any(not name for name in names):
        raise ValueError("expected_names needs 1 to 16 nonempty names")
    observation = Observer(
        capture=lambda _width, _height: b"\x80" * 4,
        uia=a11y.rows, width=2, height=2).observe()
    if observation.frame is None or observation.error is not None:
        raise RuntimeError(f"Observer rejected the perception pass: {observation.error}")
    visible_names = {
        element.name.casefold() for element in observation.elements
        if element.enabled and element.bounds is not None
        and element.bounds[2] > 0 and element.bounds[3] > 0
    }
    missing = [name for name in names if name.casefold() not in visible_names]
    if missing:
        raise RuntimeError(
            f"LiveA11y -> Observer omitted expected controls: {missing}")
    return {"platform": a11y.platform, "backend": a11y.last_source,
            "matched_names": list(names), "observer_elements": len(observation.elements),
            "frame": "2x2 synthetic"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=["linux", "macos", "windows"])
    parser.add_argument("--expect", action="append", required=True,
                        help="expected fixture accessible name; repeat for each control")
    parser.add_argument("--app", default="", help="optional macOS application process name")
    parser.add_argument("--max-depth", type=int, default=16)
    parser.add_argument("--max-nodes", type=int, default=5000)
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args(argv)
    if min(args.max_depth, args.max_nodes, args.timeout) <= 0:
        parser.error("bounds and timeout must be positive")
    live = LiveA11y(platform=args.platform, max_depth=args.max_depth,
                    max_nodes=args.max_nodes, timeout=args.timeout, ax_app=args.app)
    try:
        result = verify_observer(live, args.expect)
    except Exception as exc:
        print(f"FAIL: LiveA11y -> Observer acceptance: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    print("PASS: LiveA11y -> Observer " + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
