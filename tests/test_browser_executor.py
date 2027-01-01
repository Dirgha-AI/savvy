"""Browser executor tests: selector-free 20-task replay, artifacts, dry-run,
gate/receipts, timeout honesty and cleanup against a loopback fake CDP server.

No real browser is launched. The fake server speaks the CDP WebSocket framing
and the handful of commands the executor uses (Page.navigate,
Accessibility.getFullAXTree, DOM.getBoxModel/resolveNode/setFileInputFiles,
Runtime.callFunctionOn/evaluate, Input.dispatchMouseEvent and
Page.captureScreenshot), with scripted pages and state transitions.
"""
import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_a11y import (  # noqa: E402
    AmbiguousTarget,
    TargetNotFound,
    a11y_element_id,
    flatten_ax_nodes,
    number_elements,
    resolve_element,
    snapshot_contains,
)
from savvy.browser_cdp import (  # noqa: E402
    OPCODE_CLOSE,
    OPCODE_PONG,
    OPCODE_TEXT,
    CdpTransport,
    accept_key,
    encode_frame,
)
from savvy.browser_device import Approval  # noqa: E402
from savvy.browser_executor import (  # noqa: E402
    ArtifactStore,
    BrowserExecutor,
    BrowserReplay,
    load_plan,
)
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Wall-clock bound for socket operations against the in-process fake server: a
# deadlock guard, not synchronization. Correctness comes from frame ordering,
# but a 0.3 s timeout turns CPU contention from parallel test runners into a
# spurious transport timeout (observed: 8 of 80 loaded runs). Timeout honesty
# is tested separately against a deliberately silent server.
HANG_GUARD = 10.0


# -- fake CDP browser fixture -------------------------------------------------


class Reader:
    def __init__(self, conn):
        self.conn = conn
        self.buffer = bytearray()

    def read_until(self, marker):
        while marker not in self.buffer:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise EOFError("closed")
            self.buffer.extend(chunk)
        end = self.buffer.index(marker) + len(marker)
        out = bytes(self.buffer[:end])
        del self.buffer[:end]
        return out

    def read_exact(self, count):
        while len(self.buffer) < count:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise EOFError("closed")
            self.buffer.extend(chunk)
        out = bytes(self.buffer[:count])
        del self.buffer[:count]
        return out

    def read_frame(self):
        head = self.read_exact(2)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self.read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self.read_exact(8))[0]
        key = self.read_exact(4) if masked else b""
        payload = self.read_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        return opcode, payload


def el(role, name, value="", enabled=True, options=None):
    element = {"role": role, "name": name, "value": value, "enabled": enabled}
    if options is not None:
        element["options"] = list(options)
    return element


class FakePage:
    def __init__(self, url, elements, handlers=None):
        self.url = url
        self.elements = [dict(item) for item in elements]
        self.handlers = dict(handlers or {})
        self.scroll_x = 0
        self.scroll_y = 0
        self.uploads = []
        self.next_url = None

    def value(self, name):
        for item in self.elements:
            if item.get("name") == name:
                return item.get("value", "")
        return ""

    def set_value(self, name, value):
        for item in self.elements:
            if item.get("name") == name:
                item["value"] = value
                return

    def set_elements(self, elements):
        self.elements = [dict(item) for item in elements]

    def goto(self, url):
        self.next_url = url

    def run_handler(self, action, name, value=None):
        handler = self.handlers.get((action, name))
        if handler is not None:
            handler(self, value)


def _login_page():
    page = FakePage("https://fixture.test/login", [
        el("textbox", "Email"),
        el("textbox", "Password"),
        el("button", "Sign in"),
        el("link", "Forgot password?"),
    ])

    def sign_in(state, _value):
        if "@" in state.value("Email") and state.value("Password"):
            state.set_elements([el("heading", "Welcome back"),
                                el("link", "Sign out")])
        else:
            state.set_elements([
                el("heading", "Sign in"), el("alert", "Enter a valid email"),
                el("textbox", "Email"), el("textbox", "Password"),
                el("button", "Sign in"),
            ])

    def forgot(state, _value):
        state.set_elements([
            el("heading", "Reset your password"),
            el("textbox", "Email"), el("button", "Reset link"),
        ])

    def reset_link(state, _value):
        state.set_elements([el("heading", "Check your inbox")])

    page.handlers[("click", "Sign in")] = sign_in
    page.handlers[("click", "Forgot password?")] = forgot
    page.handlers[("click", "Reset link")] = reset_link
    return page


def _signup_page():
    page = FakePage("https://fixture.test/signup", [
        el("textbox", "Full name"), el("textbox", "Email"),
        el("combobox", "Country", options=["India", "United States", "Germany"]),
        el("checkbox", "Agree to terms", "false"),
        el("button", "Create account"),
    ])

    def toggle(state, _value):
        current = state.value("Agree to terms") == "true"
        state.set_value("Agree to terms", "false" if current else "true")

    def create(state, _value):
        if (state.value("Full name") and state.value("Email")
                and state.value("Agree to terms") == "true"):
            state.set_elements([el("heading", "Account created")])
        else:
            state.set_elements([el("heading", "Sign up"),
                                el("alert", "Missing fields"),
                                el("button", "Create account")])

    page.handlers[("click", "Agree to terms")] = toggle
    page.handlers[("click", "Create account")] = create
    return page


def _search_page():
    page = FakePage("https://fixture.test/search", [
        el("searchbox", "Search"), el("button", "Search"),
        el("link", "Result One"), el("link", "Result Two"),
        el("link", "Next page"),
    ])

    def do_search(state, _value):
        query = state.value("Search")
        if query:
            state.set_elements([
                el("heading", f"Results for {query}"),
                el("link", "Result One"), el("link", "Result Two"),
                el("link", "Next page"),
            ])
        else:
            state.set_elements([
                el("heading", "Search"), el("searchbox", "Search"),
                el("button", "Search"), el("alert", "Enter a search term"),
            ])

    page.handlers[("click", "Search")] = do_search
    page.handlers[("click", "Result One")] = lambda state, _: state.set_elements(
        [el("heading", "Result One details")])
    page.handlers[("click", "Result Two")] = lambda state, _: state.set_elements(
        [el("heading", "Result Two details")])
    page.handlers[("click", "Next page")] = lambda state, _: state.set_elements(
        [el("heading", "Results page 2"), el("link", "Result Three")])
    return page


def _list_page():
    page = FakePage("https://fixture.test/list", [
        el("heading", "Items"), el("link", "Item Alpha"),
        el("link", "Item Beta"), el("link", "Item Gamma"),
        el("button", "Next page"), el("button", "Delete Item Alpha"),
    ])
    page.handlers[("click", "Item Beta")] = lambda state, _: state.set_elements(
        [el("heading", "Item Beta details")])
    page.handlers[("click", "Next page")] = lambda state, _: state.set_elements(
        [el("heading", "Items page 2"), el("link", "Item Delta"),
         el("button", "Previous page")])
    page.handlers[("click", "Previous page")] = lambda state, _: state.goto(
        "https://fixture.test/list")
    page.handlers[("click", "Delete Item Alpha")] = lambda state, _: state.set_elements(
        [el("heading", "Items"), el("link", "Item Beta"),
         el("status", "Item Alpha removed")])
    return page


def _upload_page():
    page = FakePage("https://fixture.test/upload", [
        el("button", "Choose file"), el("button", "Upload file"),
    ])

    def choose(state, value):
        state.set_value("Choose file", value or "")
        if not any(item["name"] == "file selected" for item in state.elements):
            state.elements.append(el("status", "file selected"))

    def upload(state, _value):
        if state.value("Choose file"):
            state.set_elements([el("heading", "Upload complete")])
        else:
            state.set_elements([el("heading", "Upload"),
                                el("alert", "No file selected")])

    page.handlers[("upload", "Choose file")] = choose
    page.handlers[("click", "Upload file")] = upload
    return page


def _form_page():
    page = FakePage("https://fixture.test/form", [
        el("textbox", "Name"), el("textbox", "Message"),
        el("combobox", "Priority", "Normal", options=["Low", "Normal", "High"]),
        el("checkbox", "Subscribe", "false"),
        el("button", "Submit form"), el("button", "Send message"),
    ])

    def toggle(state, _value):
        current = state.value("Subscribe") == "true"
        state.set_value("Subscribe", "false" if current else "true")

    def submit(state, _value):
        if state.value("Name") and state.value("Message"):
            state.set_elements([el("heading", "Form submitted")])
        else:
            state.set_elements([el("heading", "Contact form"),
                                el("alert", "Name required")])

    page.handlers[("click", "Subscribe")] = toggle
    page.handlers[("click", "Submit form")] = submit
    page.handlers[("click", "Send message")] = lambda state, _: state.set_elements(
        [el("heading", "Message sent")])
    return page


def _settings_page():
    page = FakePage("https://fixture.test/settings", [
        el("combobox", "Language", "English", options=["English", "Hindi", "French"]),
        el("combobox", "Theme", "Light", options=["Light", "Dark"]),
        el("textbox", "Display name"), el("button", "Save settings"),
    ])
    page.handlers[("click", "Save settings")] = lambda state, _: state.set_elements(
        [el("heading", "Settings saved")])
    return page


def _checkout_page():
    page = FakePage("https://fixture.test/checkout", [el("button", "Add to cart")])
    page.handlers[("click", "Add to cart")] = lambda state, _: state.set_elements(
        [el("heading", "Cart (1 item)"), el("button", "Checkout")])
    page.handlers[("click", "Checkout")] = lambda state, _: state.set_elements(
        [el("heading", "Order placed")])
    return page


def _dashboard_page():
    page = FakePage("https://fixture.test/dashboard", [
        el("heading", "Dashboard"), el("button", "Sign out"),
    ])
    page.handlers[("click", "Sign out")] = lambda state, _: state.set_elements(
        [el("heading", "Signed out")])
    return page


def _reports_page():
    page = FakePage("https://fixture.test/reports", [
        el("heading", "Reports"), el("searchbox", "Filter reports"),
        el("button", "Apply filter"), el("link", "Monthly report"),
    ])

    def apply_filter(state, _value):
        query = state.value("Filter reports")
        state.set_elements([el("heading", f"Filtered: {query}")])

    page.handlers[("click", "Apply filter")] = apply_filter
    return page


def _ambiguous_page():
    return FakePage("https://fixture.test/ambiguous", [
        el("button", "Go"), el("button", "Go"),
    ])


PAGES = {
    "https://fixture.test/login": _login_page,
    "https://fixture.test/signup": _signup_page,
    "https://fixture.test/search": _search_page,
    "https://fixture.test/list": _list_page,
    "https://fixture.test/upload": _upload_page,
    "https://fixture.test/form": _form_page,
    "https://fixture.test/settings": _settings_page,
    "https://fixture.test/checkout": _checkout_page,
    "https://fixture.test/dashboard": _dashboard_page,
    "https://fixture.test/reports": _reports_page,
    "https://fixture.test/ambiguous": _ambiguous_page,
}


class FakeBrowserServer:
    """Loopback HTTP + WebSocket CDP fixture with scripted pages."""

    def __init__(self, pages=None, *, silent=None, fail=None):
        self.pages = dict(pages or PAGES)
        self.silent = set(silent or ())
        self.fail = dict(fail or {})
        self.requests = []
        self._conns = []
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(5.0)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = Reader(conn)
            request = reader.read_until(b"\r\n\r\n").decode("latin-1")
            if "upgrade: websocket" not in request.lower():
                body = json.dumps([{
                    "id": "PAGE1", "type": "page", "title": "Fake",
                    "url": "https://fixture.test/",
                    "webSocketDebuggerUrl":
                        f"ws://127.0.0.1:{self.port}/devtools/page/PAGE1",
                }]).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n" + body)
                return
            key = ""
            for line in request.split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n").encode("latin-1"))
            ctx = {"state": FakePage("about:blank", [])}
            while not self._stop.is_set():
                try:
                    opcode, payload = reader.read_frame()
                except (OSError, EOFError):
                    return
                if opcode == OPCODE_CLOSE:
                    try:
                        conn.sendall(encode_frame(b"", OPCODE_CLOSE, mask=False))
                    except OSError:
                        pass
                    return
                if opcode == OPCODE_PONG:
                    continue
                if opcode != OPCODE_TEXT:
                    continue
                message = json.loads(payload.decode("utf-8"))
                self.requests.append(message)
                reply = self._reply(ctx, message)
                if reply is not None:
                    conn.sendall(encode_frame(
                        json.dumps(reply).encode("utf-8"), OPCODE_TEXT, mask=False))
        except (OSError, EOFError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _reply(self, ctx, message):
        method = message.get("method")
        if method in self.silent:
            return None
        if method in self.fail:
            return {"id": message.get("id"),
                    "error": {"code": -32000, "message": self.fail[method]}}
        try:
            result = self._dispatch(ctx, method, message.get("params") or {})
        except Exception as exc:
            return {"id": message.get("id"),
                    "error": {"code": -32000, "message": str(exc)}}
        return {"id": message.get("id"), "result": result}

    def _apply_transition(self, ctx):
        state = ctx["state"]
        if state.next_url:
            url = state.next_url
            factory = self.pages.get(url)
            ctx["state"] = factory() if factory else FakePage(
                url, [el("heading", "Not found")])
        return ctx["state"]

    @staticmethod
    def _rect(index):
        return 20, 20 + index * 44, 160, 28

    def _element(self, state, backend):
        index = int(backend) - 1
        if index < 0 or index >= len(state.elements):
            raise ValueError(f"backend node {backend} out of range")
        return index, state.elements[index]

    def _dispatch(self, ctx, method, params):
        state = ctx["state"]
        if method == "Page.navigate":
            url = str(params.get("url", ""))
            factory = self.pages.get(url)
            ctx["state"] = factory() if factory else FakePage(
                url, [el("heading", "Not found")])
            return {"frameId": f"FRAME-{len(self.requests)}"}
        if method == "Accessibility.getFullAXTree":
            nodes = [{
                "nodeId": "0", "ignored": True, "role": {"value": "none"},
                "name": {"value": ""},
            }]
            for index, item in enumerate(state.elements, start=1):
                nodes.append({
                    "nodeId": str(index),
                    "ignored": False,
                    "role": {"value": item.get("role", "")},
                    "name": {"value": item.get("name", "")},
                    "value": {"value": item.get("value", "")},
                    "properties": [{
                        "name": "disabled",
                        "value": {"value": not item.get("enabled", True)},
                    }],
                    "backendDOMNodeId": index,
                })
            return {"nodes": nodes}
        if method == "DOM.getBoxModel":
            _index, item = self._element(state, params.get("backendNodeId"))
            index = int(params.get("backendNodeId")) - 1
            left, top, width, height = self._rect(index)
            return {"model": {"content": [
                left, top, left + width, top,
                left + width, top + height, left, top + height,
            ]}}
        if method == "DOM.resolveNode":
            index, _item = self._element(state, params.get("backendNodeId"))
            return {"object": {"objectId": f"obj-{index + 1}"}}
        if method == "Runtime.callFunctionOn":
            match = re.fullmatch(r"obj-(\d+)", str(params.get("objectId", "")))
            if not match:
                raise ValueError("bad objectId")
            _index, item = self._element(state, match.group(1))
            args = params.get("arguments") or []
            value = str(args[0].get("value", "")) if args else ""
            fn = str(params.get("functionDeclaration", ""))
            if "options" in fn:
                options = item.get("options") or []
                if value not in options:
                    return {"result": {"value": {"ok": False, "error": "no such option"}}}
                item["value"] = value
                state.run_handler("select", item["name"], value)
                self._apply_transition(ctx)
                return {"result": {"value": {"ok": True, "value": value}}}
            item["value"] = value
            state.run_handler("fill", item["name"], value)
            self._apply_transition(ctx)
            return {"result": {"value": {"ok": True, "value": value}}}
        if method == "DOM.setFileInputFiles":
            _index, item = self._element(state, params.get("backendNodeId"))
            files = params.get("files")
            if not isinstance(files, list) or not files:
                raise ValueError("files must be a non-empty list")
            names = [os.path.basename(str(item_path)) for item_path in files]
            item["value"] = ", ".join(names)
            state.uploads.extend(files)
            state.run_handler("upload", item["name"], names[0])
            self._apply_transition(ctx)
            return {}
        if method == "Input.dispatchMouseEvent":
            if params.get("type") == "mouseReleased":
                x, y = int(params.get("x", -1)), int(params.get("y", -1))
                for index, item in enumerate(state.elements):
                    left, top, width, height = self._rect(index)
                    if left <= x <= left + width and top <= y <= top + height:
                        state.run_handler("click", item["name"])
                        self._apply_transition(ctx)
                        break
            return {}
        if method == "Runtime.evaluate":
            expression = str(params.get("expression", ""))
            match = re.search(r"window\.scrollBy\((-?\d+),\s*(-?\d+)\)", expression)
            if match:
                state.scroll_x += int(match.group(1))
                state.scroll_y += int(match.group(2))
                return {"result": {"value": {
                    "x": state.scroll_x, "y": state.scroll_y}}}
            return {"result": {"value": True}}
        if method == "Page.captureScreenshot":
            marker = f"{state.url}|{len(state.elements)}|{state.scroll_y}".encode()
            data = base64.b64encode(PNG_MAGIC + marker).decode("ascii")
            return {"data": data}
        raise ValueError(f"unexpected CDP method {method}")

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


# -- selector-free 20-task fixture suite -------------------------------------


def target(role, label):
    return {"a11y_id": a11y_element_id(role, label), "role": role, "label": label}


def click_step(role, label):
    return {"kind": "click", **target(role, label)}


def type_step(role, label, text):
    return {"kind": "type", **target(role, label), "text": text}


def select_step(role, label, value):
    return {"kind": "select", **target(role, label), "value": value}


def upload_step(role, label, path):
    return {"kind": "upload", **target(role, label), "path": path}


def nav_step(url):
    return {"kind": "navigate", "url": url}


def scroll_step(dy):
    return {"kind": "scroll", "dy": dy}


def screenshot_step(name):
    return {"kind": "screenshot", "name": name}


def assert_step(text, present=True):
    return {"kind": "assert_text", "text": text, "present": present}


TASKS = [
    {"task": "login", "steps": [
        nav_step("https://fixture.test/login"),
        type_step("textbox", "Email", "user@example.com"),
        type_step("textbox", "Password", "correct-horse"),
        click_step("button", "Sign in"),
        assert_step("Welcome back"),
        screenshot_step("login-done"),
    ]},
    {"task": "password_reset", "steps": [
        nav_step("https://fixture.test/login"),
        click_step("link", "Forgot password?"),
        assert_step("Reset your password"),
        type_step("textbox", "Email", "user@example.com"),
        click_step("button", "Reset link"),
        assert_step("Check your inbox"),
    ]},
    {"task": "signup", "steps": [
        nav_step("https://fixture.test/signup"),
        type_step("textbox", "Full name", "Asha Rao"),
        type_step("textbox", "Email", "asha@example.com"),
        select_step("combobox", "Country", "India"),
        click_step("checkbox", "Agree to terms"),
        click_step("button", "Create account"),
        assert_step("Account created"),
        screenshot_step("signup-done"),
    ]},
    {"task": "signup_validation", "steps": [
        nav_step("https://fixture.test/signup"),
        click_step("button", "Create account"),
        assert_step("Missing fields"),
    ]},
    {"task": "search_basic", "steps": [
        nav_step("https://fixture.test/search"),
        type_step("searchbox", "Search", "savvy"),
        click_step("button", "Search"),
        assert_step("Results for savvy"),
        click_step("link", "Result One"),
        assert_step("Result One details"),
        screenshot_step("search-done"),
    ]},
    {"task": "search_empty", "steps": [
        nav_step("https://fixture.test/search"),
        click_step("button", "Search"),
        assert_step("Enter a search term"),
    ]},
    {"task": "search_page2", "steps": [
        nav_step("https://fixture.test/search"),
        type_step("searchbox", "Search", "notebooks"),
        click_step("button", "Search"),
        click_step("link", "Next page"),
        assert_step("Results page 2"),
    ]},
    {"task": "list_item_detail", "steps": [
        nav_step("https://fixture.test/list"),
        click_step("link", "Item Beta"),
        assert_step("Item Beta details"),
    ]},
    {"task": "list_paginate", "steps": [
        nav_step("https://fixture.test/list"),
        click_step("button", "Next page"),
        assert_step("Items page 2"),
        click_step("button", "Previous page"),
        assert_step("Items"),
    ]},
    {"task": "list_delete", "approval": True, "steps": [
        nav_step("https://fixture.test/list"),
        click_step("button", "Delete Item Alpha"),
        assert_step("Item Alpha removed"),
    ]},
    {"task": "list_scroll", "steps": [
        nav_step("https://fixture.test/list"),
        scroll_step(600),
        assert_step("Items"),
        screenshot_step("list-scrolled"),
    ]},
    {"task": "upload_file", "approval": True, "steps": [
        nav_step("https://fixture.test/upload"),
        upload_step("button", "Choose file", "/tmp/report.txt"),
        assert_step("report.txt"),
        assert_step("file selected"),
        click_step("button", "Upload file"),
        assert_step("Upload complete"),
        screenshot_step("upload-done"),
    ]},
    {"task": "upload_missing", "approval": True, "steps": [
        nav_step("https://fixture.test/upload"),
        click_step("button", "Upload file"),
        assert_step("No file selected"),
    ]},
    {"task": "form_fill", "steps": [
        nav_step("https://fixture.test/form"),
        type_step("textbox", "Name", "Asha"),
        type_step("textbox", "Message", "Hello from Savvy"),
        select_step("combobox", "Priority", "High"),
        click_step("checkbox", "Subscribe"),
        click_step("button", "Submit form"),
        assert_step("Form submitted"),
        screenshot_step("form-done"),
    ]},
    {"task": "form_validation", "steps": [
        nav_step("https://fixture.test/form"),
        click_step("button", "Submit form"),
        assert_step("Name required"),
    ]},
    {"task": "contact_send", "approval": True, "steps": [
        nav_step("https://fixture.test/form"),
        type_step("textbox", "Name", "Asha"),
        type_step("textbox", "Message", "Hello"),
        click_step("button", "Send message"),
        assert_step("Message sent"),
    ]},
    {"task": "settings_select", "steps": [
        nav_step("https://fixture.test/settings"),
        select_step("combobox", "Language", "Hindi"),
        select_step("combobox", "Theme", "Dark"),
        click_step("button", "Save settings"),
        assert_step("Settings saved"),
        screenshot_step("settings-done"),
    ]},
    {"task": "checkout", "approval": True, "steps": [
        nav_step("https://fixture.test/checkout"),
        click_step("button", "Add to cart"),
        click_step("button", "Checkout"),
        assert_step("Order placed"),
        screenshot_step("checkout-done"),
    ]},
    {"task": "dashboard_logout", "steps": [
        nav_step("https://fixture.test/dashboard"),
        click_step("button", "Sign out"),
        assert_step("Signed out"),
    ]},
    {"task": "report_filter", "steps": [
        nav_step("https://fixture.test/reports"),
        type_step("searchbox", "Filter reports", "Q4"),
        click_step("button", "Apply filter"),
        assert_step("Filtered: Q4"),
    ]},
]


def make_plan(task):
    return {"version": 1, "task": task["task"], "steps": task["steps"]}


def find_keys(node, wanted, out=None):
    out = [] if out is None else out
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.casefold() in wanted:
                out.append(key)
            find_keys(value, wanted, out)
    elif isinstance(node, list):
        for item in node:
            find_keys(item, wanted, out)
    return out


class SelectorFreeReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FakeBrowserServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_twenty_tasks_replay_selector_free_with_artifacts_and_receipts(self):
        self.assertEqual(len(TASKS), 20)
        forbidden = {"selector", "css", "css_selector", "xpath", "query_selector"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts_root = root / "artifacts"
            receipts = ReceiptLog(root / "receipts.jsonl")
            all_artifacts = []
            for task in TASKS:
                plan = make_plan(task)
                self.assertEqual(find_keys(plan, forbidden), [],
                                 f"{task['task']} contains a selector key")
                for step in task["steps"]:
                    if step["kind"] in ("click", "type", "select", "upload"):
                        self.assertIn("a11y_id", step)
                        self.assertIn("label", step)
                        self.assertNotIn("selector", step)
                with self.subTest(task=task["task"]):
                    transport = CdpTransport(port=self.server.port, timeout=3.0)
                    try:
                        executor = BrowserExecutor(
                            transport=transport,
                            artifacts=ArtifactStore(artifacts_root),
                            receipts=receipts,
                            mode=ActuationMode.DRIVE,
                            approval=(Approval() if task.get("approval") else None),
                        )
                        result = executor.replay(plan)
                    finally:
                        transport.close()
                    self.assertTrue(result.ok, result.detail)
                    self.assertEqual(result.failed_at, None)
                    self.assertEqual(result.executed, len(task["steps"]))
                    self.assertEqual(result.dry_run, 0)
                    self.assertEqual(result.model_calls, 0)
                    self.assertIn("selector-free", result.detail)
                    all_artifacts.extend(result.artifacts)
                    self.assertTrue(any(art.kind == "a11y" for art in result.artifacts))
                    if any(step["kind"] == "screenshot" for step in task["steps"]):
                        self.assertTrue(any(art.kind == "screenshots"
                                            for art in result.artifacts))

            self.assertTrue(all_artifacts)
            kinds = {art.kind for art in all_artifacts}
            self.assertIn("a11y", kinds)
            self.assertIn("screenshots", kinds)
            for art in all_artifacts:
                path = Path(art.path)
                self.assertTrue(path.exists(), art.path)
                data = path.read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), art.sha256)
                self.assertEqual(len(data), art.size)
                self.assertTrue(str(path).startswith(str(artifacts_root)))
            a11y_files = list((artifacts_root / "a11y").glob("*.json"))
            png_files = list((artifacts_root / "screenshots").glob("*.png"))
            self.assertTrue(a11y_files)
            self.assertTrue(png_files)
            for png in png_files:
                self.assertTrue(png.read_bytes().startswith(PNG_MAGIC))
            snapshot_doc = json.loads(a11y_files[0].read_text(encoding="utf-8"))
            self.assertTrue(all("id" in item and "ref" in item
                                for item in snapshot_doc["elements"]))

            ok, detail = verify(receipts.path)
            self.assertTrue(ok, detail)
            log_text = receipts.path.read_text(encoding="utf-8")
            self.assertNotIn("user@example.com", log_text)
            self.assertNotIn("correct-horse", log_text)
            self.assertNotIn("report.txt", log_text)
            lines = [json.loads(line) for line in log_text.splitlines() if line.strip()]
            self.assertTrue(any(line["kind"] == "browser_replay" for line in lines))
            self.assertTrue(any(line["kind"] == "browser" for line in lines))


# -- dry-run, gate, receipts, failure, validation -----------------------------


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeBrowserServer()
        self.addCleanup(self.server.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.receipts = ReceiptLog(self.root / "receipts.jsonl")

    def make(self, mode=ActuationMode.DRY_RUN, **kwargs):
        transport = CdpTransport(port=self.server.port, timeout=HANG_GUARD)
        self.addCleanup(transport.close)
        return BrowserExecutor(
            transport=transport,
            artifacts=ArtifactStore(self.root / "artifacts"),
            receipts=self.receipts,
            mode=mode,
            **kwargs,
        )

    def test_dry_run_is_default_and_dispatches_nothing(self):
        executor = self.make()
        self.assertEqual(executor.mode, ActuationMode.DRY_RUN)
        steps = [
            {"kind": "navigate", "url": "https://fixture.test/login"},
            click_step("button", "Sign in"),
            type_step("textbox", "Email", "user@example.com"),
            select_step("combobox", "Country", "India"),
            upload_step("button", "Choose file", "/tmp/report.txt"),
            scroll_step(120),
            screenshot_step("dry"),
            {"kind": "snapshot"},
        ]
        outcomes = [executor.act(step, approval=Approval()) for step in steps]
        self.assertTrue(all(o.status == "dry_run" for o in outcomes))
        self.assertEqual(len(executor.planned), len(steps))
        self.assertEqual(self.server.requests, [])
        self.assertEqual(list((self.root / "artifacts").rglob("*")), [])
        plan = make_plan(TASKS[0])
        result = executor.replay(plan)
        self.assertFalse(result.ok)
        self.assertEqual(result.executed, 0)
        self.assertEqual(result.dry_run, len(plan["steps"]))
        self.assertEqual(self.server.requests, [])
        ok, detail = verify(self.receipts.path)
        self.assertTrue(ok, detail)

    def test_dry_run_still_blocks_credentials_and_asks_for_approval(self):
        executor = self.make()
        blocked = executor.act(type_step("textbox", "Email", "my password is hunter2"))
        self.assertEqual(blocked.status, "blocked")
        self.assertIn("credential", blocked.reason)
        needs = executor.act(click_step("button", "Delete Item Alpha"))
        self.assertEqual(needs.status, "needs_approval")
        approved = executor.act(click_step("button", "Delete Item Alpha"),
                                approval=Approval())
        self.assertEqual(approved.status, "dry_run")
        self.assertEqual(self.server.requests, [])

    def test_denied_dict_and_unknown_approval_fail_closed(self):
        executor = self.make()
        for handle in ({"granted": False, "status": "denied"},
                       {"granted": "yes"}, object()):
            outcome = executor.act(click_step("button", "Delete Item Alpha"),
                                   approval=handle)
            self.assertEqual(outcome.status, "needs_approval", repr(handle))
        granted = executor.act(click_step("button", "Delete Item Alpha"),
                               approval={"granted": True, "status": "granted"})
        self.assertEqual(granted.status, "dry_run")

    def test_live_gate_block_approval_and_mode_fail_closed(self):
        executor = self.make(mode=ActuationMode.DRIVE)
        blocked = executor.act(type_step("textbox", "Email", "my password is hunter2"))
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(self.server.requests, [])
        needs = executor.act(click_step("button", "Delete Item Alpha"))
        self.assertEqual(needs.status, "needs_approval")
        self.assertEqual(self.server.requests, [])
        nav = executor.act({"kind": "navigate", "url": "https://fixture.test/list"})
        self.assertEqual(nav.status, "executed")
        done = executor.act(click_step("button", "Delete Item Alpha"),
                            approval=Approval())
        self.assertEqual(done.status, "executed")
        self.assertEqual(done.a11y_id, a11y_element_id("button", "Delete Item Alpha"))
        guide = self.make(mode=ActuationMode.GUIDE)
        refused = guide.act(click_step("button", "Sign in"))
        self.assertEqual(refused.status, "blocked")
        self.assertIn("mode guide", refused.reason)
        selector = executor.act({"kind": "click", "selector": "#sign-in"})
        self.assertEqual(selector.status, "blocked")
        self.assertIn("selector-free", selector.reason)
        unknown = executor.act({"kind": "hover", "label": "Sign in"})
        self.assertEqual(unknown.status, "blocked")
        ok, detail = verify(self.receipts.path)
        self.assertTrue(ok, detail)
        log_text = self.receipts.path.read_text(encoding="utf-8")
        self.assertNotIn("hunter2", log_text)
        self.assertNotIn("#sign-in", log_text)

    def test_snapshot_and_screenshot_artifacts_are_hashed_and_stored(self):
        executor = self.make(mode=ActuationMode.DRIVE)
        nav = executor.act({"kind": "navigate", "url": "https://fixture.test/login"})
        self.assertEqual(nav.status, "executed")
        snap = executor.act({"kind": "snapshot"})
        self.assertEqual(snap.status, "executed")
        self.assertTrue(snap.result)
        self.assertEqual(snap.artifact.kind, "a11y")
        self.assertTrue(Path(snap.artifact.path).exists())
        self.assertEqual(snap.artifact.sha256,
                         hashlib.sha256(Path(snap.artifact.path).read_bytes()).hexdigest())
        shot = executor.act({"kind": "screenshot", "name": "login-home"})
        self.assertEqual(shot.status, "executed")
        self.assertEqual(shot.artifact.kind, "screenshots")
        self.assertTrue(shot.artifact.path.endswith(".png"))
        self.assertTrue(Path(shot.artifact.path).read_bytes().startswith(PNG_MAGIC))
        self.assertEqual(shot.result["sha256"], shot.artifact.sha256)
        ok, detail = verify(self.receipts.path)
        self.assertTrue(ok, detail)
        records = [json.loads(line) for line in
                   self.receipts.path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(all("screenshot" not in key for rec in records
                            for key in rec["payload"]))

    def test_transport_timeout_and_error_are_honest_and_cleaned_up(self):
        timeout_server = FakeBrowserServer(silent={"Page.captureScreenshot"})
        self.addCleanup(timeout_server.stop)
        transport = CdpTransport(port=timeout_server.port, timeout=0.2)
        executor = BrowserExecutor(
            transport=transport,
            artifacts=ArtifactStore(self.root / "timeout-artifacts"),
            receipts=self.receipts,
            mode=ActuationMode.DRIVE,
        )
        outcome = executor.act({"kind": "screenshot"})
        self.assertEqual(outcome.status, "error")
        self.assertIn("timed out", outcome.reason.lower())
        self.assertEqual(outcome.receipt_hash != "", True)
        executor.close()
        executor.close()
        self.assertTrue(transport._closed)
        after = executor.act({"kind": "snapshot"})
        self.assertEqual(after.status, "error")
        self.assertIn("closed", after.reason)

        fail_server = FakeBrowserServer(fail={"Page.navigate": "navigation refused"})
        self.addCleanup(fail_server.stop)
        fail_transport = CdpTransport(port=fail_server.port, timeout=1.0)
        fail_exec = BrowserExecutor(
            transport=fail_transport,
            artifacts=ArtifactStore(self.root / "fail-artifacts"),
            receipts=self.receipts,
            mode=ActuationMode.DRIVE,
        )
        failed = fail_exec.act({"kind": "navigate", "url": "https://fixture.test/login"})
        self.assertEqual(failed.status, "error")
        self.assertIn("navigation refused", failed.reason)
        fail_exec.close()
        ok, detail = verify(self.receipts.path)
        self.assertTrue(ok, detail)

    def test_replay_fails_closed_on_missing_or_ambiguous_target(self):
        executor = self.make(mode=ActuationMode.DRIVE)
        missing = {"version": 1, "task": "missing", "steps": [
            nav_step("https://fixture.test/login"),
            click_step("button", "Not a real button"),
        ]}
        result = executor.replay(missing)
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 1)
        self.assertIn("target", result.detail)
        self.assertFalse(any(r.get("method") == "Input.dispatchMouseEvent"
                             for r in self.server.requests))
        ambiguous = {"version": 1, "task": "ambiguous", "steps": [
            nav_step("https://fixture.test/ambiguous"),
            {"kind": "click", "role": "button", "label": "Go"},
        ]}
        result = executor.replay(ambiguous)
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 1)
        self.assertIn("target", result.detail)

    def test_plan_validation_rejects_selectors_and_bad_shape(self):
        with self.assertRaises(ValueError) as caught:
            BrowserReplay(self.make()).replay({
                "version": 1, "task": "bad",
                "steps": [{"kind": "click", "selector": "#submit"}],
            })
        self.assertIn("selector", str(caught.exception))
        with self.assertRaises(ValueError):
            BrowserReplay(self.make()).replay({"version": 2, "steps": []})
        with self.assertRaises(ValueError):
            BrowserReplay(self.make()).replay({"version": 1, "steps": "nope"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(make_plan(TASKS[0])), encoding="utf-8")
            self.assertEqual(load_plan(path)["task"], "login")
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({
                "version": 1, "task": "bad",
                "steps": [{"kind": "click", "xpath": "//button"}],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_plan(bad)


class A11yHelperTests(unittest.TestCase):
    def test_stable_ids_and_numbering(self):
        rows = number_elements([
            {"role": "button", "name": "Go", "enabled": True},
            {"role": "button", "name": "Go", "enabled": True},
            {"role": "textbox", "name": "Email", "value": "a@b.c"},
            {"role": "", "name": "skip"},
        ])
        self.assertEqual([r["ref"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[0]["id"], a11y_element_id("button", "Go"))
        self.assertEqual(rows[1]["id"], a11y_element_id("button", "Go", 1))
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])
        self.assertEqual(rows[2]["value"], "a@b.c")

    def test_flatten_ax_nodes_skips_ignored_and_disabled(self):
        nodes = [
            {"nodeId": "0", "ignored": True, "role": {"value": "none"}},
            {"nodeId": "1", "role": {"value": "button"}, "name": {"value": "Go"},
             "properties": [{"name": "disabled", "value": {"value": True}}],
             "backendDOMNodeId": 7},
            {"nodeId": "2", "role": {"value": "textbox"}, "name": {"value": "Q"},
             "value": {"value": "hi"}, "backendDOMNodeId": 8},
        ]
        rows = flatten_ax_nodes(nodes)
        self.assertEqual([r["role"] for r in rows], ["button", "textbox"])
        self.assertFalse(rows[0]["enabled"])
        self.assertEqual(rows[0]["backend_node_id"], 7)

    def test_resolve_element_selector_free(self):
        rows = number_elements([
            {"role": "button", "name": "Save"},
            {"role": "button", "name": "Delete"},
            {"role": "button", "name": "Go"},
            {"role": "button", "name": "Go"},
        ])
        self.assertEqual(resolve_element(rows, label="Save")["ref"], 1)
        self.assertEqual(
            resolve_element(rows, a11y_id=a11y_element_id("button", "Delete"))["ref"], 2)
        self.assertEqual(
            resolve_element(rows, a11y_id="stale", label="Save")["ref"], 1)
        with self.assertRaises(TargetNotFound):
            resolve_element(rows, label="Missing")
        with self.assertRaises(AmbiguousTarget):
            resolve_element(rows, role="button", label="Go")
        with self.assertRaises(TargetNotFound):
            resolve_element(rows, a11y_id="a11y-missing")
        self.assertTrue(snapshot_contains(rows, "save"))
        self.assertFalse(snapshot_contains(rows, "save", present=False))
        self.assertTrue(snapshot_contains(rows, "missing", present=False))

    def test_artifact_store_is_content_addressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(tmp)
            first = store.save_bytes("screenshots", "my shot.png", b"abc", ext="png")
            second = store.save_bytes("screenshots", "other.png", b"abc", ext="png")
            self.assertEqual(first.sha256, second.sha256)
            self.assertEqual(first.path, second.path)
            self.assertTrue(Path(first.path).exists())
            self.assertTrue(first.path.startswith(str(Path(tmp))))
            doc = store.save_json("a11y", "snap", {"elements": []})
            self.assertTrue(doc.path.endswith(".json"))


class FrameSwitchTests(unittest.TestCase):
    """Selector-free frame switching: switch scope into an iframe by index or back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.receipts = ReceiptLog(self.root / "receipts.jsonl")

    def make(self, mode=ActuationMode.DRY_RUN, transport=None):
        self.transport = transport if transport is not None else FrameFakeTransport()
        return BrowserExecutor(
            transport=self.transport,
            artifacts=ArtifactStore(self.root / "artifacts"),
            receipts=self.receipts,
            mode=mode,
        )

    def test_frame_dry_run_plans_without_dispatch(self):
        executor = self.make()
        outcome = executor.act({"kind": "frame", "index": 0})
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(executor.planned[-1], ("frame", {"index": 0}))

    def test_frame_switches_scope_and_acts_inside_it(self):
        executor = self.make(mode=ActuationMode.DRIVE)
        switched = executor.act({"kind": "frame", "index": 0})
        self.assertEqual(switched.status, "executed")
        self.assertEqual(self.transport.calls[0],
                         ("frame", {"index": 0}))
        clicked = executor.act(click_step("button", "Continue"))
        self.assertEqual(clicked.status, "executed")
        self.assertEqual(self.transport.calls[-1][0], "click")
        back = executor.act({"kind": "frame", "top": True})
        self.assertEqual(back.status, "executed")
        self.assertEqual(self.transport.calls[-1], ("frame", {"top": True}))

    def test_frame_cross_origin_error_is_a_typed_outcome(self):
        transport = FrameFakeTransport(error="cross-origin iframe")
        executor = self.make(mode=ActuationMode.DRIVE, transport=transport)
        outcome = executor.act({"kind": "frame", "index": 0})
        self.assertEqual(outcome.status, "error")
        self.assertIn("cross-origin iframe", outcome.reason)

    def test_frame_step_validation(self):
        executor = self.make()
        for step in ({"kind": "frame"}, {"kind": "frame", "index": -1},
                     {"kind": "frame", "index": True}, {"kind": "frame", "index": "0"}):
            outcome = executor.act(step)
            self.assertEqual(outcome.status, "blocked", step)
            self.assertIn("index", outcome.reason)

    def test_frame_switch_is_not_an_approval_gated_action(self):
        executor = self.make(mode=ActuationMode.DRIVE)
        outcome = executor.act({"kind": "frame", "index": 0})
        self.assertEqual(outcome.status, "executed")


class FrameFakeTransport:
    """Minimal transport: frame switching plus one button inside the frame."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "a11y_snapshot":
            return {"elements": [{"role": "button", "name": "Continue"}]}
        if method == "frame":
            if self.error is not None:
                raise RuntimeError(self.error)
            if params.get("top"):
                return {"ok": True, "top": True}
            return {"ok": True, "frame": {"index": params.get("index"),
                                          "name": "pay", "src": "https://pay.test/frame"}}
        if method == "click":
            return {"ok": True, "ref": params.get("ref", 1)}
        raise AssertionError(f"unexpected call {method} {params}")


if __name__ == "__main__":
    unittest.main()
