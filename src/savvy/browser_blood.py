"""Optional blood-browser backend launcher, standard library only.

blood-browser (https://github.com/context-dot-dev/blood-browser) is an optional
third-party CDP server. It is never the default: Chromium/Playwright stays the
default backend, and nothing here runs unless the caller asks for it.
``launch_blood_browser()`` starts ``blood-browser serve --cdp --port <port>``,
waits (bounded) for ``/json/version``, then creates a page target with
``PUT /json/new?url=about:blank`` because ``/json/list`` is empty until a target
exists. The returned ``BloodBrowserProcess`` exposes ``.port`` for the unchanged
``CdpTransport(port=proc.port)``.

Verified live on 26 Dec 2026 against blood-browser 0.1.1 (Linux x86-64): sha256
of the decompressed binary is
6cd83be6e387386ed6bb9106ce8cf79604e10cb27baed76771a5b1b610de897b (release asset
blood-browser-linux-x64.gz is
0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03). Navigate,
snapshot, fill, click, a11y_snapshot and screenshot all worked over
``CdpTransport`` + ``DomDriver``.

Caveats (0.1.1): Linux x86-64/arm64 and macOS 15+ arm64 only; 0.1.1 has no
Windows build (upstream 0.1.2/0.1.3 add an experimental Windows x64 build Savvy
has not verified). Linux x86-64 needs AVX2 and glibc >= 2.28; Linux arm64 needs
Armv8.2 dot-product. No security audit; heavy pages may time out. Direct CLI use
can exit 0 with empty output, which callers must treat as failure; the launcher
reads only the CDP HTTP endpoints.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

from .browser_cdp import CdpError, _devtools_ready, _free_port, _stop_process

__all__ = [
    "BloodBrowserProcess",
    "find_blood_browser",
    "launch_blood_browser",
]

_COMMON_PATHS = (
    "~/.local/bin/blood-browser",
    "/usr/local/bin/blood-browser",
    "/usr/bin/blood-browser",
    "/opt/homebrew/bin/blood-browser",
)


def find_blood_browser() -> str | None:
    """Locate a blood-browser binary (env override first, then PATH)."""
    override = os.environ.get("SAVVY_BLOOD_BROWSER", "").strip()
    if override:
        if os.path.sep in override or (os.path.altsep and os.path.altsep in override):
            if os.path.isfile(override) and os.access(override, os.X_OK):
                return override
            return None
        return shutil.which(override)
    found = shutil.which("blood-browser")
    if found:
        return found
    for path in _COMMON_PATHS:
        path = os.path.expanduser(path)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _create_page_target(port: int, timeout: float = 2.0) -> None:
    """Create a page target; ``/json/list`` stays empty until one exists."""
    url = f"http://127.0.0.1:{port}/json/new?url=about:blank"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="PUT")
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        raise CdpError(
            "launch", f"page target creation on port {port} returned HTTP {exc.code}"
        ) from exc
    except Exception as exc:
        raise CdpError(
            "launch", f"failed to create a page target on port {port}: {exc}"
        ) from exc
    if not 200 <= status < 300:
        raise CdpError(
            "launch", f"page target creation on port {port} returned HTTP {status}"
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise CdpError(
            "launch", f"page target creation on port {port} returned invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or not payload.get("webSocketDebuggerUrl"):
        raise CdpError(
            "launch", f"page target creation on port {port} returned no page target"
        )


class BloodBrowserProcess:
    """A launched blood-browser CDP server process."""

    def __init__(self, process: Any, port: int, binary: str) -> None:
        self.process = process
        self.port = int(port)
        self.binary = binary
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _stop_process(self.process)

    def __enter__(self) -> "BloodBrowserProcess":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def launch_blood_browser(binary: str | None = None, port: int = 0,
                         timeout: float = 10.0, popen: Any = None,
                         probe: Any = None, sleep: Any = time.sleep,
                         monotonic: Any = time.monotonic) -> BloodBrowserProcess:
    """Start blood-browser's CDP server, bounded wait and page target.

    Starts ``blood-browser serve --cdp --port <port>``, waits up to ``timeout``
    seconds for ``/json/version``, then creates a page target with
    ``PUT /json/new?url=about:blank`` using the remaining budget (clamped to
    0.5-2 s). On timeout, failure or interruption the child is stopped before
    ``CdpError("launch", ...)`` (or the interrupting exception) propagates.
    """
    timeout = float(timeout)
    if timeout <= 0:
        raise CdpError("launch", "timeout must be positive")
    if binary is None:
        binary = find_blood_browser()
        if not binary:
            override = os.environ.get("SAVVY_BLOOD_BROWSER", "").strip()
            if override:
                raise CdpError(
                    "launch",
                    f"SAVVY_BLOOD_BROWSER is set to {override!r} but no "
                    "executable blood-browser was found there",
                )
    if not binary:
        raise CdpError(
            "launch",
            "no blood-browser binary found; "
            "set SAVVY_BLOOD_BROWSER or install blood-browser",
        )
    if isinstance(port, bool) or not isinstance(port, int):
        raise CdpError("launch", f"port must be 1..65535, got {port!r}")
    if port == 0:
        port = _free_port()
    if not 1 <= port <= 65535:
        raise CdpError("launch", f"port must be 1..65535, got {port!r}")

    args = [binary, "serve", "--cdp", "--port", str(port)]
    runner = popen if popen is not None else subprocess.Popen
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
        raise CdpError("launch", f"failed to start {binary}: {exc}") from exc

    try:
        ready = probe if probe is not None else _devtools_ready
        deadline = monotonic() + timeout
        exposed = False
        while True:
            try:
                if process.poll() is not None:
                    break
            except Exception:
                pass
            try:
                if ready(port):
                    exposed = True
                    break
            except Exception:
                pass
            if monotonic() >= deadline:
                break
            sleep(min(0.1, max(0.0, deadline - monotonic())))

        if not exposed:
            code = None
            try:
                code = process.poll()
            except Exception:
                pass
            if code is not None:
                raise CdpError(
                    "launch",
                    f"blood-browser exited with code {code} before exposing CDP "
                    f"on port {port}",
                )
            raise CdpError(
                "launch",
                f"blood-browser did not expose CDP on port {port} within {timeout:g}s",
            )

        remaining = deadline - monotonic()
        _create_page_target(port, timeout=max(0.5, min(2.0, remaining)))
    except BaseException:
        _stop_process(process)
        raise

    return BloodBrowserProcess(process, port, binary)
