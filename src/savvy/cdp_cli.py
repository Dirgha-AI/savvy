"""``savvy cdp`` CLI: attach to a running Chrome over CDP (gated by ``--live``)."""
from __future__ import annotations

import argparse
import json
import sys

from . import cdp_live
from .cdp_live import CdpLiveError, CdpSession


def _print_json(payload: object) -> None:
    print(json.dumps(payload, sort_keys=True, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy cdp",
        description="Attach to a Chrome/Chromium started with --remote-debugging-port.")
    parser.add_argument("--host", default=cdp_live.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=cdp_live.DEFAULT_PORT)
    parser.add_argument("--target-url", help="URL substring of the page to attach to")
    parser.add_argument("--timeout", type=float, default=10.0)
    sub = parser.add_subparsers(dest="verb", required=True)

    for name in ("status", "snapshot"):
        verb = sub.add_parser(name)
        verb.add_argument("--live", action="store_true",
                          help="attach to the live endpoint (default: dry run)")
        verb.add_argument("--json", action="store_true", help="print JSON")

    navigate = sub.add_parser("navigate")
    navigate.add_argument("url")
    navigate.add_argument("--live", action="store_true")
    navigate.add_argument("--json", action="store_true")

    fill = sub.add_parser("fill")
    fill.add_argument("ref", type=int)
    fill.add_argument("text")
    fill.add_argument("--live", action="store_true")
    fill.add_argument("--json", action="store_true")

    click = sub.add_parser("click")
    click.add_argument("ref", type=int)
    click.add_argument("--live", action="store_true")
    click.add_argument("--json", action="store_true")

    press = sub.add_parser("press")
    press.add_argument("key")
    press.add_argument("--live", action="store_true")
    press.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    as_json = bool(args.json)
    if not args.live:
        endpoint = f"http://{args.host}:{args.port}/json/list"
        if as_json:
            _print_json({"dry_run": True, "endpoint": endpoint, "verb": args.verb})
        else:
            print(f"cdp {args.verb}: dry run (pass --live to attach to {endpoint})")
            print(f"  {cdp_live.CHROME_HINT}")
        return 0

    session = CdpSession(host=args.host, port=args.port, target_url=args.target_url,
                         timeout=args.timeout, require_live=False)
    try:
        session.connect()
        if args.verb == "status":
            payload = dict(session.info)
        elif args.verb == "snapshot":
            elements = session.snapshot()
            payload = {"page_url": session.info.get("page_url", ""),
                       "count": len(elements), "elements": elements}
        elif args.verb == "navigate":
            session.navigate(args.url)
            payload = {"page_url": session.info.get("page_url", ""), "navigated": True}
        elif args.verb == "fill":
            payload = dict(session.fill(args.ref, args.text))
            payload.update({"ref": args.ref, "action": "fill"})
        elif args.verb == "click":
            payload = dict(session.click(args.ref))
            payload.update({"ref": args.ref, "action": "click"})
        else:
            payload = dict(session.press(args.key))
            payload.update({"key": args.key, "action": "press"})
    except CdpLiveError as exc:
        print(f"cdp failed: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()

    if as_json:
        _print_json(payload)
    elif args.verb in ("status", "navigate"):
        for key, value in payload.items():
            print(f"{key}: {value}")
    elif args.verb == "snapshot":
        print(f"snapshot: {payload['count']} elements on {payload['page_url']}")
        for item in payload["elements"]:
            print(f"  #{item['ref']} {item['role']} {item['name']!r}")
    else:
        print(f"{payload.get('action')} ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
