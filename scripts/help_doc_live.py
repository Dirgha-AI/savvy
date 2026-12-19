#!/usr/bin/env python
"""Live help-doc maker: one UIA pass -> a searchable cheat sheet.

    python scripts/help_doc_live.py [--out docs/help] [--max-elements 60]

Read-only: it never clicks, types, focuses a window or opens a microphone. It
reuses ``live_observe.build_observation`` (one screen capture + one UIA dump),
turns the fused element table into an ``AppHelp`` (``helpdocs.build_app_help``),
prints the markdown and saves the JSON index under ``--out`` so the overlay
tooltip can search it later.

The purpose text is a *guess* from control role and name (rendered as
"likely ...") - it is never presented as ground truth. A generated doc can
miss custom-drawn controls the accessibility tree does not expose.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_observe import build_observation  # noqa: E402
from savvy.helpdocs import HelpIndex, build_app_help, render_markdown, save  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Make a help doc for the desktop from one read-only UIA pass.")
    parser.add_argument("--out", default=str(ROOT / "docs" / "help"),
                        help="directory for the JSON index (default: docs/help)")
    parser.add_argument("--app", default="windows-desktop", help="app name used in the doc")
    parser.add_argument("--max-elements", type=int, default=60,
                        help="cap on controls kept (reading order)")
    args = parser.parse_args(argv)

    obs = build_observation()
    elements = list(obs.elements)[: max(0, args.max_elements)]
    if not elements:
        reason = f": {' '.join(str(obs.error).split())}" if obs.error else ""
        print(f"no elements observed{reason}")
        return 1

    window = next((e.name for e in elements if e.name), "desktop")
    help_doc = build_app_help(elements, app=args.app, window=window)
    print(render_markdown(help_doc))

    path = save(Path(args.out), help_doc)
    index = HelpIndex([help_doc])
    hits = index.search(window, limit=3)
    print(f"\nsaved {path} ({len(help_doc.controls)} controls, "
          f"{len(hits)} search hits for {window!r})")
    for ref, name, score in hits:
        print(f"  #{ref} {name} ({score:.1f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
