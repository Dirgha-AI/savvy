"""`savvy clipboard` CLI: gated clipboard read/write and desktop notifications."""
from __future__ import annotations

import argparse
import json
import sys

from .clipboard_actions import (
    EXECUTED, PLANNED, URGENCIES, ClipboardActionError, ClipboardActionSession,
    ClipboardResult, OsClipboardBackend,
)
from .receipts import ReceiptLog


def _session(args) -> ClipboardActionSession:
    backend = OsClipboardBackend(allow_live=True) if args.live else None
    receipts = ReceiptLog(args.receipts) if args.receipts else None
    return ClipboardActionSession(backend=backend, receipts=receipts)


def _emit(result: ClipboardResult, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        line = f"{result.kind}: {result.status} ({result.reason_code})"
        if result.kind == "read" and result.status == EXECUTED:
            line += f" redactions={result.redactions}"
        print(line)
    if result.status in (EXECUTED, PLANNED):
        return 0
    return 2 if result.status == "needs_approval" else 1


def _cmd_read(args) -> int:
    return _emit(_session(args).read_text(), args.json)


def _cmd_write(args) -> int:
    if args.stdin and args.text is not None:
        raise ClipboardActionError("pass either --text or --stdin, not both")
    text = sys.stdin.read() if args.stdin else (args.text or "")
    result = _session(args).write_text(text, approval_id=args.approval_id or "")
    return _emit(result, args.json)


def _cmd_notify(args) -> int:
    body = sys.stdin.read() if args.stdin else (args.body or "")
    result = _session(args).notify(
        args.title, body, urgency=args.urgency, approval_id=args.approval_id or "")
    return _emit(result, args.json)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy clipboard",
        description="Gated clipboard read/write and desktop notifications "
                    "(dry-run unless --live is given).")
    sub = parser.add_subparsers(dest="verb", required=True)

    p_read = sub.add_parser("read", help="read the clipboard (redacted before returning)")
    p_write = sub.add_parser("write", help="write text to the clipboard")
    p_notify = sub.add_parser("notify", help="post a bounded desktop notification")

    for p in (p_read, p_write, p_notify):
        p.add_argument("--live", action="store_true",
                       help="use the real OS backend (otherwise dry-run)")
        p.add_argument("--receipts", default=None,
                       help="append hash-only clipboard.action receipts to this log")
        p.add_argument("--json", action="store_true", help="print the result as JSON")

    p_write.add_argument("--text", default=None, help="text to write (or use --stdin)")
    p_write.add_argument("--stdin", action="store_true", help="read the text from stdin")
    p_write.add_argument("--approval-id", default="",
                         help="approval token for confirmation-required text")

    p_notify.add_argument("--title", required=True, help="notification title")
    p_notify.add_argument("--body", default=None, help="notification body (or use --stdin)")
    p_notify.add_argument("--stdin", action="store_true", help="read the body from stdin")
    p_notify.add_argument("--urgency", default="normal", choices=URGENCIES)
    p_notify.add_argument("--approval-id", default="", help="approval token when required")

    args = parser.parse_args(argv)
    try:
        if args.verb == "read":
            return _cmd_read(args)
        if args.verb == "write":
            return _cmd_write(args)
        return _cmd_notify(args)
    except ClipboardActionError as exc:
        print(f"savvy clipboard: {exc} [{exc.code}]", file=sys.stderr)
        return 2
