"""Live CDP path against an already-running Chrome/Chromium, gated.

``live_browser`` launches its own throwaway Chrome. This module attaches to a
Chrome you started with ``--remote-debugging-port`` (for example your real,
logged-in profile), so Savvy's stdlib CDP transport and ``DomDriver`` can work
the live page: discover targets over ``/json/version`` and ``/json/list``,
connect, snapshot the DOM, then navigate, fill, click or press with readback.

Every session is gated behind ``SAVVY_LIVE=1`` unless the caller is already
behind an opt-in live flag (``require_live=False``, used by ``savvy cdp
--live``). Fail closed: an unreachable endpoint, missing target, CDP error or
bad payload raises :class:`CdpLiveError` naming the step. HTTP discovery is
stdlib only (``urllib`` with proxies disabled) and the transport, opener and
factories are injectable so tests stay hermetic.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

from .browser_cdp import CdpError, CdpTransport
from .browser_dom import DomDriver, DomError

LIVE_ENV = "SAVVY_LIVE"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9222
CHROME_HINT = (
    "start Chrome with remote debugging, e.g. "
    '"chrome --remote-debugging-port=9222 --user-data-dir=<temp dir>"')


def _normalise(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    path = parts.path.rstrip("/") or "/"
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}{query}"


class CdpLiveError(RuntimeError):
    """The live CDP path failed at a named step; nothing is guessed."""

    def __init__(self, step: str, detail: str = "") -> None:
        self.step = step
        self.detail = detail
        super().__init__(f"cdp {step}: {detail}" if detail else f"cdp {step} failed")


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get(LIVE_ENV, "")).strip() == "1"


def default_opener(url: str, timeout: float):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=timeout)


def _http_json(host: str, port: int, path: str, timeout: float, opener=None,
               step: str = "discover") -> Any:
    url = f"http://{host}:{port}{path}"
    open_url = opener or default_opener
    try:
        with open_url(url, timeout=max(0.1, min(timeout, 5.0))) as response:
            raw = response.read()
    except Exception as exc:
        raise CdpLiveError(step, f"cannot reach {url} ({type(exc).__name__}: {exc}); "
                                 f"{CHROME_HINT}") from exc
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise CdpLiveError(step, f"{url} did not return JSON: {exc}") from exc


def read_version(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 timeout: float = 5.0, opener=None) -> dict:
    """Read ``/json/version``: browser name, protocol version, browser ws URL."""
    data = _http_json(host, port, "/json/version", timeout, opener, step="version")
    if not isinstance(data, dict):
        raise CdpLiveError("version", "/json/version did not return an object")
    browser = data.get("Browser")
    if not isinstance(browser, str) or not browser.strip():
        raise CdpLiveError("version", "/json/version has no Browser field")
    ws_url = data.get("webSocketDebuggerUrl")
    if not isinstance(ws_url, str) or not ws_url:
        raise CdpLiveError("version", "/json/version has no webSocketDebuggerUrl")
    return {"browser": browser.strip(),
            "protocol": str(data.get("Protocol-Version", "")),
            "ws_url": ws_url}


def list_pages(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
               timeout: float = 5.0, opener=None) -> list[dict]:
    """List page targets from ``/json/list`` (id, url, title, ws URL)."""
    data = _http_json(host, port, "/json/list", timeout, opener, step="targets")
    if not isinstance(data, list):
        raise CdpLiveError("targets", "/json/list did not return a list")
    pages: list[dict] = []
    for item in data:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        ws_url = item.get("webSocketDebuggerUrl")
        if not isinstance(ws_url, str) or not ws_url:
            continue
        pages.append({"id": str(item.get("id", "")), "url": str(item.get("url", "")),
                      "title": str(item.get("title", "")), "ws_url": ws_url})
    return pages


def pick_page(pages: list[dict], target_url: str | None = None) -> dict:
    """Choose a page target; an explicit ``target_url`` with no match fails closed."""
    if not pages:
        raise CdpLiveError("targets", f"no page target on this endpoint; {CHROME_HINT}")
    if target_url:
        for page in pages:
            if target_url in page["url"]:
                return page
        seen = ", ".join(page["url"] or "?" for page in pages)
        raise CdpLiveError(
            "targets", f"no page target matches {target_url!r} (pages: {seen})")
    return pages[0]


class CdpSession:
    """One attached live page: discover, connect and act through ``DomDriver``."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 target_url: str | None = None, timeout: float = 10.0,
                 require_live: bool = True, env: Mapping[str, str] | None = None,
                 transport_factory: Callable[[dict], object] | None = None,
                 opener=None, poll_timeout: float = 2.0, poll_interval: float = 0.1,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.host = str(host)
        self.port = int(port)
        self.target_url = target_url
        self.timeout = float(timeout)
        self.require_live = bool(require_live)
        self.env = env
        self._opener = opener
        self._factory = transport_factory
        self.poll_timeout = float(poll_timeout)
        self.poll_interval = float(poll_interval)
        self._sleep, self._clock = sleep, clock
        self._transport = None
        self._driver: DomDriver | None = None
        self.info: dict[str, Any] = {}

    def _check_gate(self) -> None:
        if self.require_live and not live_enabled(self.env):
            raise CdpLiveError("gate", f"live CDP sessions require {LIVE_ENV}=1")

    def connect(self) -> "CdpSession":
        """Discover the endpoint, select a page and open the CDP transport."""
        self._check_gate()
        if self._transport is not None:
            self.close()
        version = read_version(self.host, self.port, self.timeout, self._opener)
        pages = list_pages(self.host, self.port, self.timeout, self._opener)
        target = pick_page(pages, self.target_url)
        try:
            if self._factory is not None:
                transport = self._factory(target)
            else:
                transport = CdpTransport(host=self.host, port=self.port,
                                         timeout=self.timeout)
                # Attach exactly the target selected above (no second discovery).
                transport.ws_url = target["ws_url"]
                transport.page_url = target["url"]
        except Exception as exc:
            raise CdpLiveError("connect", str(exc)) from exc
        self._transport = transport
        self._driver = DomDriver(transport)
        self.info = {"host": self.host, "port": self.port,
                     "browser": version["browser"], "protocol": version["protocol"],
                     "page_url": target["url"], "page_title": target["title"],
                     "targets": len(pages), "ws_url": target["ws_url"]}
        return self

    def _require_driver(self) -> DomDriver:
        if self._driver is None:
            raise CdpLiveError("connect", "session is not connected; call connect() first")
        return self._driver

    def snapshot(self) -> list[dict]:
        try:
            return self._require_driver().snapshot()
        except DomError as exc:
            raise CdpLiveError("snapshot", str(exc)) from exc

    def navigate(self, url: str) -> dict:
        """Navigate, require an acknowledged Page.navigate, then poll the page URL."""
        driver = self._require_driver()
        try:
            result = driver.navigate(url)
        except DomError as exc:
            raise CdpLiveError("navigate", str(exc)) from exc
        if not isinstance(result, dict) or not result.get("ok"):
            raise CdpLiveError("navigate", "navigation was not acknowledged")
        error_text = str(result.get("error_text") or result.get("errorText") or "")
        if error_text:
            raise CdpLiveError("navigate", error_text)
        evaluate = getattr(self._transport, "_evaluate", None)
        if not callable(evaluate):
            actual = str(result.get("url", "") or "")
            if not actual:
                raise CdpLiveError("navigate", "no URL readback available")
            self.info["page_url"] = actual
            return {"ok": True, "url": actual}
        deadline = self._clock() + self.poll_timeout
        wanted = _normalise(url)
        actual, last_error = "", ""
        while True:
            try:
                actual = str(evaluate("location.href", "navigate") or "")
                last_error = ""
            except Exception as exc:
                actual, last_error = "", f"{type(exc).__name__}: {exc}"
            if actual and _normalise(actual) == wanted:
                break
            if self._clock() >= deadline:
                detail = last_error or f"page is at {actual!r}"
                raise CdpLiveError(
                    "navigate", f"navigation did not settle on {url!r}: {detail}")
            self._sleep(self.poll_interval)
        self.info["page_url"] = actual
        return {"ok": True, "url": actual}

    def fill(self, ref: int, text: str) -> dict:
        try:
            return self._require_driver().fill(ref, text)
        except DomError as exc:
            raise CdpLiveError("fill", str(exc)) from exc

    def click(self, ref: int) -> dict:
        try:
            return self._require_driver().click(ref)
        except DomError as exc:
            raise CdpLiveError("click", str(exc)) from exc

    def press(self, key: str) -> dict:
        try:
            return self._require_driver().press(key)
        except DomError as exc:
            raise CdpLiveError("press", str(exc)) from exc

    def close(self) -> None:
        transport, self._transport = self._transport, None
        self._driver = None
        close = getattr(transport, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def __enter__(self) -> "CdpSession":
        return self.connect()

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False


def find_elements(elements: list[dict], name: str,
                  role: str | None = None) -> dict | None:
    """First element whose name matches exactly (case-insensitive), optionally by role."""
    wanted = name.strip().casefold()
    for element in elements:
        if str(element.get("name", "")).strip().casefold() != wanted:
            continue
        if role is not None and element.get("role") != role:
            continue
        return element
    return None
