"""Deterministic state model for the four Savvy GUI task benchmark apps.

Pure stdlib. The browser apps call ``POST /api/<app>/action`` on every UI
interaction; the server applies the action here and returns the new state.
The benchmark success check reads the same state, so a task's verdict never
depends on what the model claims happened on screen.
"""
from __future__ import annotations

import copy

APPS = ("mail", "files", "chat", "settings")

DEFAULT_STATES: dict[str, dict] = {
    "mail": {
        "folder": "inbox",
        "open_id": None,
        "compose": False,
        "reply_to": None,
        "messages": [
            {
                "id": "m1", "from": "Halcyon Supply", "email": "billing@halcyon-supply.example",
                "subject": "Invoice INV-2041",
                "preview": "Please find the attached invoice for the Q4 packaging run.",
                "body": "Hi Salik, please find the invoice for the Q4 packaging run. Payment terms are net 14, so the balance is due this Friday.",
                "read": False, "starred": False, "folder": "inbox", "label": "Billing",
            },
            {
                "id": "m2", "from": "Priya Raman", "email": "priya@northwind.example",
                "subject": "Design review moved to 3:00 PM",
                "preview": "Moved us to the small room by the window.",
                "body": "Morning, I moved the design review to 3:00 PM so we can spread the boards out. No prep needed.",
                "read": False, "starred": False, "folder": "inbox", "label": "Design",
            },
            {
                "id": "m3", "from": "Northwind Ops", "email": "ops@northwind.example",
                "subject": "Warehouse stock count",
                "preview": "Please confirm the Q4 stock count by Thursday.",
                "body": "Hi Salik, please confirm the Q4 stock count by Thursday so we can close the quarter.",
                "read": False, "starred": False, "folder": "inbox", "label": "Ops",
            },
            {
                "id": "m4", "from": "Maya Chen", "email": "maya@northwind.example",
                "subject": "Team offsite agenda",
                "preview": "Draft agenda for the January offsite.",
                "body": "Here is the draft agenda for the January offsite. Add your sessions by Friday.",
                "read": True, "starred": False, "folder": "inbox", "label": "Team",
            },
            {
                "id": "m5", "from": "Halcyon Supply", "email": "billing@halcyon-supply.example",
                "subject": "Receipt for INV-1980",
                "preview": "Receipt for the November packaging run.",
                "body": "Thanks for your payment. Attached is the receipt for INV-1980.",
                "read": True, "starred": False, "folder": "archive", "label": "Billing",
            },
            {
                "id": "m6", "from": "Northwind Ops", "email": "ops@northwind.example",
                "subject": "Old delivery schedule",
                "preview": "Superseded delivery schedule.",
                "body": "This is the old delivery schedule, superseded by the new one.",
                "read": True, "starred": False, "folder": "inbox", "label": "Ops",
            },
            {
                "id": "m7", "from": "Halcyon Supply", "email": "billing@halcyon-supply.example",
                "subject": "Packing slip INV-2041",
                "preview": "Packing slip for the Q4 packaging run.",
                "body": "Attached is the packing slip for the Q4 packaging run.",
                "read": False, "starred": False, "folder": "inbox", "label": "Billing",
            },
        ],
        "sent": [],
    },
    "files": {
        "folder": "home",
        "folders": ["home", "reports", "invoices", "design"],
        "files": [
            {"id": "f1", "name": "q4-report.pdf", "folder": "home", "size": "2.4 MB", "modified": "12 Dec 2026", "shared": False, "starred": False},
            {"id": "f2", "name": "draft-notes.txt", "folder": "home", "size": "4 KB", "modified": "10 Dec 2026", "shared": False, "starred": False},
            {"id": "f3", "name": "budget-2027.xlsx", "folder": "home", "size": "88 KB", "modified": "14 Dec 2026", "shared": False, "starred": False},
            {"id": "f4", "name": "old-logo.png", "folder": "home", "size": "310 KB", "modified": "2 Nov 2026", "shared": False, "starred": False},
            {"id": "f5", "name": "mockup-v2.png", "folder": "home", "size": "1.1 MB", "modified": "15 Dec 2026", "shared": False, "starred": False},
            {"id": "f6", "name": "inv-2041.pdf", "folder": "invoices", "size": "120 KB", "modified": "12 Dec 2026", "shared": False, "starred": False},
            {"id": "f7", "name": "stale-report.pdf", "folder": "reports", "size": "640 KB", "modified": "1 Oct 2026", "shared": False, "starred": False},
            {"id": "f8", "name": "brand-guide.pdf", "folder": "design", "size": "3.2 MB", "modified": "20 Nov 2026", "shared": False, "starred": False},
        ],
        "selected": None,
        "panel": None,
        "panel_file": None,
    },
    "chat": {
        "channel": "general",
        "channels": ["general", "staging", "design"],
        "status": "online",
        "messages": [
            {"id": "c1", "channel": "general", "author": "Maya", "text": "Morning team, standup at 10.", "pinned": False, "reactions": [], "own": False},
            {"id": "c2", "channel": "general", "author": "Leo", "text": "Release v2.1 shipped to production.", "pinned": False, "reactions": [], "own": False},
            {"id": "c3", "channel": "general", "author": "You", "text": "typo", "pinned": False, "reactions": [], "own": True},
            {"id": "c4", "channel": "staging", "author": "Maya", "text": "Deploy bot finished the staging build.", "pinned": False, "reactions": [], "own": False},
            {"id": "c5", "channel": "staging", "author": "Leo", "text": "Smoke tests are green.", "pinned": False, "reactions": [], "own": False},
            {"id": "c6", "channel": "design", "author": "Leo", "text": "New icons are ready for review.", "pinned": False, "reactions": [], "own": False},
            {"id": "c7", "channel": "design", "author": "Maya", "text": "Love the new palette.", "pinned": False, "reactions": [], "own": False},
        ],
    },
    "settings": {
        "settings": {
            "notifications": True, "theme": "light", "timezone": "UTC",
            "two_factor": False, "auto_update": True, "language": "English",
        },
        "draft": {
            "notifications": True, "theme": "light", "timezone": "UTC",
            "two_factor": False, "auto_update": True, "language": "English",
        },
        "saved": True,
    },
}


def deep_merge(base: dict, overrides: dict | None) -> dict:
    """Recursively merge ``overrides`` onto a copy of ``base`` (lists replace)."""
    out = copy.deepcopy(base)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def default_state(app: str) -> dict:
    if app not in DEFAULT_STATES:
        raise ValueError(f"unknown app: {app!r}")
    return copy.deepcopy(DEFAULT_STATES[app])


def reset_state(app: str, overrides: dict | None = None) -> dict:
    return deep_merge(default_state(app), overrides)


def _find(items: list[dict], item_id: str) -> dict | None:
    for item in items:
        if item.get("id") == item_id:
            return item
    return None


def _require(items: list[dict], item_id: str, kind: str) -> dict:
    item = _find(items, item_id)
    if item is None:
        raise ValueError(f"unknown {kind}: {item_id!r}")
    return item


def apply_action(app: str, state: dict, action: dict) -> dict:
    """Apply one UI action to a copy of ``state`` and return the new state."""
    if app not in DEFAULT_STATES:
        raise ValueError(f"unknown app: {app!r}")
    if not isinstance(action, dict) or not isinstance(action.get("type"), str):
        raise ValueError("action must be an object with a string 'type'")
    s = copy.deepcopy(state)
    kind = action["type"]

    if app == "mail":
        messages = s["messages"]
        if kind == "set_folder":
            if action.get("folder") not in ("inbox", "starred", "sent", "archive"):
                raise ValueError("unknown folder")
            s["folder"] = action["folder"]
            s["open_id"] = None
            s["reply_to"] = None
        elif kind == "open_message":
            msg = _require(messages, action.get("id"), "message")
            msg["read"] = True
            s["open_id"] = msg["id"]
            s["reply_to"] = None
        elif kind == "close_message":
            s["open_id"] = None
            s["reply_to"] = None
        elif kind == "toggle_star":
            msg = _require(messages, action.get("id"), "message")
            msg["starred"] = not msg["starred"]
        elif kind == "archive":
            msg = _require(messages, action.get("id"), "message")
            msg["folder"] = "archive"
            if s.get("open_id") == msg["id"]:
                s["open_id"] = None
                s["reply_to"] = None
        elif kind == "delete":
            msg = _require(messages, action.get("id"), "message")
            messages.remove(msg)
            if s.get("open_id") == msg["id"]:
                s["open_id"] = None
                s["reply_to"] = None
        elif kind == "open_compose":
            s["compose"] = True
            s["open_id"] = None
            s["reply_to"] = None
        elif kind == "cancel_compose":
            s["compose"] = False
        elif kind == "send_new":
            to = str(action.get("to", "")).strip()
            subject = str(action.get("subject", "")).strip()
            body = str(action.get("body", "")).strip()
            if not to:
                raise ValueError("missing recipient")
            s["sent"].append({"to": to, "subject": subject, "body": body, "kind": "new"})
            s["compose"] = False
        elif kind == "open_reply":
            msg = _require(messages, action.get("id"), "message")
            s["open_id"] = msg["id"]
            s["reply_to"] = msg["id"]
        elif kind == "cancel_reply":
            s["reply_to"] = None
        elif kind == "send_reply":
            msg = _require(messages, action.get("id"), "message")
            body = str(action.get("body", "")).strip()
            if not body:
                raise ValueError("empty reply")
            s["sent"].append({
                "to": msg["email"], "subject": "Re: " + msg["subject"],
                "body": body, "kind": "reply", "in_reply_to": msg["id"],
            })
            s["reply_to"] = None
        else:
            raise ValueError(f"unknown mail action: {kind!r}")

    elif app == "files":
        files = s["files"]
        if kind == "open_folder":
            if action.get("folder") not in s["folders"]:
                raise ValueError("unknown folder")
            s["folder"] = action["folder"]
            s["selected"] = None
            s["panel"] = None
            s["panel_file"] = None
        elif kind == "select_file":
            f = _require(files, action.get("id"), "file")
            s["selected"] = f["id"]
            s["panel"] = None
            s["panel_file"] = None
        elif kind == "start_rename":
            f = _require(files, action.get("id"), "file")
            s["selected"] = f["id"]
            s["panel"] = "rename"
            s["panel_file"] = f["id"]
        elif kind == "rename":
            f = _require(files, action.get("id"), "file")
            name = str(action.get("name", "")).strip()
            if not name:
                raise ValueError("empty name")
            f["name"] = name
            s["panel"] = None
            s["panel_file"] = None
        elif kind == "start_move":
            f = _require(files, action.get("id"), "file")
            s["selected"] = f["id"]
            s["panel"] = "move"
            s["panel_file"] = f["id"]
        elif kind == "move":
            f = _require(files, action.get("id"), "file")
            if action.get("folder") not in s["folders"]:
                raise ValueError("unknown folder")
            f["folder"] = action["folder"]
            s["panel"] = None
            s["panel_file"] = None
        elif kind == "toggle_share":
            f = _require(files, action.get("id"), "file")
            f["shared"] = not f["shared"]
        elif kind == "toggle_star":
            f = _require(files, action.get("id"), "file")
            f["starred"] = not f["starred"]
        elif kind == "delete":
            f = _require(files, action.get("id"), "file")
            files.remove(f)
            if s.get("selected") == f["id"]:
                s["selected"] = None
            s["panel"] = None
            s["panel_file"] = None
        elif kind == "start_new_folder":
            s["panel"] = "new_folder"
            s["panel_file"] = None
        elif kind == "create_folder":
            name = str(action.get("name", "")).strip()
            if not name:
                raise ValueError("empty folder name")
            if name in s["folders"]:
                raise ValueError("folder already exists")
            s["folders"].append(name)
            s["panel"] = None
        elif kind == "cancel_panel":
            s["panel"] = None
            s["panel_file"] = None
        else:
            raise ValueError(f"unknown files action: {kind!r}")

    elif app == "chat":
        messages = s["messages"]
        if kind == "set_channel":
            if action.get("channel") not in s["channels"]:
                raise ValueError("unknown channel")
            s["channel"] = action["channel"]
        elif kind == "send":
            text = str(action.get("text", "")).strip()
            if not text:
                raise ValueError("empty message")
            next_id = "c%d" % (max(int(m["id"][1:]) for m in messages) + 1)
            messages.append({
                "id": next_id, "channel": s["channel"], "author": "You",
                "text": text, "pinned": False, "reactions": [], "own": True,
            })
        elif kind == "toggle_pin":
            msg = _require(messages, action.get("id"), "message")
            msg["pinned"] = not msg["pinned"]
        elif kind == "react":
            msg = _require(messages, action.get("id"), "message")
            emoji = str(action.get("emoji", "thumbs_up"))
            if emoji in msg["reactions"]:
                msg["reactions"].remove(emoji)
            else:
                msg["reactions"].append(emoji)
        elif kind == "delete":
            msg = _require(messages, action.get("id"), "message")
            if not msg.get("own"):
                raise ValueError("cannot delete another author's message")
            messages.remove(msg)
        elif kind == "set_status":
            if action.get("status") not in ("online", "away", "dnd"):
                raise ValueError("unknown status")
            s["status"] = action["status"]
        else:
            raise ValueError(f"unknown chat action: {kind!r}")

    elif app == "settings":
        if kind == "set_draft":
            key = action.get("key")
            if key not in s["draft"]:
                raise ValueError(f"unknown setting: {key!r}")
            s["draft"][key] = action.get("value")
            s["saved"] = False
        elif kind == "save":
            s["settings"] = copy.deepcopy(s["draft"])
            s["saved"] = True
        elif kind == "reset_draft":
            s["draft"] = copy.deepcopy(s["settings"])
            s["saved"] = False
        else:
            raise ValueError(f"unknown settings action: {kind!r}")

    return s
