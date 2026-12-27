"""DOM state probe client + UI state model for the state-aware agent loop.

The benchmark apps load ``apps/probe.js`` (injected by ``apps/server.py``),
which pushes a compact snapshot of the live page to ``POST /api/<app>/probe``
whenever the DOM changes: the focused element, visible editable fields,
buttons with their enabled/disabled state, and list rows with their selected
state. :class:`UiState` parses that snapshot and answers the precondition
questions the loop asks before acting:

* is a text field focused, and is it empty?
* is the clicked control a disabled button, and is a row selected?
* where is the next empty text field to advance to?
* which interactive element is under a click point?

The probe is read-only observation (the same role an accessibility-tree
observer plays in Savvy's native loop); it never supplies click coordinates
for task targets — the model still grounds every action from the screenshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field


def _rect_contains(rect, x: float, y: float) -> bool:
    if not rect or len(rect) != 4:
        return False
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


def _rect_area(rect) -> float:
    if not rect or len(rect) != 4:
        return 0.0
    return max(0.0, float(rect[2])) * max(0.0, float(rect[3]))


def rect_center(rect) -> tuple[float, float]:
    rx, ry, rw, rh = rect
    return round(float(rx) + float(rw) / 2.0, 2), round(float(ry) + float(rh) / 2.0, 2)


@dataclass
class UiState:
    app: str = ""
    seq: int = 0
    ts: float = 0.0
    viewport: tuple[int, int] = (1280, 800)
    focused: dict | None = None
    editables: list[dict] = field(default_factory=list)
    buttons: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    nav: list[dict] = field(default_factory=list)

    @classmethod
    def from_snapshot(cls, snap: dict | None) -> "UiState":
        if not isinstance(snap, dict) or not snap:
            return cls()
        vp = snap.get("viewport") or [1280, 800]
        try:
            viewport = (int(vp[0]), int(vp[1]))
        except Exception:  # noqa: BLE001
            viewport = (1280, 800)
        return cls(
            app=str(snap.get("app") or ""),
            seq=int(snap.get("seq") or 0),
            ts=float(snap.get("ts") or 0.0),
            viewport=viewport,
            focused=snap.get("focused") if isinstance(snap.get("focused"), dict) else None,
            editables=[e for e in snap.get("editables") or [] if isinstance(e, dict)],
            buttons=[b for b in snap.get("buttons") or [] if isinstance(b, dict)],
            rows=[r for r in snap.get("rows") or [] if isinstance(r, dict)],
            nav=[n for n in snap.get("nav") or [] if isinstance(n, dict)],
        )

    @property
    def available(self) -> bool:
        """True once the page has pushed at least one snapshot."""
        return self.seq > 0

    # -- focus / fields -------------------------------------------------
    def focused_editable(self) -> dict | None:
        for e in self.editables:
            if e.get("focused"):
                return e
        if self.focused and self.focused.get("editable"):
            return self.focused
        return None

    def first_empty_editable(self) -> dict | None:
        for e in self.editables:
            if not str(e.get("value") or "").strip():
                return e
        return None

    def first_editable(self) -> dict | None:
        return self.editables[0] if self.editables else None

    def next_empty_editable(self, after: dict | None) -> dict | None:
        """First empty editable field after ``after`` in DOM order (no wrap-around)."""
        if after is None:
            return self.first_empty_editable()
        idx = -1
        for i, e in enumerate(self.editables):
            if e is after or (e.get("id") and e.get("id") == after.get("id")) or e.get("rect") == after.get("rect"):
                idx = i
                break
        for e in self.editables[idx + 1:]:
            if not str(e.get("value") or "").strip():
                return e
        return None

    # -- selection / buttons --------------------------------------------
    def selected_rows(self) -> list[dict]:
        return [r for r in self.rows if r.get("selected")]

    def disabled_buttons(self) -> list[dict]:
        return [b for b in self.buttons if b.get("disabled")]

    def button_labels(self) -> list[str]:
        seen: list[str] = []
        for b in self.buttons:
            text = str(b.get("text") or "").strip()
            if text and text not in seen:
                seen.append(text)
        return seen

    def disabled_labels(self) -> list[str]:
        seen: list[str] = []
        for b in self.disabled_buttons():
            text = str(b.get("text") or "").strip()
            if text and text not in seen:
                seen.append(text)
        return seen

    # -- hit testing -----------------------------------------------------
    def hit_test(self, x: float, y: float) -> dict | None:
        """Return the topmost interactive element at (x, y), or None.

        Controls (buttons, editable fields) win over rows/nav; among the same
        class the smallest containing rectangle wins.
        """
        candidates: list[tuple[int, float, str, dict]] = []
        for b in self.buttons:
            if _rect_contains(b.get("rect"), x, y):
                candidates.append((0, _rect_area(b.get("rect")), "button", b))
        for e in self.editables:
            if _rect_contains(e.get("rect"), x, y):
                candidates.append((0, _rect_area(e.get("rect")), "editable", e))
        for r in self.rows:
            if _rect_contains(r.get("rect"), x, y):
                candidates.append((1, _rect_area(r.get("rect")), "row", r))
        for n in self.nav:
            if _rect_contains(n.get("rect"), x, y):
                candidates.append((1, _rect_area(n.get("rect")), "nav", n))
        if not candidates:
            return None
        candidates.sort(key=lambda c: (c[0], c[1]))
        _, _, kind, rec = candidates[0]
        out = dict(rec)
        out["kind"] = kind
        return out

    # -- prompt summary --------------------------------------------------
    def summary_lines(self) -> list[str]:
        lines: list[str] = []
        fe = self.focused_editable()
        if fe is not None:
            val = str(fe.get("value") or "")
            state = "empty" if not val else f'= "{val[:40]}"'
            lines.append(f"Focused field: {fe.get('label') or fe.get('id') or 'text field'} ({state})")
        else:
            lines.append("Focused field: none")
        sel = self.selected_rows()
        if sel:
            lines.append("Selected row: " + "; ".join(str(r.get("text") or "")[:60] for r in sel[:2]))
        else:
            lines.append("Selected row: none")
        dis = self.disabled_labels()
        lines.append("Disabled buttons: " + (", ".join(dis[:8]) if dis else "none"))
        if self.editables:
            parts = []
            for e in self.editables[:6]:
                val = str(e.get("value") or "")
                label = e.get("label") or e.get("id") or "field"
                parts.append(f'{label} ({"filled" if val else "empty"})')
            lines.append("Visible text fields: " + ", ".join(parts))
        else:
            lines.append("Visible text fields: none")
        labels = self.button_labels()
        if labels:
            shown = ", ".join(labels[:12])
            more = f" (+{len(labels) - 12} more)" if len(labels) > 12 else ""
            lines.append("Visible buttons: " + shown + more)
        return lines

    def summary(self) -> str:
        return "\n".join("- " + line for line in self.summary_lines())
