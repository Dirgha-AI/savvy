"""Live browser capture and observation over CDP for the stdio MCP server.

Stdlib only. Resolves ``SAVVY_CDP_URL`` fail-closed (loopback only by default
unless ``SAVVY_CDP_ALLOW_REMOTE=1``), attaches to an already-running Chromium
page over the existing stdlib CDP transport (:mod:`savvy.browser_cdp` /
:mod:`savvy.cdp_live`), and emits Ed25519-signed :class:`ReceiptLogV1`
records (hashes, counts and metadata only -- never raw pixels, cookies or
secrets). Any endpoint, CDP or payload failure fails closed with
``code="capture_unavailable"`` and a signed ``*_failed`` receipt.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import struct
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from . import cdp_live
from .browser_cdp import CdpError, CdpTransport
from .mcp_live import (
    LiveCaptureError,
    LiveToolReply,
    _append_signed_receipt,
    _compact,
    _fail_reply,
    _max_inline_bytes,
    _store_png_artifact,
)

CDP_URL_ENV = "SAVVY_CDP_URL"
CDP_ALLOW_REMOTE_ENV = "SAVVY_CDP_ALLOW_REMOTE"
DEFAULT_CDP_PORT = 9222
CDP_TIMEOUT_S = 10.0
MAX_TITLE_CHARS = 256
MAX_INTERACTIVE = 200
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_OBSERVE_JS = r"""
(() => {
  const clean = (value, limit) => String(value == null ? "" : value)
    .replace(/\s+/g, " ").trim().slice(0, limit || 120);
  const selector = 'a[href],button,input,select,textarea,[role="button"],' +
    '[role="link"],[role="textbox"],[role="checkbox"]';
  const pick = (el) => {
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    let label = el.getAttribute("aria-label") || el.getAttribute("title") || "";
    if (!label && el.labels && el.labels.length) label = el.labels[0].innerText || "";
    if (!label) label = el.getAttribute("placeholder") || el.getAttribute("name") || "";
    if (!label) label = el.innerText || el.textContent || "";
    return {
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute("role") || null,
      type: el.getAttribute("type") || null,
      name: clean(label, 120),
      bbox: {
        x: Math.round(rect.x), y: Math.round(rect.y),
        width: Math.round(rect.width), height: Math.round(rect.height),
      },
      visible: rect.width > 0 && rect.height > 0 &&
        style.display !== "none" && style.visibility !== "hidden",
    };
  };
  const headingEl = document.querySelector("h1");
  const nodes = Array.from(document.querySelectorAll(selector)).slice(0, 200);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    heading: headingEl ? clean(headingEl.innerText, 200) : "",
    elements: nodes.map(pick),
  });
})()
"""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_cdp_endpoint(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Resolve ``SAVVY_CDP_URL`` fail-closed; remote hosts need explicit opt-in."""
    environ = os.environ if env is None else env
    raw = str(environ.get(CDP_URL_ENV, "")).strip()
    if not raw:
        raise LiveCaptureError(
            f"{CDP_URL_ENV} is not set; start Chromium with --remote-debugging-port "
            "and point it at e.g. http://127.0.0.1:9222"
        )
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() != "http":
        raise LiveCaptureError(f"{CDP_URL_ENV} must be an http:// URL, got {raw!r}")
    if parts.username or parts.password:
        raise LiveCaptureError(f"{CDP_URL_ENV} must not embed credentials")
    host = (parts.hostname or "").lower()
    if not host:
        raise LiveCaptureError(f"{CDP_URL_ENV} has no host: {raw!r}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise LiveCaptureError(f"{CDP_URL_ENV} must be a bare origin like http://127.0.0.1:9222")
    allow_remote = str(environ.get(CDP_ALLOW_REMOTE_ENV, "")).strip() == "1"
    if not allow_remote and not _is_loopback(host):
        raise LiveCaptureError(
            f"{CDP_URL_ENV} host {host!r} is not loopback; set "
            f"{CDP_ALLOW_REMOTE_ENV}=1 to allow a remote CDP endpoint"
        )
    try:
        port = parts.port or DEFAULT_CDP_PORT
    except ValueError as exc:
        raise LiveCaptureError(f"{CDP_URL_ENV} has an invalid port: {exc}") from None
    if not 1 <= int(port) <= 65535:
        raise LiveCaptureError(f"{CDP_URL_ENV} port must be 1..65535, got {port}")
    return {"host": host, "port": int(port), "scheme": "http", "url": raw}


def _attach(endpoint: Mapping[str, Any], *, timeout: float = CDP_TIMEOUT_S):
    """Discover version and page target, then return an attached transport."""
    host, port = str(endpoint["host"]), int(endpoint["port"])
    try:
        version = cdp_live.read_version(host, port, timeout=timeout)
        pages = cdp_live.list_pages(host, port, timeout=timeout)
        target = cdp_live.pick_page(pages)
    except cdp_live.CdpLiveError as exc:
        raise LiveCaptureError(f"browser CDP unavailable: {exc}") from None
    transport = CdpTransport(host=host, port=port, timeout=timeout)
    transport.ws_url = target["ws_url"]
    transport.page_url = target["url"]
    return transport, version, target


def _clean_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _page_identity(transport: CdpTransport, target: Mapping[str, Any]) -> tuple[str, str]:
    """Read live URL/title from the page, falling back to target metadata."""
    url = str(target.get("url") or "")
    title = str(target.get("title") or "")
    evaluate = getattr(transport, "_evaluate", None)
    if callable(evaluate):
        try:
            raw = evaluate(
                "JSON.stringify({url: location.href, title: document.title})",
                "observe",
            )
            parsed = json.loads(raw) if isinstance(raw, str) else None
            if isinstance(parsed, dict):
                url = str(parsed.get("url") or url)
                title = str(parsed.get("title") or title)
        except Exception:
            pass
    return url, title


def _png_dimensions(png: bytes) -> tuple[int, int]:
    if len(png) < 24 or not png.startswith(_PNG_MAGIC):
        raise LiveCaptureError("browser capture did not return a valid PNG payload")
    if png[12:16] != b"IHDR":
        raise LiveCaptureError("PNG payload has no IHDR chunk")
    width, height = struct.unpack(">II", png[16:24])
    if width <= 0 or height <= 0 or width > 32768 or height > 32768:
        raise LiveCaptureError(f"invalid PNG dimensions {width}x{height}")
    return int(width), int(height)


def _ax_summary(transport: CdpTransport) -> dict[str, Any]:
    transport.send_cdp("Accessibility.enable", {})
    result = transport.send_cdp("Accessibility.getFullAXTree", {})
    nodes = result.get("nodes") if isinstance(result, dict) else None
    count = 0
    roles: dict[str, int] = {}
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            role_obj = node.get("role")
            role = role_obj.get("value") if isinstance(role_obj, dict) else None
            if not isinstance(role, str) or not role:
                continue
            count += 1
            roles[role] = roles.get(role, 0) + 1
    return {"nodes": count, "roles": dict(sorted(roles.items()))}


def handle_live_browser_screenshot(
    state_dir: Path, *, env: Mapping[str, str] | None = None
) -> LiveToolReply:
    """``savvy_screenshot(scope="browser")``: real CDP PNG + signed receipt."""
    tool_name = "savvy_screenshot"
    root = Path(state_dir)
    try:
        endpoint = resolve_cdp_endpoint(env)
        transport, version, target = _attach(endpoint)
        try:
            result = transport.send_cdp(
                "Page.captureScreenshot", {"format": "png", "fromSurface": True}
            )
            url, title = _page_identity(transport, target)
        finally:
            transport.close()
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, str) or not data:
            raise LiveCaptureError("browser page returned no image data")
        try:
            png_bytes = base64.b64decode(data, validate=True)
        except Exception as exc:
            raise LiveCaptureError(f"invalid base64 image data: {exc}") from None
        width, height = _png_dimensions(png_bytes)
        meta = {
            "platform": "chromium-cdp",
            "capture_tool": "cdp-page-capture",
            "media_type": "image/png",
            "width": width,
            "height": height,
            "artifact_sha256": hashlib.sha256(png_bytes).hexdigest(),
            "artifact_size": len(png_bytes),
            "browser_name": _clean_text(version.get("browser"), 120),
            "cdp_host": endpoint["host"],
            "cdp_port": endpoint["port"],
            "page_url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
            "page_title": _clean_text(title, MAX_TITLE_CHARS),
        }
        artifact_path = _store_png_artifact(root, png_bytes, meta["artifact_sha256"])
        receipt_payload = {
            "tool_name": tool_name,
            "mode": "live",
            "scope": "browser",
            **meta,
            "artifact_path": str(artifact_path),
        }
        receipt_info = _append_signed_receipt(root, "mcp.capture", receipt_payload)
    except LiveCaptureError as exc:
        return _fail_reply(
            root, kind="mcp.capture_failed", tool_name=tool_name, scope="browser",
            code=exc.code, error=str(exc),
        )
    except CdpError as exc:
        return _fail_reply(
            root, kind="mcp.capture_failed", tool_name=tool_name, scope="browser",
            code="capture_unavailable", error=str(exc),
        )
    inline = len(png_bytes) <= _max_inline_bytes(env)
    body = {**receipt_payload, **receipt_info, "image_inline": inline}
    content: list[dict[str, Any]] = [{"type": "text", "text": _compact(body)}]
    if inline:
        content.append({
            "type": "image",
            "data": base64.b64encode(png_bytes).decode("ascii"),
            "mimeType": "image/png",
        })
    return LiveToolReply(content=content, is_error=False)


def handle_live_browser_read(
    tool_name: str, state_dir: Path, *, env: Mapping[str, str] | None = None
) -> LiveToolReply:
    """``savvy_read_screen``/``savvy_observe`` with ``scope="browser"``."""
    root = Path(state_dir)
    kind_base = "mcp.observe" if tool_name == "savvy_observe" else "mcp.read_screen"
    try:
        endpoint = resolve_cdp_endpoint(env)
        transport, version, target = _attach(endpoint)
        try:
            raw = transport._evaluate(_OBSERVE_JS, tool_name)
            accessibility = _ax_summary(transport)
            url, title = _page_identity(transport, target)
        finally:
            transport.close()
        if not isinstance(raw, str):
            raise LiveCaptureError("browser page returned no DOM observation")
        try:
            observed = json.loads(raw)
        except ValueError as exc:
            raise LiveCaptureError(f"browser DOM observation was not JSON: {exc}") from None
        if not isinstance(observed, dict):
            raise LiveCaptureError("browser DOM observation was not an object")
        url = str(observed.get("url") or url)
        title = str(observed.get("title") or title)
        elements = observed.get("elements")
        elements = elements if isinstance(elements, list) else []
        elements = [el for el in elements if isinstance(el, dict)][:MAX_INTERACTIVE]
        tags = [str(el.get("tag") or "") for el in elements]
        counts = {
            "interactive": len(elements),
            "links": tags.count("a"),
            "buttons": tags.count("button"),
            "inputs": sum(1 for t in tags if t in ("input", "select", "textarea")),
        }
        interactive_sha256 = hashlib.sha256(
            json.dumps(elements, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        ax_roles_sha256 = hashlib.sha256(
            json.dumps(accessibility["roles"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt_payload = {
            "tool_name": tool_name,
            "mode": "live",
            "scope": "browser",
            "browser_name": _clean_text(version.get("browser"), 120),
            "cdp_host": endpoint["host"],
            "cdp_port": endpoint["port"],
            "page_url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
            "page_title": _clean_text(title, MAX_TITLE_CHARS),
            "interactive_count": counts["interactive"],
            "link_count": counts["links"],
            "button_count": counts["buttons"],
            "input_count": counts["inputs"],
            "interactive_sha256": interactive_sha256,
            "ax_node_count": accessibility["nodes"],
            "ax_roles_sha256": ax_roles_sha256,
        }
        receipt_info = _append_signed_receipt(root, kind_base, receipt_payload)
    except LiveCaptureError as exc:
        return _fail_reply(
            root, kind=f"{kind_base}_failed", tool_name=tool_name, scope="browser",
            code=exc.code, error=str(exc),
        )
    except CdpError as exc:
        return _fail_reply(
            root, kind=f"{kind_base}_failed", tool_name=tool_name, scope="browser",
            code="capture_unavailable", error=str(exc),
        )
    body = {
        "tool_name": tool_name,
        "mode": "live",
        "scope": "browser",
        "url": url,
        "title": title,
        "heading": _clean_text(observed.get("heading"), 200),
        "counts": counts,
        "interactive": elements,
        "accessibility": accessibility,
        "cdp": {
            "host": endpoint["host"],
            "port": endpoint["port"],
            "browser": _clean_text(version.get("browser"), 120),
            "protocol": _clean_text(version.get("protocol"), 40),
        },
        **receipt_info,
    }
    return LiveToolReply(content=[{"type": "text", "text": _compact(body)}], is_error=False)
