"""Optional blood-browser backend launcher, standard library only.

blood-browser (https://github.com/context-dot-dev/blood-browser) is an optional
third-party CDP server. It is never the default: Chromium/Playwright stays the
default backend, and nothing here runs unless the caller asks for it.
``launch_blood_browser()`` starts ``blood-browser serve --cdp --port <port>``,
waits (bounded) for ``/json/version``, then creates a page target with
``PUT /json/new?url=about:blank`` because ``/json/list`` is empty until a target
exists. The returned ``BloodBrowserProcess`` exposes ``.port`` for the unchanged
``CdpTransport(port=proc.port)``.

Verified live on 26 Dec 2026 against blood-browser 0.1.1 (Linux x86-64, sha256
6cd83be6e387386ed6bb9106ce8cf79604e10cb27baed76771a5b1b610de897b): navigate,
snapshot, fill, click, a11y_snapshot and screenshot all worked over
``CdpTransport`` + ``DomDriver``.

Caveats: Linux x86-64/arm64 and macOS arm64 only (no Windows); Linux needs AVX2
and glibc >= 2.28; no security audit; heavy pages may time out; the CLI can exit
0 with empty output, which callers must treat as failure.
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
    names = []
    override = os.environ.get("SAVVY_BLOOD_BROWSER", "").strip()
    if override:
        names.append(override)
    names.append("blood-browser")
    for name in names:
        if os.path.sep in name or (os.path.altsep and os.path.altsep in name):
            if os.path.isfile(name) and os.access(name, os.X_OK):
                return name
            continue
        found = shutil.which(name)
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
    ``PUT /json/new?url=about:blank``. On timeout or failure the child is
    stopped before ``CdpError("launch", ...)`` is raised.
    """
    timeout = float(timeout)
    if timeout <= 0:
        raise CdpError("launch", "timeout must be positive")
    binary = binary or find_blood_browser()
    if not binary:
        raise CdpError(
            "launch",
            "no blood-browser binary found; "
            "set SAVVY_BLOOD_BROWSER or install blood-browser",
        )
    if port == 0:
        port = _free_port()
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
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
        _stop_process(process)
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

    try:
        _create_page_target(port)
    except Exception as exc:
        _stop_process(process)
        if isinstance(exc, CdpError):
            raise
        raise CdpError(
            "launch", f"failed to create a page target on port {port}: {exc}"
        ) from exc

    return BloodBrowserProcess(process, port, binary)
