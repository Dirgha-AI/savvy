#!/usr/bin/env python
"""Read-only live observation: one screen capture, one UIA dump, one fused table.

    python scripts/live_observe.py [--width 640] [--height 360]
                                   [--max-elements 10] [--json]

This script only reads. It captures the screen once and walks the UI Automation
tree once, then fuses both channels into the same numbered element table the
planner would be shown (locate.fuse). It never clicks, types, focuses a window
or opens a microphone -- the UIA driver only reads names, roles, bounds and
state.

The pass itself is fail-soft (Observer records a failing source in
Observation.error and keeps the rest), but the exit code is not: 0 when the
capture succeeded, 1 when it failed -- still printing the UIA part, which is
all a capture failure leaves us with. A UIA failure alone stays exit 0: the
frame was observed and the failure is reported in the output.

`build_observation` takes injectable sources (None means the real driver, so
tests pass fakes and never touch the screen or PowerShell), and
`format_text` / `format_json` render an Observation without any I/O.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.observe import Observation, Observer  # noqa: E402

LIVE_WIDTH = 640
LIVE_HEIGHT = 360
DEFAULT_MAX_ELEMENTS = 10


def build_observation(capture=None, uia=None,
                      width: int = LIVE_WIDTH,
                      height: int = LIVE_HEIGHT) -> Observation:
    """Run one read-only pass; return the Observation (never raises).

    ``capture`` is called as ``capture(width, height)`` and ``uia`` as
    ``uia()``. Passing None wires in the real driver for that channel, so
    tests always inject both fakes to stay off the OS.
    """
    if uia is None:
        from savvy.drivers.uia import dump_tree

        uia = dump_tree
    return Observer(capture=capture, uia=uia,
                    width=width, height=height).observe()


def format_text(obs: Observation, max_elements: int = DEFAULT_MAX_ELEMENTS) -> str:
    """Compact multi-line summary: size, capture state, changed blocks, elements."""
    capture = "capture ok" if obs.frame is not None else "capture failed"
    count = len(obs.elements)
    lines = [f"{obs.width}x{obs.height} | {capture} | {len(obs.changed)} changed | "
             f"{count} element{'' if count == 1 else 's'}"]
    shown = obs.elements[:max(0, max_elements)]
    for element in shown:
        where = ""
        if element.bounds is not None:
            x, y, w, h = element.bounds
            where = f" at ({x},{y}) {w}x{h}"
        lines.append(f"  #{element.ref} {element.role} {element.name} "
                     f"({element.source}){where}")
    if count > len(shown):
        lines.append(f"  +{count - len(shown)} more")
    if obs.error:
        lines.append(f"error: {' '.join(str(obs.error).split())}")
    return "\n".join(lines)


def format_json(obs: Observation) -> str:
    """One JSON object per observation; the frame bytes themselves are not dumped."""
    payload = {
        "width": obs.width,
        "height": obs.height,
        "captured": obs.frame is not None,
        "changed": [list(origin) for origin in obs.changed],
        "elements": [
            {
                "ref": element.ref,
                "source": element.source,
                "role": element.role,
                "name": element.name,
                "bounds": list(element.bounds) if element.bounds is not None else None,
                "enabled": element.enabled,
                "score": element.score,
            }
            for element in obs.elements
        ],
        "error": obs.error,
    }
    return json.dumps(payload, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only live observation: capture once, UIA once, fuse elements.")
    parser.add_argument("--width", type=int, default=LIVE_WIDTH)
    parser.add_argument("--height", type=int, default=LIVE_HEIGHT)
    parser.add_argument("--max-elements", type=int, default=DEFAULT_MAX_ELEMENTS,
                        help=f"elements shown in text mode (default {DEFAULT_MAX_ELEMENTS})")
    parser.add_argument("--json", action="store_true",
                        help="print the Observation as JSON")
    args = parser.parse_args(argv)
    if args.width <= 0 or args.height <= 0:
        print(f"live_observe: width and height must be positive, got "
              f"{args.width}x{args.height}", file=sys.stderr)
        return 1

    observation = build_observation(width=args.width, height=args.height)
    if args.json:
        print(format_json(observation))
    else:
        print(format_text(observation, max_elements=args.max_elements))

    if observation.frame is None:
        print(f"live_observe: screen capture failed; the UIA part above is partial "
              f"({observation.error or 'no detail'})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
