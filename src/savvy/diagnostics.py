"""Read-only environment diagnostics for ``savvy doctor``.

Every check here is fast, side-effect free and safe to run on a user's
machine: nothing takes a screenshot, opens a microphone or touches the
network. Optional runtimes are probed with :func:`importlib.util.find_spec`,
so no heavy module (torch, transformers, ...) is ever imported.

CLI::

    python -m savvy.diagnostics [--json]

Exit code is 0 unless a *required* check (python, rust binary) is ``missing``.
Voice backends, drivers and cached models are optional: they may be
``missing``/``skip`` without failing the command.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import voice_local

#: Valid values for :attr:`Check.status`.
STATUSES = ("ok", "missing", "warn", "skip")

#: Checks whose ``missing`` status makes the CLI exit 1.
REQUIRED_CHECKS = frozenset({"python", "rust-binary"})

#: Repository root, derived from this file (``<repo>/src/savvy/diagnostics.py``).
REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Check:
    """One diagnostic result."""

    name: str
    status: str
    detail: str
    hint: str = ""


def check_python() -> Check:
    """Require Python 3.11 or newer."""
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info[:2] >= (3, 11):
        return Check("python", "ok", f"Python {version}")
    return Check("python", "missing", f"Python {version} is too old", "install Python 3.11 or newer")


def _default_rust_binary() -> Path:
    name = "savvy.exe" if os.name == "nt" else "savvy"
    return REPO_ROOT / "rust" / "target" / "release" / name


def check_rust_binary(path: str | None = None) -> Check:
    """Check the built Rust binary exists and its read-only ``doctor`` exits 0."""
    binary = Path(path) if path is not None else _default_rust_binary()
    if not binary.is_file():
        return Check(
            "rust-binary",
            "missing",
            f"not found at {binary}",
            "build it: cargo build --release (in rust/)",
        )
    try:
        completed = subprocess.run(
            [str(binary), "doctor"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Check("rust-binary", "warn", f"{binary.name} doctor timed out after 10 s")
    except OSError as exc:
        return Check("rust-binary", "warn", f"could not run {binary}: {exc}")
    if completed.returncode == 0:
        return Check("rust-binary", "ok", f"{binary.name} doctor exited 0")
    return Check(
        "rust-binary",
        "warn",
        f"{binary.name} doctor exited {completed.returncode}",
        "rebuild the Rust binary",
    )


#: (module name used by ``voice_local.available``, label, pip extra hint)
VOICE_BACKENDS = (
    ("faster_whisper", "faster-whisper", "pip install dirgha-savvy[voice-local]"),
    ("openwakeword", "openwakeword", "pip install dirgha-savvy[voice-local]"),
    ("transformers", "phonon", "pip install dirgha-savvy[voice-phonon]"),
    ("piper", "piper", "pip install piper-tts"),
)


def check_voice(
    available_fn: Callable[[], dict[str, bool]] = voice_local.available,
) -> list[Check]:
    """One check per optional voice backend, from an injectable availability map."""
    try:
        report = dict(available_fn())
    except Exception as exc:  # a broken optional install must not break doctor
        return [
            Check(f"voice:{label}", "warn", f"availability probe failed: {exc!r}")
            for _, label, _ in VOICE_BACKENDS
        ]
    checks = []
    for module, label, hint in VOICE_BACKENDS:
        if report.get(module, False):
            checks.append(Check(f"voice:{label}", "ok", f"{module} importable"))
        else:
            checks.append(Check(f"voice:{label}", "missing", f"{module} not importable", hint))
    return checks


def _probe_uia() -> Check:
    if sys.platform == "win32":
        return Check("driver:uia", "ok", "Windows UI Automation available")
    return Check(
        "driver:uia",
        "warn",
        f"UI Automation is Windows-only (on {sys.platform})",
        "run Savvy on Windows for UIA capture",
    )


def _probe_browser() -> Check:
    if importlib.util.find_spec("playwright") is not None:
        return Check("driver:browser", "ok", "playwright importable")
    return Check("driver:browser", "missing", "playwright not installed", "pip install playwright")


def _probe_wda() -> Check:
    endpoint = os.environ.get("SAVVY_WDA_URL") or os.environ.get("WDA_SERVER_URL")
    if endpoint:
        return Check("driver:wda", "ok", f"WDA endpoint configured ({endpoint})")
    return Check(
        "driver:wda",
        "skip",
        "no WDA endpoint configured",
        "set SAVVY_WDA_URL to a WebDriverAgent server (no network is used here)",
    )


def _probe_screen() -> Check:
    if sys.platform == "win32":
        return Check("driver:screen", "ok", "Windows screen capture backend")
    return Check(
        "driver:screen",
        "warn",
        f"screen capture is Windows-only (on {sys.platform})",
        "run Savvy on Windows for screen capture",
    )


def _default_probes() -> dict[str, Callable[[], Check]]:
    # Fresh dict per call so callers can never mutate shared state.
    return {"uia": _probe_uia, "browser": _probe_browser, "wda": _probe_wda, "screen": _probe_screen}


def check_drivers(probe: dict[str, Callable[[], Check]] | None = None) -> list[Check]:
    """Capability checks for each driver: never captures, clicks or opens a device."""
    probes = _default_probes() if probe is None else dict(probe)
    checks = []
    for name, probe_fn in probes.items():
        try:
            check = probe_fn()
        except Exception as exc:
            checks.append(Check(name, "warn", f"probe failed: {exc!r}"))
            continue
        if isinstance(check, Check):
            checks.append(check)
        else:
            checks.append(
                Check(name, "warn", f"probe returned {type(check).__name__}, expected Check")
            )
    return checks


#: (check name, directory-name fragments, pip extra hint)
MODEL_TARGETS = (
    ("model:phonon-31m-en", ("models--gradium--phonon-31m-en",), "pip install dirgha-savvy[voice-phonon]"),
    ("model:faster-whisper", ("faster-whisper",), "pip install dirgha-savvy[voice-local]"),
    ("model:openwakeword", ("openwakeword",), "pip install dirgha-savvy[voice-local]"),
)


def _hf_cache_dir(cache_dir: str | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        return Path(hf_home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def check_models(cache_dir: str | None = None) -> list[Check]:
    """Report which optional models are cached; a miss is ``skip``, never an error."""
    root = _hf_cache_dir(cache_dir)
    if root.is_dir():
        try:
            children = sorted(child.name for child in root.iterdir() if child.is_dir())
        except OSError:
            children = []
    else:
        children = []
    checks = []
    for name, fragments, extra in MODEL_TARGETS:
        matches = [
            child
            for child in children
            if any(fragment.lower() in child.lower() for fragment in fragments)
        ]
        if not root.is_dir():
            checks.append(
                Check(name, "skip", f"HF cache not found at {root}", f"models download on demand; {extra}")
            )
        elif matches:
            checks.append(Check(name, "ok", f"cached: {', '.join(matches)}"))
        else:
            checks.append(Check(name, "skip", "not cached", f"models download on demand; {extra}"))
    return checks


def run_all(json_out: bool = False) -> dict:
    """Run every check and return a JSON-ready result.

    ``json_out`` is accepted for CLI symmetry; rendering is done by
    :func:`main`, the returned mapping is identical either way.
    """
    checks = [check_python(), check_rust_binary()]
    checks += check_voice()
    checks += check_drivers()
    checks += check_models()
    summary = {status: 0 for status in STATUSES}
    for check in checks:
        summary[check.status] += 1
    return {
        "checks": [asdict(check) for check in checks],
        "summary": summary,
        "platform": sys.platform,
        "python": platform.python_version(),
    }


def _exit_code(result: dict) -> int:
    """0 unless a required check (python, rust binary) is ``missing``."""
    for check in result.get("checks", []):
        if check.get("name") in REQUIRED_CHECKS and check.get("status") == "missing":
            return 1
    return 0


def _format_table(result: dict) -> str:
    rows = [("NAME", "STATUS", "DETAIL")]
    rows += [(check["name"], check["status"], check["detail"]) for check in result["checks"]]
    widths = [max(len(row[column]) for row in rows) for column in range(3)]
    lines = [
        "  ".join(cell.ljust(widths[column]) for column, cell in enumerate(row)).rstrip()
        for row in rows
    ]
    lines.append("")
    lines.append(f"platform={result['platform']} python={result['python']}")
    summary = result["summary"]
    lines.append("summary: " + " ".join(f"{status}={summary[status]}" for status in STATUSES))
    lines += [f"hint ({check['name']}): {check['hint']}" for check in result["checks"] if check["hint"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m savvy.diagnostics",
        description="Read-only Savvy environment diagnostics (never captures).",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    result = run_all(json_out=args.json)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_table(result))
    return _exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
