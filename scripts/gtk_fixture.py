#!/usr/bin/env python3
"""Tiny GTK3 window used as the AT-SPI acceptance fixture (Linux only).

Must be run on a machine with a display (Xvfb is fine), ``python3-gi`` and
``gir1.2-gtk-3.0``. It exposes one label, one text entry, one button and one
check box so ``scripts/atspi_smoke.py --live`` has known accessible names to
find. Exits after ``--seconds`` or when the window is closed.
"""
from __future__ import annotations

import argparse
import sys

WINDOW_TITLE = "AT-SPI Acceptance Fixture"
LABEL_TEXT = "Hello from AT-SPI"
BUTTON_TEXT = "Press Me"
CHECK_TEXT = "A checkbox"
CLICKED_TEXT = "Button clicked"
ENTRY_PREFIX = "Entry: "


def build_window():
    """Build and return the GTK window (imports gi lazily)."""
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    window = Gtk.Window(title=WINDOW_TITLE)
    window.set_default_size(420, 220)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_border_width(12)

    label = Gtk.Label(label=LABEL_TEXT)
    entry = Gtk.Entry()
    entry.set_placeholder_text("type here")
    button = Gtk.Button(label=BUTTON_TEXT)
    check = Gtk.CheckButton(label=CHECK_TEXT)

    # State changes the live gate reads back through AT-SPI after real input:
    # clicking the button renames the label, typing into the entry mirrors it.
    button.connect("clicked", lambda _button: label.set_text(CLICKED_TEXT))
    entry.connect("changed",
                  lambda widget: label.set_text(ENTRY_PREFIX + widget.get_text()))

    for widget in (label, entry, button, check):
        box.pack_start(widget, False, False, 0)
    window.add(box)
    window.connect("destroy", Gtk.main_quit)
    return window


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GTK fixture window for AT-SPI smoke")
    parser.add_argument("--seconds", type=int, default=20, help="auto-quit after N seconds")
    args = parser.parse_args(argv)
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import GLib, Gtk
    except (ImportError, ValueError) as exc:
        print(f"gtk fixture unavailable: {exc}", file=sys.stderr)
        return 2

    window = build_window()
    window.show_all()
    if args.seconds > 0:
        GLib.timeout_add_seconds(args.seconds, lambda: (Gtk.main_quit(), False)[1])
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
