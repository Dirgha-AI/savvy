"""Chrome DevTools Protocol browser transport, standard library only.

Savvy's DOM driver (``browser_dom.DomDriver``) needs a ``Transport``:
``call(method, params) -> dict`` for ``snapshot``/``click``/``fill``/``press``.
This module supplies that transport with no third-party dependency: it finds a
Chrome page target over the DevTools HTTP endpoint, opens a minimal RFC 6455
WebSocket by hand, and speaks CDP over it.

Design notes
------------
- Discovery uses ``GET /json/list``; a ``type == "page"`` target is chosen,
  preferring one whose URL contains ``target_url``. The error text says how to
  start Chrome with remote debugging when nothing answers.
- The WebSocket client implements only what CDP needs: the HTTP upgrade with
  ``Sec-WebSocket-Accept`` verification, masked client frames, all three
  payload length forms, server-side fragmentation reassembly, ping -> pong and
  close. No extensions are offered, so no compression is negotiated.
- One ``Runtime.evaluate`` installs a small page-side helper
  (``window.__savvy``) that numbers *visible* interactive/labelled elements
  from the live DOM. Refs are 1-based indexes into that table, revalidated on
  every use, so a navigation invalidates them loudly instead of silently.
- Every failure is a ``CdpError`` naming the transport call that failed; a
  broken socket is dropped so the next call reconnects.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any, NamedTuple

from .browser_a11y import flatten_ax_nodes

__all__ = [
    "CdpError",
    "CdpTransport",
    "ChromiumProcess",
    "Frame",
    "OPCODE_BINARY",
    "OPCODE_CLOSE",
    "OPCODE_CONT",
    "OPCODE_PING",
    "OPCODE_PONG",
    "OPCODE_TEXT",
    "WebSocket",
    "accept_key",
    "decode_frame",
    "encode_frame",
    "find_chromium",
    "launch_chromium",
]

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA

_CHROME_HINT = (
    "start Chrome with remote debugging, e.g. "
    '"chrome --remote-debugging-port=9222 --user-data-dir=<temp dir>"'
)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from .egress import EgressGuard


class CdpError(RuntimeError):
    """Typed CDP/WebSocket failure; ``method`` is the call that failed."""

    def __init__(self, method: str, message: str = "") -> None:
        self.method = method
        self.detail = message
        text = f"cdp transport call {method!r} failed"
        if message:
            text += f": {message}"
        super().__init__(text)


class Frame(NamedTuple):
    """One parsed WebSocket frame plus whatever bytes followed it."""

    fin: bool
    opcode: int
    payload: bytes
    rest: bytes


# -- WebSocket wire format ---------------------------------------------------


def accept_key(key: str) -> str:
    """RFC 6455 ``Sec-WebSocket-Accept`` for a client key."""
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(payload: bytes | str, opcode: int = OPCODE_TEXT, *,
                 mask: bool = True, fin: bool = True,
                 mask_key: bytes | None = None) -> bytes:
    """Serialize one frame, masked by default (client -> server)."""
    data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    head = bytearray()
    head.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    length = len(data)
    flag = 0x80 if mask else 0x00
    if length < 126:
        head.append(flag | length)
    elif length < 65536:
        head.append(flag | 126)
        head.extend(struct.pack("!H", length))
    else:
        head.append(flag | 127)
        head.extend(struct.pack("!Q", length))
    if not mask:
        return bytes(head) + data
    key = mask_key if mask_key is not None else os.urandom(4)
    if len(key) != 4:
        raise ValueError("mask_key must be exactly 4 bytes")
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(data))
    return bytes(head) + key + masked


def decode_frame(data: bytes) -> Frame:
    """Parse one frame from ``data``; ``rest`` is the unconsumed tail."""
    buf = bytes(data)
    if len(buf) < 2:
        raise CdpError("websocket", "incomplete frame header")
    fin = bool(buf[0] & 0x80)
    opcode = buf[0] & 0x0F
    masked = bool(buf[1] & 0x80)
    length = buf[1] & 0x7F
    index = 2
    if length == 126:
        if len(buf) < index + 2:
            raise CdpError("websocket", "incomplete 16-bit length")
        length = struct.unpack("!H", buf[index:index + 2])[0]
        index += 2
    elif length == 127:
        if len(buf) < index + 8:
            raise CdpError("websocket", "incomplete 64-bit length")
        length = struct.unpack("!Q", buf[index:index + 8])[0]
        index += 8
    key = b""
    if masked:
        if len(buf) < index + 4:
            raise CdpError("websocket", "incomplete mask key")
        key = buf[index:index + 4]
        index += 4
    if len(buf) < index + length:
        raise CdpError("websocket", "incomplete frame payload")
    payload = buf[index:index + length]
    if masked:
        payload = bytes(byte ^ key[pos % 4] for pos, byte in enumerate(payload))
    return Frame(fin, opcode, payload, buf[index + length:])


class _SocketReader:
    """Buffered reads on a socket, keeping leftover bytes across calls."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buffer = bytearray()

    def read_until(self, marker: bytes) -> bytes:
        while marker not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("websocket", "connection closed during handshake")
            self.buffer.extend(chunk)
        end = self.buffer.index(marker) + len(marker)
        out = bytes(self.buffer[:end])
        del self.buffer[:end]
        return out

    def read_exact(self, count: int) -> bytes:
        while len(self.buffer) < count:
            chunk = self.sock.recv(max(4096, count - len(self.buffer)))
            if not chunk:
                raise CdpError("websocket", "connection closed mid-frame")
            self.buffer.extend(chunk)
        out = bytes(self.buffer[:count])
        del self.buffer[:count]
        return out


class WebSocket:
    """Minimal RFC 6455 client: upgrade, masked frames, ping/pong, close."""

    def __init__(self, host: str, port: int, path: str = "/",
                 timeout: float = 10.0) -> None:
        self.host = host
        self.port = int(port)
        self.path = path or "/"
        self.timeout = float(timeout)
        self.sock: socket.socket | None = None
        self.reader: _SocketReader | None = None
        self.key = ""
        self.accept = ""

    # -- lifecycle ----------------------------------------------------------
    def connect(self) -> None:
        """TCP connect, send the upgrade, verify the accept token."""
        if self.sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), self.timeout)
        except OSError as exc:
            raise CdpError(
                "websocket",
                f"cannot connect to {self.host}:{self.port} ({exc}); {_CHROME_HINT}",
            ) from exc
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass  # best-effort latency fix; never fatal
        self.sock = sock
        self.reader = _SocketReader(sock)
        self.key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {self.key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        try:
            sock.sendall(request.encode("ascii"))
            raw = self.reader.read_until(b"\r\n\r\n")
        except OSError as exc:
            self.close()
            raise CdpError("websocket", f"handshake failed: {exc}") from exc
        head = raw.decode("latin-1").split("\r\n")
        status = head[0] if head else ""
        if " 101" not in status:
            self.close()
            raise CdpError("websocket", f"handshake refused: {status!r}")
        headers = {}
        for line in head[1:]:
            if ":" in line:
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
        expected = accept_key(self.key)
        got = headers.get("sec-websocket-accept", "")
        if got != expected:
            self.close()
            raise CdpError(
                "websocket",
                f"handshake accept mismatch: expected {expected!r}, got {got!r}",
            )
        self.accept = got

    def close(self) -> None:
        """Send a close frame when possible, then drop the socket."""
        sock, self.sock, self.reader = self.sock, None, None
        if sock is None:
            return
        try:
            sock.sendall(encode_frame(b"", OPCODE_CLOSE))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def __enter__(self) -> "WebSocket":
        self.connect()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- frames -------------------------------------------------------------
    def send_text(self, text: str) -> None:
        self._send(encode_frame(text, OPCODE_TEXT))

    def send_pong(self, payload: bytes) -> None:
        self._send(encode_frame(payload, OPCODE_PONG))

    def _send(self, data: bytes) -> None:
        if self.sock is None:
            raise CdpError("websocket", "not connected")
        try:
            self.sock.sendall(data)
        except OSError as exc:
            raise CdpError("websocket", f"send failed: {exc}") from exc

    def read_frame(self) -> tuple[bool, int, bytes]:
        """Read one frame: (fin, opcode, payload)."""
        if self.reader is None:
            raise CdpError("websocket", "not connected")
        try:
            head = self.reader.read_exact(2)
            length = head[1] & 0x7F
            masked = bool(head[1] & 0x80)
            extra = 2 if length == 126 else 8 if length == 127 else 0
            if extra:
                raw = self.reader.read_exact(extra)
                length = struct.unpack("!H" if extra == 2 else "!Q", raw)[0]
            key = self.reader.read_exact(4) if masked else b""
            payload = self.reader.read_exact(length) if length else b""
        except TimeoutError as exc:
            raise CdpError(
                "websocket", f"timed out after {self.timeout:g}s waiting for the peer"
            ) from exc
        except OSError as exc:
            raise CdpError("websocket", f"read failed: {exc}") from exc
        if masked:
            payload = bytes(byte ^ key[pos % 4] for pos, byte in enumerate(payload))
        return bool(head[0] & 0x80), head[0] & 0x0F, payload

    def recv_message(self) -> str:
        """Read one whole text message, answering pings and fragmentation."""
        chunks: list[bytes] = []
        while True:
            fin, opcode, payload = self.read_frame()
            if opcode == OPCODE_PING:
                self.send_pong(payload)
                continue
            if opcode == OPCODE_PONG:
                continue
            if opcode == OPCODE_CLOSE:
                self.close()
                raise CdpError("websocket", "peer closed the connection")
            if opcode in (OPCODE_TEXT, OPCODE_BINARY):
                chunks = [payload]
            elif opcode == OPCODE_CONT:
                if not chunks:
                    raise CdpError("websocket", "continuation without a start frame")
                chunks.append(payload)
            else:
                raise CdpError("websocket", f"unsupported opcode {opcode}")
            if fin:
                return b"".join(chunks).decode("utf-8", "replace")


# -- page-side element table -------------------------------------------------

_HELPER_JS = r"""
if (!window.__savvy || window.__savvy.version !== 4) {
  const ROLE_BY_TAG = {
    a: 'link', area: 'link', button: 'button', select: 'combobox', textarea: 'textbox',
    datalist: 'listbox', optgroup: 'group', option: 'option', output: 'status',
    progress: 'progressbar', meter: 'meter', dialog: 'dialog', details: 'group',
    summary: 'button', fieldset: 'group', legend: 'label', label: 'label',
    h1: 'heading', h2: 'heading', h3: 'heading', h4: 'heading', h5: 'heading',
    h6: 'heading', img: 'img', figure: 'figure', figcaption: 'caption',
    ul: 'list', ol: 'list', li: 'listitem', dl: 'list', dt: 'term', dd: 'definition',
    table: 'table', thead: 'rowgroup', tbody: 'rowgroup', tfoot: 'rowgroup',
    tr: 'row', td: 'cell', th: 'columnheader', caption: 'caption',
    form: 'form', nav: 'navigation', main: 'main', header: 'banner',
    footer: 'contentinfo', aside: 'complementary', section: 'region',
    article: 'article', p: 'paragraph', iframe: 'iframe', video: 'video',
    audio: 'audio', canvas: 'canvas', svg: 'img', hr: 'separator'
  };
  const INPUT_ROLE = {
    text: 'textbox', search: 'searchbox', email: 'textbox', url: 'textbox',
    tel: 'textbox', password: 'textbox', number: 'spinbutton', range: 'slider',
    checkbox: 'checkbox', radio: 'radio', button: 'button', submit: 'button',
    reset: 'button', image: 'button', file: 'button', color: 'button',
    date: 'textbox', month: 'textbox', week: 'textbox', time: 'textbox',
    'datetime-local': 'textbox', hidden: ''
  };
  const SELECTOR = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary', 'details',
    'label', 'option', '[role]', '[aria-label]', '[aria-labelledby]',
    '[contenteditable="true"]', '[tabindex]:not([tabindex="-1"])', '[onclick]',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'img[alt]', 'iframe'
  ].join(',');
  const MAX_ELEMENTS = 300;
  const tagOf = (el) => (el.tagName || '').toLowerCase();
  const collapse = (text) => String(text || '').replace(/\s+/g, ' ').trim();
  const roleOf = (el) => {
    const aria = (el.getAttribute('role') || '').trim().toLowerCase();
    if (aria) return aria.split(/\s+/)[0];
    const tag = tagOf(el);
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').trim().toLowerCase();
      const mapped = INPUT_ROLE[type];
      return mapped === undefined ? 'textbox' : mapped;
    }
    if (tag === 'a' && !el.hasAttribute('href')) return 'generic';
    return ROLE_BY_TAG[tag] || 'generic';
  };
  const nameOf = (el) => {
    const label = (el.getAttribute('aria-label') || '').trim();
    if (label) return label;
    const by = (el.getAttribute('aria-labelledby') || '').trim();
    if (by) {
      const parts = by.split(/\s+/).map((id) => {
        const node = (el.ownerDocument || document).getElementById(id);
        return node ? collapse(node.textContent) : '';
      }).filter((part) => part.length > 0);
      if (parts.length) return parts.join(' ');
    }
    const alt = (el.getAttribute('alt') || '').trim();
    if (alt) return alt;
    const title = (el.getAttribute('title') || '').trim();
    if (title) return title;
    const text = collapse(el.textContent);
    if (text) return text.length > 120 ? text.slice(0, 117) + '...' : text;
    const placeholder = (el.getAttribute('placeholder') || '').trim();
    if (placeholder) return placeholder;
    const name = (el.getAttribute('name') || '').trim();
    if (name) return name;
    return (el.getAttribute('value') || '').trim();
  };
  const valueOf = (el) => {
    const tag = tagOf(el);
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if (el.type === 'checkbox' || el.type === 'radio') return el.checked ? 'true' : 'false';
      return String(el.value == null ? '' : el.value);
    }
    const now = el.getAttribute('aria-valuenow');
    if (now !== null) return String(now);
    if (el.isContentEditable) return collapse(el.textContent);
    return '';
  };
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return {
      left: Math.round(r.left), top: Math.round(r.top),
      width: Math.round(r.width), height: Math.round(r.height)
    };
  };
  const isVisible = (el) => {
    if (!el.isConnected) return false;
    const rects = el.getClientRects();
    if (!rects || rects.length === 0) return false;
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === 'none' || style.visibility === 'hidden' ||
        style.visibility === 'collapse') return false;
    if (parseFloat(style.opacity || '1') === 0) return false;
    const rect = rects[0];
    return rect.width > 0 && rect.height > 0;
  };
  window.__savvy = {
    version: 4,
    refs: [],
    frames: [],
    depth() {
      const stack = window.__savvy.requireScope();
      let n = 0;
      for (let i = 0; i < stack.length; i += 1) {
        let doc = null;
        try {
          doc = stack[i].contentDocument;
        } catch (e) {
          doc = null;
        }
        if (doc) n += 1;
      }
      return n;
    },
    requireScope() {
      const stack = window.__savvy.frames || [];
      for (let i = 0; i < stack.length; i += 1) {
        const fr = stack[i];
        if (!fr || !fr.isConnected) {
          throw new Error('frame_detached: the active iframe was removed from the page; switch back to top or select the frame again');
        }
      }
      return stack;
    },
    scope() {
      const stack = window.__savvy.requireScope();
      for (let i = stack.length - 1; i >= 0; i -= 1) {
        const fr = stack[i];
        let doc = null;
        try {
          doc = fr.contentDocument;
        } catch (e) {
          doc = null;
        }
        if (!doc) {
          throw new Error('frame_detached: the active iframe is no longer accessible; switch back to top or select the frame again');
        }
        return doc;
      }
      return document;
    },
    enterFrameIndex(index) {
      const doc = window.__savvy.scope();
      const frames = Array.from(doc.querySelectorAll('iframe'));
      const fr = frames[index];
      if (!fr) return { ok: false, error: 'no iframe at index ' + index };
      let sub = null;
      try {
        sub = fr.contentDocument;
      } catch (e) {
        sub = null;
      }
      if (!sub) return { ok: false, error: 'cross-origin iframe' };
      const stack = window.__savvy.frames || [];
      stack.push(fr);
      window.__savvy.frames = stack;
      window.__savvy.refs = [];
      return {
        ok: true, index: index, depth: window.__savvy.depth(),
        name: String(fr.name || ''), src: String(fr.src || '')
      };
    },
    exitFrame() {
      const stack = window.__savvy.frames || [];
      stack.pop();
      window.__savvy.frames = stack.filter((fr) => fr && fr.isConnected);
      window.__savvy.refs = [];
      return { ok: true, depth: window.__savvy.depth() };
    },
    resolve(ref) {
      window.__savvy.requireScope();
      const list = window.__savvy.refs || [];
      const el = list[ref - 1];
      if (!el || !el.isConnected) return null;
      return el;
    },
    snapshot() {
      const seen = new Set();
      const nodes = [];
      const records = [];
      const doc = window.__savvy.scope();
      const found = doc.querySelectorAll(SELECTOR);
      for (let i = 0; i < found.length && records.length < MAX_ELEMENTS; i += 1) {
        const el = found[i];
        if (seen.has(el)) continue;
        seen.add(el);
        if (!isVisible(el)) continue;
        const role = roleOf(el);
        if (!role) continue;
        const rect = rectOf(el);
        records.push({
          ref: records.length + 1,
          role: role,
          name: nameOf(el),
          value: valueOf(el),
          enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
          visible: true,
          left: rect.left, top: rect.top,
          width: rect.width, height: rect.height
        });
        nodes.push(el);
      }
      window.__savvy.refs = nodes;
      return records;
    },
    center(ref) {
      const el = window.__savvy.resolve(ref);
      if (!el) return null;
      el.scrollIntoView({ block: 'center', inline: 'center' });
      const r = el.getBoundingClientRect();
      let ox = 0;
      let oy = 0;
      if (el.ownerDocument !== document) {
        const stack = window.__savvy.frames || [];
        for (let i = 0; i < stack.length; i += 1) {
          const fr = stack[i];
          if (!fr || !fr.isConnected) continue;
          const box = fr.getBoundingClientRect();
          ox += box.left + (fr.clientLeft || 0);
          oy += box.top + (fr.clientTop || 0);
        }
      }
      return {
        x: Math.round(ox + r.left + r.width / 2),
        y: Math.round(oy + r.top + r.height / 2),
        width: Math.round(r.width), height: Math.round(r.height)
      };
    },
    fill(ref, text) {
      const el = window.__savvy.resolve(ref);
      if (!el) return null;
      el.focus();
      const tag = tagOf(el);
      if (tag === 'input' || tag === 'textarea') {
        const proto = tag === 'input'
          ? window.HTMLInputElement.prototype
          : window.HTMLTextAreaElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, text);
      } else if (tag === 'select') {
        el.value = text;
      } else if (el.isContentEditable) {
        el.textContent = text;
      } else {
        el.value = text;
      }
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return { ok: true, value: String(el.value == null ? '' : el.value) };
    },
    select(ref, value) {
      const el = window.__savvy.resolve(ref);
      if (!el) return null;
      if (tagOf(el) !== 'select') return { ok: false, error: 'not a select element' };
      const wanted = String(value == null ? '' : value);
      const options = Array.from(el.options || []);
      const match = options.find((opt) => opt.value === wanted)
        || options.find((opt) => collapse(opt.textContent) === wanted.trim());
      if (!match) return { ok: false, error: 'no such option' };
      el.value = match.value;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return { ok: true, value: String(el.value == null ? '' : el.value) };
    }
  };
}
"""

_SNAPSHOT_JS = "(() => {\n" + _HELPER_JS + "\nreturn window.__savvy.snapshot();\n})()"
_CENTER_JS = ("(() => {\n" + _HELPER_JS
              + "\nreturn window.__savvy.center(%d);\n})()")
_FILL_JS = ("(() => {\n" + _HELPER_JS
            + "\nreturn window.__savvy.fill(%d, %s);\n})()")
_SELECT_JS = ("(() => {\n" + _HELPER_JS
              + "\nreturn window.__savvy.select(%d, %s);\n})()")

_SET_VALUE_FN = r"""
function(text) {
  this.focus();
  const tag = (this.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea') {
    const proto = tag === 'input'
      ? window.HTMLInputElement.prototype
      : window.HTMLTextAreaElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(this, text); else this.value = text;
  } else if (this.isContentEditable) {
    this.textContent = text;
  } else {
    this.value = text;
  }
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true, value: String(this.value == null ? '' : this.value) };
}
"""

_SELECT_FN = r"""
function(value) {
  const tag = (this.tagName || '').toLowerCase();
  if (tag !== 'select') return { ok: false, error: 'not a select element' };
  const wanted = String(value == null ? '' : value);
  const options = Array.from(this.options || []);
  const match = options.find((opt) => opt.value === wanted)
    || options.find((opt) => String(opt.textContent || '').trim() === wanted.trim());
  if (!match) return { ok: false, error: 'no such option' };
  this.value = match.value;
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true, value: String(this.value == null ? '' : this.value) };
}
"""

# CDP key payloads for Input.dispatchKeyEvent; text is keyDown-only.
_KEY_MAP: dict[str, dict[str, Any]] = {
    "Enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
    "Tab": {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9},
    "Escape": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
    "Backspace": {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8},
    "Delete": {"key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46},
    "Insert": {"key": "Insert", "code": "Insert", "windowsVirtualKeyCode": 45},
    "Home": {"key": "Home", "code": "Home", "windowsVirtualKeyCode": 36},
    "End": {"key": "End", "code": "End", "windowsVirtualKeyCode": 35},
    "PageUp": {"key": "PageUp", "code": "PageUp", "windowsVirtualKeyCode": 33},
    "PageDown": {"key": "PageDown", "code": "PageDown", "windowsVirtualKeyCode": 34},
    "ArrowUp": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38},
    "ArrowDown": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40},
    "ArrowLeft": {"key": "ArrowLeft", "code": "ArrowLeft", "windowsVirtualKeyCode": 37},
    "ArrowRight": {"key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
    "Shift": {"key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16},
    "Control": {"key": "Control", "code": "ControlLeft", "windowsVirtualKeyCode": 17},
    "Alt": {"key": "Alt", "code": "AltLeft", "windowsVirtualKeyCode": 18},
    "Meta": {"key": "Meta", "code": "MetaLeft", "windowsVirtualKeyCode": 91},
    " ": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "text": " "},
    "Space": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "text": " "},
}


def key_payload(key: str) -> dict[str, Any]:
    """CDP key fields for one key name (or a single printable character)."""
    if key in _KEY_MAP:
        return dict(_KEY_MAP[key])
    if len(key) == 1:
        code = ""
        if key.isalpha() and key.isascii():
            code = f"Key{key.upper()}"
        elif key.isdigit():
            code = f"Digit{key}"
        return {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": ord(key.upper()) if key.isascii() else 0,
            "text": key,
        }
    known = ", ".join(sorted(name for name in _KEY_MAP if len(name) > 1))
    raise CdpError("press", f"unknown key {key!r}; known keys: {known}")


class CdpTransport:
    """``Transport`` over CDP: DOM snapshot, a11y fast path and page actions."""

    def __init__(self, host: str = "127.0.0.1", port: int = 9222,
                 target_url: str | None = None, timeout: float = 10.0,
                 egress: "EgressGuard | None" = None) -> None:
        self.egress = egress
        self.host = host
        self.port = int(port)
        self.target_url = target_url
        self.timeout = float(timeout)
        self.ws_url: str | None = None
        self.page_url: str | None = None
        self.events: list[dict] = []
        self._ws: WebSocket | None = None
        self._next_id = 0
        self._closed = False
        self._elements: list[dict] = []
        self._a11y_mode = False
        self._frame_active = False

    # -- discovery ----------------------------------------------------------
    def discover(self) -> str:
        """Find the page target's websocket URL via ``/json/list``."""
        url = f"http://{self.host}:{self.port}/json/list"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=min(self.timeout, 5.0)) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise CdpError(
                "discover",
                f"cannot reach the DevTools endpoint at {url} ({exc}); {_CHROME_HINT}",
            ) from exc
        if not isinstance(payload, list):
            raise CdpError("discover", f"{url} did not return a target list")
        pages = [t for t in payload
                 if isinstance(t, dict) and t.get("type") == "page"]
        if self.target_url:
            wanted = [t for t in pages if self.target_url in str(t.get("url", ""))]
            if wanted:
                pages = wanted
        if not pages:
            seen = ", ".join(
                f"{t.get('type', '?')}:{t.get('url', '')}" for t in payload
                if isinstance(t, dict)
            ) or "none"
            raise CdpError(
                "discover",
                f"no page target at {url} (saw {seen}); {_CHROME_HINT}",
            )
        target = pages[0]
        ws_url = target.get("webSocketDebuggerUrl")
        if not isinstance(ws_url, str) or not ws_url:
            raise CdpError("discover", f"page target at {url} has no webSocketDebuggerUrl")
        if self._ws is not None and ws_url != self.ws_url:
            self._drop()
        self.ws_url = ws_url
        self.page_url = str(target.get("url", ""))
        return ws_url

    # -- session ------------------------------------------------------------
    def _connect(self) -> None:
        if self._closed:
            raise CdpError("connect", "transport is closed")
        if self._ws is not None:
            return
        url = self.ws_url or self.discover()
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", ""):
            raise CdpError("connect", f"unsupported websocket scheme in {url!r}")
        host = parts.hostname or self.host
        port = parts.port or self.port
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        ws = WebSocket(host, port, path, timeout=self.timeout)
        try:
            ws.connect()
        except Exception:
            ws.close()
            raise
        self._ws = ws

    def _drop(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            ws.close()

    def send_cdp(self, method: str, params: dict | None = None) -> dict:
        """Send one raw CDP command and return its ``result`` object."""
        self._connect()
        assert self._ws is not None
        self._next_id += 1
        msg_id = self._next_id
        payload = json.dumps({"id": msg_id, "method": method,
                              "params": dict(params or {})})
        try:
            self._ws.send_text(payload)
        except CdpError as exc:
            self._drop()
            raise CdpError(method, exc.detail) from exc
        while True:
            try:
                raw = self._ws.recv_message()
            except CdpError as exc:
                self._drop()
                raise CdpError(method, exc.detail) from exc
            try:
                message = json.loads(raw)
            except ValueError as exc:
                raise CdpError(method, f"Chrome sent a non-JSON frame: {exc}") from exc
            if not isinstance(message, dict):
                continue
            if message.get("id") != msg_id:
                self.events.append(message)
                continue
            error = message.get("error")
            if error:
                if isinstance(error, dict):
                    text = str(error.get("message", "CDP error"))
                    code = error.get("code")
                    if code is not None:
                        text = f"{text} (code {code})"
                else:
                    text = str(error)
                raise CdpError(method, text)
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _evaluate(self, expression: str, method: str) -> Any:
        result = self.send_cdp("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        })
        details = result.get("exceptionDetails")
        if details:
            exception = details.get("exception") or {}
            text = (exception.get("description") or details.get("text")
                    or "page script raised")
            raise CdpError(method, f"page script failed: {text}")
        inner = result.get("result")
        if not isinstance(inner, dict):
            return None
        return inner.get("value")

    # -- Transport protocol -------------------------------------------------
    def call(self, method: str, params: dict | None = None) -> dict:
        """Run one transport call; unknown methods are refused."""
        data = dict(params or {})
        handler = {
            "snapshot": self._snapshot,
            "a11y_snapshot": self._a11y_snapshot,
            "frame": self._frame,
            "navigate": self._navigate,
            "click": self._click,
            "fill": self._fill,
            "select": self._select,
            "upload": self._upload,
            "scroll": self._scroll,
            "screenshot": self._screenshot,
            "press": self._press,
        }.get(method)
        if handler is None:
            raise CdpError(
                method,
                f"unknown transport method {method!r}; known: a11y_snapshot, "
                "click, fill, frame, navigate, press, screenshot, scroll, select, "
                "snapshot, upload",
            )
        try:
            return handler(data)
        except CdpError as exc:
            if exc.method == method:
                raise
            raise CdpError(method, exc.detail or str(exc)) from exc
        except Exception as exc:  # fail closed: name the call
            raise CdpError(method, str(exc)) from exc

    def _ref(self, method: str, params: dict) -> int:
        ref = params.get("ref")
        if isinstance(ref, bool) or not isinstance(ref, int):
            raise CdpError(method, f"ref must be an int, got {ref!r}")
        if ref < 1:
            raise CdpError(method, f"ref must be >= 1, got {ref}")
        if ref > len(self._elements):
            raise CdpError(
                method,
                f"ref {ref} is out of range 1..{len(self._elements)}; "
                "call snapshot() first",
            )
        return ref

    def _a11y_node(self, method: str, params: dict) -> tuple[int, int]:
        if not self._a11y_mode:
            raise CdpError(
                method, "a11y action requires a11y_snapshot() first")
        ref = self._ref(method, params)
        node = self._elements[ref - 1]
        backend = node.get("backend_node_id")
        if isinstance(backend, bool) or not isinstance(backend, int):
            raise CdpError(method, f"a11y ref {ref} has no backend node id")
        return ref, backend

    def _resolve_object(self, method: str, backend: int) -> str:
        result = self.send_cdp("DOM.resolveNode", {"backendNodeId": backend})
        obj = result.get("object")
        object_id = obj.get("objectId") if isinstance(obj, dict) else None
        if not isinstance(object_id, str) or not object_id:
            raise CdpError(method, f"backend node {backend} did not resolve to an object")
        return object_id

    @staticmethod
    def _check_exception(method: str, result: dict) -> None:
        details = result.get("exceptionDetails")
        if details:
            exception = details.get("exception") or {}
            text = (exception.get("description") or details.get("text")
                    or "page function raised")
            raise CdpError(method, f"page script failed: {text}")

    def _snapshot(self, params: dict) -> dict:
        value = self._evaluate(_SNAPSHOT_JS, "snapshot")
        if not isinstance(value, list):
            raise CdpError(
                "snapshot",
                f"page returned {type(value).__name__}, expected a list of elements",
            )
        self._elements = [item for item in value if isinstance(item, dict)]
        self._a11y_mode = False
        return {"elements": self._elements}

    def _frame(self, params: dict) -> dict:
        """Switch the snapshot/action scope to an iframe (index) or back to top."""
        if params.get("top") is True:
            value = self._evaluate(
                "(() => {\n" + _HELPER_JS + "\nreturn window.__savvy.exitFrame();\n})()",
                "frame")
            if not isinstance(value, dict) or value.get("ok") is not True:
                raise CdpError("frame", "exitFrame did not return ok")
            depth = value.get("depth")
            self._frame_active = isinstance(depth, int) and not isinstance(depth, bool) \
                and depth > 0
            self._elements = []
            self._a11y_mode = False
            return {"ok": True, "top": True,
                    "depth": depth if isinstance(depth, int) else 0}
        index = params.get("index", 0)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise CdpError("frame",
                           f"frame index must be a non-negative int, got {index!r}")
        value = self._evaluate(
            "(() => {\n" + _HELPER_JS
            + "\nreturn window.__savvy.enterFrameIndex(%d);\n})()" % index,
            "frame")
        if not isinstance(value, dict):
            raise CdpError("frame", "enterFrameIndex returned a non-object")
        if value.get("ok") is not True:
            raise CdpError("frame", str(value.get("error", "frame switch failed")))
        depth = value.get("depth")
        self._frame_active = isinstance(depth, int) and not isinstance(depth, bool) \
            and depth > 0
        self._elements = []
        self._a11y_mode = False
        return {"ok": True, "frame": {
            "index": index,
            "depth": depth if isinstance(depth, int) else 1,
            "name": str(value.get("name", "")),
            "src": str(value.get("src", "")),
        }}

    def _a11y_snapshot(self, params: dict) -> dict:
        if self._frame_active:
            try:
                depth = self._evaluate(
                    "(() => {\n" + _HELPER_JS + "\nreturn window.__savvy.depth();\n})()",
                    "frame")
            except CdpError as exc:
                if "frame_detached" not in str(exc):
                    raise
                raise CdpError(
                    "frame_detached",
                    "frame_detached: the active iframe was removed from the page; "
                    "switch back to top or select the frame again") from exc
            if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0:
                return self._snapshot(params)
            raise CdpError(
                "frame_detached",
                "frame_detached: the active iframe was removed from the page; "
                "switch back to top or select the frame again")
        result = self.send_cdp("Accessibility.getFullAXTree", {})
        nodes = result.get("nodes")
        if not isinstance(nodes, list):
            raise CdpError(
                "a11y_snapshot",
                f"page returned {type(nodes).__name__}, expected a node list",
            )
        elements = flatten_ax_nodes(nodes)
        self._elements = elements
        self._a11y_mode = True
        return {"elements": elements}

    def _navigate(self, params: dict) -> dict:
        url = params.get("url")
        if not isinstance(url, str) or not url.strip():
            raise CdpError("navigate", "navigate needs a non-empty 'url' string")
        url = url.strip()
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme not in ("http", "https", "about", "data"):
            raise CdpError(
                "navigate",
                f"unsupported URL scheme {scheme!r}; use http, https, about or data",
            )
        if self.egress is not None:
            # Defence in depth for callers that reach the transport directly:
            # a refused host never becomes a Page.navigate.
            self.egress.enforce(url)
        result = self.send_cdp("Page.navigate", {"url": url})
        if isinstance(result, dict) and result.get("errorText"):
            raise CdpError("navigate", str(result.get("errorText")))
        try:
            self._evaluate(
                "(() => {\n"
                "  if (window.__savvy) {\n"
                "    window.__savvy.frames = [];\n"
                "    window.__savvy.refs = [];\n"
                "  }\n"
                "  return true;\n"
                "})()",
                "navigate")
        except CdpError as exc:
            # A full document navigation destroys the old execution context and
            # replaces the helper anyway; any other failure leaves JS/Python
            # frame scope out of sync, so it must not be swallowed.
            text = str(exc).lower()
            if not any(token in text for token in
                       ("context", "destroyed", "cannot find context")):
                raise
        self._elements = []
        self._a11y_mode = False
        self._frame_active = False
        frame = result.get("frameId", "") if isinstance(result, dict) else ""
        return {"ok": True, "url": url, "frame_id": str(frame or "")}

    def _dispatch_click(self, x: int, y: int) -> None:
        base = {"x": int(x), "y": int(y), "button": "left", "clickCount": 1}
        self.send_cdp("Input.dispatchMouseEvent", {**base, "type": "mousePressed"})
        self.send_cdp("Input.dispatchMouseEvent", {**base, "type": "mouseReleased"})

    def _click(self, params: dict) -> dict:
        if self._a11y_mode:
            ref, backend = self._a11y_node("click", params)
            box = self.send_cdp("DOM.getBoxModel", {"backendNodeId": backend})
            model = box.get("model") if isinstance(box.get("model"), dict) else {}
            quad = (model.get("content") or model.get("border")
                    or model.get("padding"))
            if (not isinstance(quad, list) or len(quad) != 8
                    or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                               for v in quad)):
                raise CdpError("click", f"a11y ref {ref} has no layout box")
            x = int(round(sum(quad[0::2]) / 4))
            y = int(round(sum(quad[1::2]) / 4))
            self._dispatch_click(x, y)
            return {"ok": True, "ref": ref, "x": x, "y": y}
        ref = self._ref("click", params)
        info = self._evaluate(_CENTER_JS % ref, "click")
        if not isinstance(info, dict) or "x" not in info or "y" not in info:
            raise CdpError(
                "click",
                f"ref {ref} is no longer a live element; call snapshot() again",
            )
        x, y = int(info["x"]), int(info["y"])
        self._dispatch_click(x, y)
        return {"ok": True, "ref": ref, "x": x, "y": y}

    def _fill(self, params: dict) -> dict:
        text = params.get("text", "")
        if not isinstance(text, str):
            raise CdpError("fill", f"text must be a string, got {type(text).__name__}")
        if self._a11y_mode:
            ref, backend = self._a11y_node("fill", params)
            object_id = self._resolve_object("fill", backend)
            result = self.send_cdp("Runtime.callFunctionOn", {
                "objectId": object_id,
                "functionDeclaration": _SET_VALUE_FN,
                "arguments": [{"value": text}],
                "returnByValue": True,
            })
            self._check_exception("fill", result)
            inner = result.get("result")
            value = inner.get("value") if isinstance(inner, dict) else None
            if isinstance(value, dict):
                if value.get("ok") is False:
                    raise CdpError("fill", str(value.get("error", "fill failed")))
                out_value = str(value.get("value", ""))
            else:
                out_value = "" if value is None else str(value)
            self._elements[ref - 1]["value"] = out_value
            return {"ok": True, "ref": ref, "value": out_value}
        ref = self._ref("fill", params)
        expression = _FILL_JS % (ref, json.dumps(text))
        result = self._evaluate(expression, "fill")
        if not isinstance(result, dict):
            raise CdpError(
                "fill",
                f"ref {ref} is no longer a live element; call snapshot() again",
            )
        return {"ok": True, "ref": ref, "value": str(result.get("value", ""))}

    def _select(self, params: dict) -> dict:
        value = params.get("value")
        if not isinstance(value, str):
            raise CdpError("select", f"value must be a string, got {type(value).__name__}")
        if self._a11y_mode:
            ref, backend = self._a11y_node("select", params)
            object_id = self._resolve_object("select", backend)
            result = self.send_cdp("Runtime.callFunctionOn", {
                "objectId": object_id,
                "functionDeclaration": _SELECT_FN,
                "arguments": [{"value": value}],
                "returnByValue": True,
            })
            self._check_exception("select", result)
            inner = result.get("result")
            out = inner.get("value") if isinstance(inner, dict) else None
            if not isinstance(out, dict):
                raise CdpError(
                    "select",
                    f"page returned {type(out).__name__}, expected an object",
                )
            if out.get("ok") is False:
                raise CdpError("select", str(out.get("error", "select failed")))
            selected = str(out.get("value", ""))
            self._elements[ref - 1]["value"] = selected
            return {"ok": True, "ref": ref, "value": selected}
        ref = self._ref("select", params)
        result = self._evaluate(_SELECT_JS % (ref, json.dumps(value)), "select")
        if not isinstance(result, dict):
            raise CdpError(
                "select",
                f"ref {ref} is no longer a live element; call snapshot() again",
            )
        if result.get("ok") is False:
            raise CdpError("select", str(result.get("error", "select failed")))
        return {"ok": True, "ref": ref, "value": str(result.get("value", ""))}

    def _upload(self, params: dict) -> dict:
        if self._frame_active:
            raise CdpError("upload", "upload inside a frame is not supported")
        ref, backend = self._a11y_node("upload", params)
        files = params.get("files")
        if files is None and "path" in params:
            files = [params.get("path")]
        if isinstance(files, str):
            files = [files]
        if (not isinstance(files, list) or not files
                or not all(isinstance(item, str) and item.strip() for item in files)):
            raise CdpError(
                "upload",
                "upload needs a non-empty 'path' or 'files' list of strings",
            )
        self.send_cdp("DOM.setFileInputFiles", {
            "files": list(files),
            "backendNodeId": backend,
        })
        names = ", ".join(os.path.basename(item) for item in files)
        self._elements[ref - 1]["value"] = names
        return {"ok": True, "ref": ref, "files": len(files), "value": names}

    def _scroll(self, params: dict) -> dict:
        dx = params.get("dx", 0)
        dy = params.get("dy", 0)
        for name, value in (("dx", dx), ("dy", dy)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CdpError("scroll", f"{name} must be a number, got {value!r}")
            if abs(value) > 1_000_000:
                raise CdpError("scroll", f"{name} is out of bounds")
        expression = (
            "(() => { const stack = (window.__savvy && window.__savvy.frames) || []; "
            "let w = window; for (let i = stack.length - 1; i >= 0; i -= 1) { "
            "const f = stack[i]; if (f && f.isConnected && f.contentWindow) "
            "{ w = f.contentWindow; break; } } w.scrollBy(%d, %d); "
            "return {x: Math.round(w.scrollX || 0), y: Math.round(w.scrollY || 0)}; })()"
            % (int(dx), int(dy))
        )
        value = self._evaluate(expression, "scroll")
        if isinstance(value, dict):
            try:
                return {"ok": True, "x": int(value.get("x", 0)),
                        "y": int(value.get("y", 0))}
            except (TypeError, ValueError):
                pass
        return {"ok": True, "x": 0, "y": 0}

    def _screenshot(self, params: dict) -> dict:
        fmt = params.get("format", "png")
        if not isinstance(fmt, str) or fmt.lower() not in ("png", "jpeg", "jpg"):
            raise CdpError("screenshot", f"unsupported format {fmt!r}; use png or jpeg")
        fmt = "jpeg" if fmt.lower() in ("jpeg", "jpg") else "png"
        result = self.send_cdp("Page.captureScreenshot", {
            "format": fmt,
            "fromSurface": True,
        })
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, str) or not data:
            raise CdpError("screenshot", "page returned no image data")
        try:
            base64.b64decode(data, validate=True)
        except Exception as exc:
            raise CdpError("screenshot", f"invalid base64 image data: {exc}") from exc
        return {"ok": True, "format": fmt, "data": data}

    def _press(self, params: dict) -> dict:
        key = params.get("key")
        if not isinstance(key, str) or not key:
            raise CdpError("press", "press needs a non-empty 'key' string")
        payload = key_payload(key)
        down = {"type": "keyDown", **payload}
        up = {"type": "keyUp", **{k: v for k, v in payload.items() if k != "text"}}
        self.send_cdp("Input.dispatchKeyEvent", down)
        self.send_cdp("Input.dispatchKeyEvent", up)
        return {"ok": True, "key": key}

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        """Close the websocket; later calls raise instead of reconnecting."""
        self._closed = True
        self._drop()

    def __enter__(self) -> "CdpTransport":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


# -- optional real Chromium launch -------------------------------------------


def find_chromium() -> str | None:
    """Locate a Chromium/Chrome binary (env override first, then PATH)."""
    names = []
    override = os.environ.get("SAVVY_CHROMIUM", "").strip()
    if override:
        names.append(override)
    names.extend([
        "chromium-browser", "chromium", "google-chrome",
        "google-chrome-stable", "chrome",
    ])
    for name in names:
        if os.path.sep in name or (os.path.altsep and os.path.altsep in name):
            if os.path.isfile(name) and os.access(name, os.X_OK):
                return name
            continue
        found = shutil.which(name)
        if found:
            return found
    for path in (
        "/usr/bin/chromium-browser", "/usr/bin/chromium",
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _devtools_ready(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/json/version"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=0.5) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except Exception:
        return False


def _stop_process(process: Any, grace: float = 2.0) -> None:
    """Terminate a child, then kill it if it ignores the bounded grace."""
    try:
        if process.poll() is not None:
            return
    except Exception:
        pass
    try:
        process.terminate()
    except Exception:
        pass
    try:
        process.wait(timeout=grace)
        return
    except Exception:
        pass
    try:
        process.kill()
    except Exception:
        pass
    try:
        process.wait(timeout=grace)
    except Exception:
        pass


class ChromiumProcess:
    """A launched Chromium process plus its owned temporary profile."""

    def __init__(self, process: Any, port: int, profile_dir: str | None,
                 binary: str, owned_profile: bool = True) -> None:
        self.process = process
        self.port = int(port)
        self.profile_dir = profile_dir
        self.binary = binary
        self.owned_profile = owned_profile
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _stop_process(self.process)
        if self.owned_profile and self.profile_dir:
            shutil.rmtree(self.profile_dir, ignore_errors=True)

    def __enter__(self) -> "ChromiumProcess":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def launch_chromium(binary: str | None = None, *, port: int = 0,
                    timeout: float = 10.0, profile_dir: str | None = None,
                    headless: bool = True, extra_args: list[str] | None = None,
                    popen: Any = None, probe: Any = None,
                    sleep: Any = time.sleep,
                    monotonic: Any = time.monotonic) -> ChromiumProcess:
    """Start Chromium with remote debugging, bounded wait and cleanup.

    The temporary profile is removed by ``close()``. On timeout or launch
    failure the child is stopped and the owned profile is removed before
    raising ``CdpError("launch", ...)``.
    """
    timeout = float(timeout)
    if timeout <= 0:
        raise CdpError("launch", "timeout must be positive")
    binary = binary or find_chromium()
    if not binary:
        raise CdpError(
            "launch",
            "no Chromium binary found; set SAVVY_CHROMIUM or install chromium",
        )
    if port == 0:
        port = _free_port()
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise CdpError("launch", f"port must be 1..65535, got {port!r}")
    owned_profile = profile_dir is None
    if profile_dir is None:
        profile_dir = tempfile.mkdtemp(prefix="savvy-chromium-")
    else:
        try:
            os.makedirs(profile_dir, exist_ok=True)
        except OSError as exc:
            raise CdpError("launch", f"cannot create profile dir: {exc}") from exc

    args = [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-extensions",
        "--disable-sync",
    ]
    if headless:
        args.extend(["--headless=new", "--disable-gpu", "--hide-scrollbars"])
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    if extra_args:
        if not all(isinstance(arg, str) for arg in extra_args):
            if owned_profile:
                shutil.rmtree(profile_dir, ignore_errors=True)
            raise CdpError("launch", "extra_args must be strings")
        args.extend(extra_args)

    runner = popen if popen is not None else subprocess.Popen
    process = None
    popen_kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    try:
        process = runner(args, **popen_kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        if owned_profile:
            shutil.rmtree(profile_dir, ignore_errors=True)
        raise CdpError("launch", f"failed to start {binary}: {exc}") from exc

    ready = probe if probe is not None else _devtools_ready
    deadline = monotonic() + timeout
    while True:
        try:
            if process.poll() is not None:
                break
        except Exception:
            pass
        try:
            if ready(port):
                return ChromiumProcess(process, port, profile_dir, binary,
                                       owned_profile=owned_profile)
        except Exception:
            pass
        if monotonic() >= deadline:
            break
        sleep(min(0.1, max(0.0, deadline - monotonic())))

    _stop_process(process)
    if owned_profile:
        shutil.rmtree(profile_dir, ignore_errors=True)
    raise CdpError(
        "launch",
        f"Chromium did not expose DevTools on port {port} within {timeout:g}s",
    )
