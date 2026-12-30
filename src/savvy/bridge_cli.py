"""``savvy bridge`` CLI: live path through the Savvy Browser Bridge extension.

Starts the WebSocket listener the MV3 extension dials (default
``ws://127.0.0.1:9223``), waits for the extension to connect, then drives the
active tab through ``ExtensionCdpTransport`` and ``DomDriver``. Dry-run by
default; ``--live`` is the gate.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse

from .browser_cdp import CdpError
from .browser_dom import DomDriver, DomError
from .browser_extension import ExtensionBridge, ExtensionCdpTransport, ExtensionError

DEFAULT_PORT = 9223
DEFAULT_WAIT_S = 30.0
NAV_TIMEOUT_S = 8.0
NAV_POLL_S = 0.1
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
URL_SCHEMES = ("http", "https", "about", "data")
PAGE_INFO_JS = (
    "({url: location.href, title: document.title, "
    "readyState: document.readyState})"
)


def _print_json(payload: object) -> None:
    print(json.dumps(payload, sort_keys=True, default=str))


def _endpoint(host: str, port: int) -> str:
    return f"ws://[{host}]:{port}" if ":" in host else f"ws://{host}:{port}"


def _url_key(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    path = parts.path.rstrip("/") or "/"
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}{query}"


def _wait_navigation(transport: ExtensionCdpTransport, url: str, *,
                     timeout: float | None = None, sleep=None, clock=None) -> dict:
    """Poll the page until it is complete at ``url`` or the timeout expires."""
    timeout = NAV_TIMEOUT_S if timeout is None else timeout
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
    deadline = clock() + timeout
    wanted = _url_key(url)
    last = ""
    while True:
        try:
            info = _page_info(transport)
            last = ""
            if info["ready_state"] == "complete" and _url_key(info["url"]) == wanted:
                return info
        except (CdpError, ExtensionError) as exc:
            last = str(exc)
        if clock() >= deadline:
            raise CdpError("navigate",
                           f"navigation did not settle on {url!r}: {last or 'still loading'}")
        sleep(NAV_POLL_S)


def _page_info(transport: ExtensionCdpTransport) -> dict:
    result = transport.send_cdp("Runtime.evaluate", {
        "expression": PAGE_INFO_JS, "returnByValue": True})
    value = result.get("result", {}).get("value") if isinstance(result, dict) else None
    if not isinstance(value, dict):
        raise CdpError("status", "page did not return its location and title")
    return {"url": str(value.get("url", "")), "title": str(value.get("title", "")),
            "ready_state": str(value.get("readyState", ""))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy bridge",
        description="Drive the active tab through the Savvy Browser Bridge extension.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--host", default="127.0.0.1")
    common.add_argument("--port", type=int, default=DEFAULT_PORT)
    common.add_argument("--wait", type=float, default=DEFAULT_WAIT_S,
                        help="seconds to wait for the extension to dial in")
    common.add_argument("--timeout", type=float, default=10.0,
                        help="seconds per CDP command")
    sub = parser.add_subparsers(dest="verb", required=True)

    def add_verb(name: str, *extra) -> None:
        verb = sub.add_parser(name, parents=[common])
        for flag, kind in extra:
            verb.add_argument(flag, type=kind)
        verb.add_argument("--live", action="store_true",
                          help="connect the bridge and run (default: dry run)")
        verb.add_argument("--json", action="store_true", help="print JSON")

    add_verb("status")
    add_verb("snapshot")
    add_verb("navigate", ("url", str))
    add_verb("fill", ("ref", int), ("text", str))
    add_verb("click", ("ref", int))
    add_verb("press", ("key", str))

    args = parser.parse_args(argv)
    if args.host not in LOOPBACK_HOSTS:
        parser.error(f"--host must be loopback ({', '.join(LOOPBACK_HOSTS)}); "
                     "the extension bridge has no authentication")
    as_json = bool(args.json)
    if not args.live:
        endpoint = _endpoint(args.host, args.port)
        if as_json:
            _print_json({"dry_run": True, "endpoint": endpoint, "verb": args.verb})
        else:
            print(f"bridge {args.verb}: dry run (pass --live to listen on {endpoint} "
                  f"for the extension)")
            print("  load extension/ unpacked in Chrome and keep its popup port at "
                  f"{args.port}")
        return 0

    bridge = ExtensionBridge(host=args.host, port=args.port,
                             request_timeout=args.timeout,
                             require_extension_origin=True)
    try:
        bridge.connect(timeout_s=args.wait)
        transport = ExtensionCdpTransport(bridge, timeout=args.timeout)
        driver = DomDriver(transport)
        if args.verb == "status":
            payload = {"connected": True, "endpoint": _endpoint(args.host, bridge.port)}
            payload.update(_page_info(transport))
        elif args.verb == "snapshot":
            elements = driver.snapshot()
            info = _page_info(transport)
            payload = {"page_url": info["url"], "title": info["title"],
                       "count": len(elements), "elements": elements}
        elif args.verb == "navigate":
            url = args.url.strip()
            try:
                scheme = urllib.parse.urlsplit(url).scheme.lower()
            except ValueError as exc:
                raise DomError("navigate", f"invalid URL {url!r}: {exc}") from exc
            if scheme not in URL_SCHEMES:
                raise DomError("navigate", f"unsupported URL scheme {scheme!r}; "
                                           "use http, https, about or data")
            result = transport.call("navigate", {"url": url})
            error_text = str(result.get("errorText") or result.get("error_text") or "")
            if error_text:
                raise CdpError("navigate", error_text)
            info = _wait_navigation(transport, url)
            payload = {"navigated": True, "url": info["url"]}
        elif args.verb == "fill":
            driver.snapshot()
            payload = dict(driver.fill(args.ref, args.text))
            payload.update({"action": "fill", "ref": args.ref})
        elif args.verb == "click":
            driver.snapshot()
            payload = dict(driver.click(args.ref))
            payload.update({"action": "click", "ref": args.ref})
        else:
            payload = dict(driver.press(args.key))
            payload.update({"action": "press", "key": args.key})
    except (ExtensionError, CdpError, DomError, OSError) as exc:
        print(f"bridge failed: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            bridge.close()
        except Exception:
            pass

    if as_json:
        _print_json(payload)
    elif args.verb == "status":
        for key, value in payload.items():
            print(f"{key}: {value}")
    elif args.verb == "snapshot":
        print(f"snapshot: {payload['count']} elements on {payload['page_url']}")
        for item in payload["elements"]:
            print(f"  #{item['ref']} {item['role']} {item['name']!r}")
    elif args.verb == "navigate":
        print(f"navigated: {payload['url']}")
    else:
        print(f"{payload.get('action')} ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
