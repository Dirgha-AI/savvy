from __future__ import annotations

from pathlib import Path

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

TOKENS = {
    "light": {
        "bg": "#f4f5f7",
        "surface": "#ffffff",
        "line": "#e2e4e9",
        "text": "#14161a",
        "muted": "#6b7280",
        "accent": "#2f5cf6",
        "accent_text": "#ffffff",
    },
    "dark": {
        "bg": "#0d1014",
        "surface": "#171b21",
        "line": "#2a3038",
        "text": "#eef1f5",
        "muted": "#9aa4b2",
        "accent": "#5b8cff",
        "accent_text": "#0b0d11",
    },
}

DENSITY = {
    "compact": {"pad": "6px 10px", "gap": "6px", "row": "26px", "font": "13px"},
    "comfortable": {"pad": "10px 16px", "gap": "10px", "row": "38px", "font": "14px"},
}


def _font_face() -> str:
    reg = (FONT_DIR / "LiberationSans-Regular.ttf").as_uri()
    bold = (FONT_DIR / "LiberationSans-Bold.ttf").as_uri()
    return f"""
@font-face {{ font-family:'TS'; src:url('{reg}') format('truetype'); font-weight:400; font-style:normal; }}
@font-face {{ font-family:'TS'; src:url('{bold}') format('truetype'); font-weight:700; font-style:normal; }}
"""


def _css(spec) -> str:
    t = TOKENS[spec.theme]
    d = DENSITY[spec.density]
    return _font_face() + f"""
* {{ box-sizing:border-box; margin:0; padding:0; }}
html,body {{ width:1280px; height:720px; overflow:hidden; }}
body {{
  font-family:'TS',sans-serif; background:{t['bg']}; color:{t['text']};
  font-size:{d['font']}; -webkit-font-smoothing:antialiased;
}}
.app {{ display:flex; flex-direction:column; height:720px; }}
.bar {{
  height:52px; display:flex; align-items:center; gap:12px; padding:0 20px;
  background:{t['surface']}; border-bottom:1px solid {t['line']};
}}
.brand {{ font-weight:700; font-size:15px; letter-spacing:-0.01em; }}
.spacer {{ flex:1; }}
.nav {{ display:flex; gap:4px; }}
.tab {{
  padding:6px 12px; border-radius:6px; color:{t['muted']}; font-size:13px;
  background:transparent; border:1px solid transparent;
}}
.tab[data-selected='true'] {{
  background:{t['accent']}; color:{t['accent_text']}; border-color:{t['accent']};
  font-weight:700;
}}
.body {{ flex:1; padding:20px; display:flex; gap:16px; overflow:auto;
         align-items:stretch; }}
.card {{
  background:{t['surface']}; border:1px solid {t['line']}; border-radius:10px;
  padding:16px; display:flex; flex-direction:column; gap:{d['gap']};
}}
.card h2 {{ font-size:14px; font-weight:700; letter-spacing:0.01em; }}
.field {{ display:flex; flex-direction:column; gap:4px; }}
.field label {{ font-size:12px; color:{t['muted']}; }}
.field input {{
  font-family:'TS',sans-serif; font-size:{d['font']}; padding:{d['pad']};
  border:1px solid {t['line']}; border-radius:6px; background:{t['bg']}; color:{t['text']};
}}
.field input[data-focused='true'] {{
  outline:2px solid {t['accent']}; outline-offset:1px; border-color:{t['accent']};
}}
.actions {{ display:flex; gap:8px; margin-top:auto; }}
.btn {{
  font-family:'TS',sans-serif; font-size:{d['font']}; font-weight:700;
  padding:{d['pad']}; border-radius:6px; border:1px solid {t['line']};
  background:{t['surface']}; color:{t['text']}; cursor:pointer;
}}
.btn[data-kind='primary'] {{
  background:{t['accent']}; color:{t['accent_text']}; border-color:{t['accent']};
}}
.btn[data-enabled='false'] {{
  opacity:0.42; cursor:not-allowed;
  background:{t['bg']}; color:{t['muted']}; border-color:{t['line']};
}}
table {{ width:100%; border-collapse:collapse; font-size:{d['font']}; }}
th,td {{ text-align:left; padding:{d['pad']}; border-bottom:1px solid {t['line']}; }}
th {{ font-size:11px; text-transform:uppercase; letter-spacing:0.06em; color:{t['muted']}; }}
tr[data-row] {{ height:{d['row']}; }}
.modal-wrap {{
  position:absolute; inset:0; display:none; align-items:center; justify-content:center;
  background:{'#00000066' if spec.theme == 'light' else '#000000a0'};
}}
.modal-wrap[data-open='true'] {{ display:flex; }}
.modal {{
  width:420px; background:{t['surface']}; border:1px solid {t['line']};
  border-radius:12px; padding:18px; display:flex; flex-direction:column; gap:12px;
  box-shadow:0 18px 48px #00000055;
}}
.modal h3 {{ font-size:15px; }}
.modal p {{ font-size:13px; color:{t['muted']}; }}
.scroll-host {{ overflow:auto; height:100%; padding-top:0; }}
.stat {{ display:flex; flex-direction:column; gap:2px; }}
.stat b {{ font-size:22px; }}
.stat span {{ font-size:11px; color:{t['muted']}; text-transform:uppercase; letter-spacing:0.06em; }}
.grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; width:100%; }}
"""


def _actions(widget) -> str:
    out = []
    for i, a in enumerate(widget.actions):
        kind = "primary" if i == widget.primary_index else a.kind
        out.append(
            f'<button class="btn" data-action="{i}" data-kind="{kind}" '
            f'data-enabled="{str(a.enabled).lower()}" '
            f'{"disabled" if not a.enabled else ""}>{a.label}</button>'
        )
    return "".join(out)


def _actions_row(widget) -> str:
    style = ' style="margin-top:0"' if widget.scroll_spacer_px else ""
    return f'<div class="actions"{style}>{_actions(widget)}</div>'


def _spacer(widget) -> str:
    if not widget.scroll_spacer_px:
        return ""
    return f'<div style="height:{widget.scroll_spacer_px}px;flex:none"></div>'


def _tabs(widget) -> str:
    # A static stimulus: the selected tab is exposed to assistive technology, but
    # nothing switches a panel, so every tab stays in the tab order instead of
    # roving and no arrow-key handler is needed to inspect them.
    return "".join(
        f'<button role="tab" id="tab{i}" class="tab" data-tab="{i}" '
        f'aria-controls="ts-panel" '
        f'aria-selected="{str(i == widget.selected_tab).lower()}" '
        f'data-selected="{str(i == widget.selected_tab).lower()}">{name}</button>'
        for i, name in enumerate(widget.tabs)
    )


def _form(widget, t: dict) -> str:
    fields = "".join(
        f'<div class="field"><label for="f{i}">{name}</label>'
        f'<input id="f{i}" data-field="{i}" data-focused="'
        f'{str(i == widget.focus_field).lower()}" value="" '
        f'{"autofocus" if i == widget.focus_field else ""}></div>'
        for i, name in enumerate(widget.fields)
    )
    grow = "align-self:flex-start" if widget.scroll_spacer_px else ""
    return (
        f'<div class="card" style="width:560px;{grow}"><h2>' + widget.title + "</h2>"
        + fields + _spacer(widget) + _actions_row(widget) + "</div>"
        '<div class="card" style="flex:1"><h2>Activity</h2>'
        + "".join(f"<div style='color:{t['muted']}'>{r}</div>" for r in widget.rows[:4])
        + "</div>"
    )


def _table(widget) -> str:
    rows = "".join(
        f'<tr data-row="{i}"><td>{i + 1}</td><td>{r}</td>'
        f"<td>{'Active' if i % 3 else 'Paused'}</td></tr>"
        for i, r in enumerate(widget.rows)
    )
    grow = "align-self:flex-start" if widget.scroll_spacer_px else ""
    return (
        f'<div class="card" style="flex:1;{grow}"><h2>' + widget.title + "</h2>"
        '<table><thead><tr><th>#</th><th>Name</th><th>Status</th></tr></thead>'
        f"<tbody>{rows}</tbody></table>"
        + _spacer(widget) + _actions_row(widget) + "</div>"
    )


def _dashboard(widget) -> str:
    cards = "".join(
        f'<div class="card stat"><span>{lbl}</span><b>{val}</b></div>'
        for lbl, val in zip(("Revenue", "Seats", "Churn"), ("$48.2k", "1,204", "1.8%"))
    )
    return (
        '<div style="display:flex;flex-direction:column;gap:16px;flex:1">'
        f'<div class="grid">{cards}</div>'
        f'<div class="card" style="flex:1"><h2>{widget.title}</h2>'
        + "".join(f"<div>{r}</div>" for r in widget.rows[:6])
        + _actions_row(widget) + "</div></div>"
    )


def _modal_page(widget, t: dict) -> str:
    fields = "".join(
        f'<div class="field"><label for="f{i}">{name}</label>'
        f'<input id="f{i}" data-field="{i}" data-focused="'
        f'{str(i == widget.focus_field).lower()}" value=""></div>'
        for i, name in enumerate(widget.fields[:3])
    )
    return (
        '<div style="flex:1;display:flex;align-items:center;justify-content:center">'
        f'<div class="card" style="width:640px"><h2>{widget.title}</h2>'
        + fields + _actions_row(widget) + "</div></div>"
    )


def render_html(spec) -> str:
    w = spec.widget
    t = TOKENS[spec.theme]
    if w.kind == "form":
        body = _form(w, t)
    elif w.kind == "table":
        body = _table(w)
    elif w.kind == "modal":
        body = _modal_page(w, t)
    else:
        body = _dashboard(w)
    tabs = _tabs(w) if w.tabs else ""
    nav = (f'<div class="nav" role="tablist" aria-label="Sections">{tabs}</div>'
           if w.tabs else '<div class="nav"></div>')
    # The panel is labelled by the selected tab only when the tab row exists; a
    # dangling aria-labelledby is worse than none.
    panel = (f'id="ts-panel" role="tabpanel" aria-labelledby="tab{w.selected_tab}"'
             if w.tabs else 'id="ts-panel"')
    modal = (
        f'<div class="modal-wrap" data-open="{str(w.modal_open).lower()}"><div class="modal">'
        f"<h3>{w.modal_title}</h3><p>This action will be recorded in the audit log.</p>"
        f'<div class="actions"><button class="btn" data-action="m0">Cancel</button>'
        f'<button class="btn" data-kind="primary" data-action="m1">Confirm</button></div>'
        f"</div></div>"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>" + _css(spec) + "</style></head><body><div class='app'>"
        '<div class="bar"><div class="brand">Acme Console</div>'
        f'{nav}<div class="spacer"></div>'
        '<button class="btn" data-action="help" data-kind="secondary">Help</button></div>'
        f'<div class="body" {panel} style="position:relative">{body}</div>{modal}'
        "</div></body></html>"
    )
