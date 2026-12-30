"""``savvy memory`` CLI: persistent hash-chained memory (remember/recall/forget/verify)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .persistent_memory import (
    MemoryIntegrityError, MemoryStoreError, PersistentMemory, verify_store,
)


def default_path() -> Path:
    env = os.environ.get("SAVVY_MEMORY_FILE")
    if env:
        return Path(env)
    home = os.environ.get("SAVVY_HOME") or str(Path.home() / ".savvy")
    return Path(home) / "memory.jsonl"


def _note_dict(note) -> dict:
    return {"id": note.id, "text": note.text, "tags": list(note.tags),
            "created_at": note.created_at}


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--file", help="store path (default $SAVVY_MEMORY_FILE or $SAVVY_HOME/memory.jsonl)")
    common.add_argument("--json", action="store_true", help="print JSON")

    parser = argparse.ArgumentParser(
        prog="savvy memory", description="Persistent user memory with tombstones.")
    sub = parser.add_subparsers(dest="verb", required=True)

    remember = sub.add_parser("remember", parents=[common])
    remember.add_argument("text")
    remember.add_argument("--tag", action="append", default=[], dest="tags")

    recall = sub.add_parser("recall", parents=[common])
    recall.add_argument("query", nargs="?", default=None)
    recall.add_argument("--tag")
    recall.add_argument("--limit", type=int, default=10)

    forget = sub.add_parser("forget", parents=[common])
    forget.add_argument("note_id")
    forget.add_argument("--reason", default="user_request")

    sub.add_parser("list", parents=[common])
    sub.add_parser("verify", parents=[common])

    args = parser.parse_args(argv)
    path = Path(args.file) if args.file else default_path()

    if args.verb == "verify":
        ok, message = verify_store(path)
        if args.json:
            print(json.dumps({"ok": ok, "message": message}, sort_keys=True))
        else:
            print(f"memory verify: {'ok' if ok else 'FAILED'} — {message}")
        return 0 if ok else 1

    try:
        store = PersistentMemory(path)
        if args.verb == "remember":
            note = store.remember(args.text, tuple(args.tags))
            payload = _note_dict(note)
        elif args.verb == "recall":
            matches = store.recall(args.query, tag=args.tag, limit=args.limit)
            payload = {"count": len(matches), "notes": [_note_dict(n) for n in matches]}
        elif args.verb == "forget":
            payload = store.forget(args.note_id, reason=args.reason)
        else:
            payload = {"count": len(store.notes(limit=None)),
                       "notes": [_note_dict(n) for n in store.notes(limit=None)]}
    except (OSError, ValueError, MemoryIntegrityError, MemoryStoreError) as exc:
        print(f"memory failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, sort_keys=True))
    elif args.verb == "remember":
        print(f"remembered {payload['id']}")
    elif args.verb in ("recall", "list"):
        print(f"{payload['count']} notes")
        for note in payload["notes"]:
            print(f"  {note['id']} {note['text']}")
    else:
        print(f"forgot {payload['note_id']} ({payload['reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
