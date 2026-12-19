#!/usr/bin/env python
"""AT-SPI smoke: one accessibility dump through the driver, offline or live.

Offline (any OS, no display needed):

    python scripts/atspi_smoke.py --dump-file dump.json [--limit 10]

Live (Linux with a display and an AT-SPI bus):

    python scripts/atspi_smoke.py --live [--save dump.json]
                                   [--limit 10] [--depth 16] [--max-nodes 5000]

Offline mode reads a saved JSON dump, parses it with
``savvy.drivers.atspi.parse_atspi_dump`` and prints the summary, the reasons
anything was dropped, and the first N elements. Live mode walks the desktop
accessibility tree with gi's ``Atspi`` -- imported lazily, so importing this
module never needs D-Bus or gi -- serialises the tree to the driver's JSON
shape, prints the same summary and (with ``--save``) keeps the raw dump.

The exit code is 0 when the dump parsed (even with recorded reasons: a dump
with missing geometry still parses, fail-soft, by design), 1 when the file or
the live bus could not be read at all.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.drivers.atspi import (  # noqa: E402
    AtspiNode, AtspiSnapshot, parse_atspi_dump, to_elements,
)

DEFAULT_LIMIT = 10
DEFAULT_DEPTH = 16
DEFAULT_MAX_NODES = 5000


# -- pure helpers ---------------------------------------------------------
def count_nodes(node: AtspiNode) -> int:
    """Nodes in a parsed tree, root included."""
    return 1 + sum(count_nodes(child) for child in node.children)


def format_report(snapshot: AtspiSnapshot, limit: int = DEFAULT_LIMIT) -> str:
    """Multi-line summary: app, counts, drop reasons, first N elements."""
    visible = to_elements(snapshot)
    total = to_elements(snapshot, visible_only=False)
    lines = [
        f"app: {snapshot.app or '-'}",
        f"nodes: {count_nodes(snapshot.root)}",
        f"elements: {len(visible)} visible / {len(total)} total",
        f"reasons: {len(snapshot.reasons)}",
    ]
    for reason in snapshot.reasons[:5]:
        lines.append(f"  ! {reason}")
    if len(snapshot.reasons) > 5:
        lines.append(f"  ! ... {len(snapshot.reasons) - 5} more")
    for element in visible[:max(0, limit)]:
        lines.append(f"#{element.ref} {element.role} {element.name!r} "
                     f"bounds={element.bounds} enabled={element.enabled}")
    return "\n".join(lines)


def load_dump(path: Path) -> dict:
    """Read one JSON dump; raises OSError/JSONDecodeError on bad input."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


# -- live walk (Linux only; gi imported lazily) ----------------------------
def _import_atspi():
    """gi.repository.Atspi, or a RuntimeError explaining what is missing."""
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except (ImportError, ValueError) as exc:
        raise RuntimeError(
            f"live mode needs gi + Atspi (python3-gi, gir1.2-atspi-2.0): {exc}"
        ) from exc
    return Atspi


def _call(getter, default):
    """Accessible calls raise GLib errors for defunct apps: fail soft."""
    try:
        value = getter()
    except Exception:
        return default
    return default if value is None else value


def _state_name(state: object) -> str:
    nick = getattr(state, "value_nick", None)
    if nick:
        return str(nick).upper()
    return str(state).rsplit(".", 1)[-1].upper()


def _state_names(state_set: object) -> list[str]:
    if state_set is None:
        return []
    try:
        states = state_set.get_states()
    except Exception:
        return []
    return [_state_name(state) for state in states or ()]


def _extents(accessible: object, atspi: object) -> list[int] | None:
    """[x, y, w, h] on screen from Atspi.Rect / pyatspi BoundingBox / tuple."""
    try:
        rect = accessible.get_extents(atspi.CoordType.SCREEN)
    except Exception:
        return None
    if rect is None:
        return None
    if hasattr(rect, "width"):
        return [int(rect.x), int(rect.y), int(rect.width), int(rect.height)]
    if isinstance(rect, (tuple, list)) and len(rect) >= 4:
        return [int(part) for part in rect[:4]]
    return None


def serialize_accessible(accessible: object, atspi: object, depth: int = 0,
                         max_depth: int = DEFAULT_DEPTH,
                         budget: list[int] | None = None) -> dict:
    """One accessible object -> the driver's JSON node, children included.

    ``atspi`` only supplies ``CoordType.SCREEN``, so tests pass a stub and
    never need gi. ``budget`` is a one-item node counter shared across the
    whole walk; the tree is cut at ``max_depth`` or when it runs out.
    """
    if budget is None:
        budget = [DEFAULT_MAX_NODES]
    budget[0] -= 1
    node = {
        "role": str(_call(accessible.get_role_name, "")),
        "name": str(_call(accessible.get_name, "")),
        "description": str(_call(accessible.get_description, "")),
        "states": _state_names(_call(accessible.get_state_set, None)),
    }
    extents = _extents(accessible, atspi)
    if extents is not None:
        node["extents"] = extents
    if depth >= max_depth:
        return node
    child_count = _call(accessible.get_child_count, 0)
    children = []
    for index in range(child_count):
        if budget[0] <= 0:
            break
        child = _call(lambda i=index: accessible.get_child_at_index(i), None)
        if child is None:
            continue
        children.append(serialize_accessible(child, atspi, depth + 1,
                                             max_depth, budget))
    if children:
        node["children"] = children
    return node


def walk_live(max_depth: int = DEFAULT_DEPTH,
              max_nodes: int = DEFAULT_MAX_NODES) -> dict:
    """Whole desktop accessibility tree as a driver-shaped dump wrapper."""
    atspi = _import_atspi()
    try:
        atspi.init()
    except Exception:
        pass  # already initialised is not an error
    desktop = atspi.get_desktop(0)
    if desktop is None:
        raise RuntimeError(
            "no AT-SPI desktop: is an accessibility bus running? "
            "(dbus-run-session + at-spi-bus-launcher, DISPLAY set)")
    root = serialize_accessible(desktop, atspi, max_depth=max_depth,
                                budget=[max_nodes])
    return {
        "app": root.get("name") or "desktop",
        "source": "atspi-live",
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "root": root,
    }


# -- CLI ------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse a saved AT-SPI dump, or walk the live Linux bus.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dump-file", type=Path,
                      help="saved JSON dump to parse (offline, any OS)")
    mode.add_argument("--live", action="store_true",
                      help="walk the real AT-SPI desktop tree (Linux)")
    parser.add_argument("--save", type=Path,
                        help="live mode: write the raw dump here")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"elements to print (default {DEFAULT_LIMIT})")
    parser.add_argument("--depth", type=int, default=DEFAULT_DEPTH,
                        help=f"live walk depth cap (default {DEFAULT_DEPTH})")
    parser.add_argument("--max-nodes", type=int, default=DEFAULT_MAX_NODES,
                        help=f"live walk node cap (default {DEFAULT_MAX_NODES})")
    args = parser.parse_args(argv)

    if args.live:
        try:
            dump = walk_live(max_depth=args.depth, max_nodes=args.max_nodes)
        except Exception as exc:
            print(f"live AT-SPI walk failed: {exc}", file=sys.stderr)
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

    print(format_report(parse_atspi_dump(dump), args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
