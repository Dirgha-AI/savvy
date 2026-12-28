#!/usr/bin/env python3
"""Offline license/linkage scan for Savvy.

Stdlib only. Enforces:
- Python core stays stdlib-only: no runtime dependencies in pyproject.toml,
  no unapproved third-party imports, no banned GPL/AGPL modules or platform
  libraries bundled/imported by core.
- No forbidden strong-copyleft license markers in source headers.
- Adapter backend license metadata in ``savvy.a11y.ADAPTER_BACKENDS`` is
  present, documented, not bundled, and weak-copyleft backends are allowed
  only as explicit external process/D-Bus boundaries.
- Rust core stays zero-dependency and its package license is not forbidden.

Usage:
    python scripts/license_scan.py --root .
    python scripts/license_scan.py --root . --json
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REQUIRED_ADAPTERS = ("atspi", "uia", "ax", "accesskit")

# Strong copyleft / source-available tokens that are never allowed. The
# negative lookbehind keeps LGPL-2.1 (an explicit external boundary) distinct
# from GPL-2.0/GPL-3.0 while still matching bare GPL-* tokens.
FORBIDDEN_LICENSE_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])AGPL-\d", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])GPL-\d", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])SSPL-\d", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])BSL-\d", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])Elastic-\d", re.IGNORECASE),
)
FORBIDDEN_TEXT_MARKERS = (
    "GNU General Public License",
    "GNU Affero General Public License",
    "Server Side Public License",
    "Business Source License",
)

PERMISSIVE_LICENSES = {
    "mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "mpl-2.0", "hpnd",
}
OS_API_LICENSES = {"proprietary-os-api", "os-api"}
WEAK_COPYLEFT_LICENSES = {
    "lgpl-2.1-only", "lgpl-2.1-or-later", "lgpl-3.0-only", "lgpl-3.0-or-later",
}
ALLOWED_WEAK_LINKAGES = {"external-dbus-boundary", "external-process-boundary"}

# Optional runtime modules imported lazily by existing voice/UI plugs and the
# desktop/browser executors. Weak-copyleft entries (LGPL) are permitted only at
# an explicit external D-Bus/process boundary, matching ``a11y.ADAPTER_BACKENDS``.
OPTIONAL_MODULE_LICENSES: dict[str, str] = {
    "faster_whisper": "MIT",
    "openwakeword": "Apache-2.0",
    "piper": "MIT",
    "numpy": "BSD-3-Clause",
    "transformers": "Apache-2.0",
    "sherpa_onnx": "Apache-2.0",
    "sounddevice": "MIT",
    "playwright": "Apache-2.0",
    # Folded TwinSight package (packages/savvy-twinsight, same repository,
    # Apache-2.0); imported lazily by `savvy evaluate-pair` when installed.
    "twinsight": "Apache-2.0",
    "livekit": "Apache-2.0",
    "pipecat": "BSD-2-Clause",
    "pytest": "MIT",
    # Optional image ops for adaptive zoom crops/markers (lazy import; HPND).
    "PIL": "HPND",
    # Desktop executor optional backends (lazy, honest-unavailable probes).
    "cryptography": "Apache-2.0",
    "pywinauto": "BSD-3-Clause",
    "pyautogui": "BSD-3-Clause",
    "ApplicationServices": "Proprietary-OS-API",
    "Quartz": "Proprietary-OS-API",
    "pyatspi": "LGPL-2.1-only",
    "gi": "LGPL-2.1-only",
}

# Known optional dependency distributions (normalized lowercase hyphenated).
KNOWN_OPTIONAL_PACKAGES: dict[str, str] = {
    "faster-whisper": "MIT",
    "openwakeword": "Apache-2.0",
    "sherpa-onnx": "Apache-2.0",
    "sounddevice": "MIT",
    "livekit-agents": "Apache-2.0",
    "pipecat-ai": "BSD-2-Clause",
    "playwright": "Apache-2.0",
    "pytest": "MIT",
    "cryptography": "Apache-2.0",
}

BANNED_MODULES = frozenset({
    "pyatom", "atomac", "dbus", "semgrep", "trufflehog",
    "piper1_gpl", "codeql",
})
BANNED_PACKAGES = frozenset({
    "piper1-gpl", "pyatom", "atomac", "trufflehog", "semgrep",
})


def classify_license(spdx: str) -> str:
    """Return forbidden | weak-copyleft | permissive | os-api | unknown."""
    text = str(spdx or "").strip()
    lower = text.casefold()
    if not text:
        return "unknown"
    if any(pattern.search(text) for pattern in FORBIDDEN_LICENSE_PATTERNS):
        return "forbidden"
    if lower in WEAK_COPYLEFT_LICENSES or lower.startswith("lgpl-"):
        return "weak-copyleft"
    if lower in PERMISSIVE_LICENSES:
        return "permissive"
    if lower in OS_API_LICENSES:
        return "os-api"
    return "unknown"


def validate_backend_metadata(adapters: object, *,
                              required: tuple[str, ...] = ()) -> list[str]:
    """Validate documented adapter backend license metadata; return violations."""
    violations: list[str] = []
    if not isinstance(adapters, dict) or not adapters:
        return ["ADAPTER_BACKENDS metadata is missing or empty"]
    for name in required:
        if name not in adapters:
            violations.append(f"ADAPTER_BACKENDS missing required adapter {name!r}")
    for name in sorted(adapters):
        entry = adapters[name]
        if not isinstance(entry, dict):
            violations.append(f"ADAPTER_BACKENDS[{name!r}] must be an object")
            continue
        for field in ("backend", "spdx", "linkage"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                violations.append(f"ADAPTER_BACKENDS[{name!r}] missing {field!r}")
        if entry.get("bundled") is not False:
            violations.append(
                f"ADAPTER_BACKENDS[{name!r}] must set bundled=False (documented, not bundled)"
            )
        imports = entry.get("python_imports", ())
        if imports not in ((), [], None):
            violations.append(
                f"ADAPTER_BACKENDS[{name!r}] must not declare bundled/imported backend libs: {imports!r}"
            )
        spdx = str(entry.get("spdx", ""))
        kind = classify_license(spdx)
        if kind == "forbidden":
            violations.append(
                f"ADAPTER_BACKENDS[{name!r}] uses forbidden strong-copyleft license {spdx!r}"
            )
        elif kind == "weak-copyleft":
            linkage = str(entry.get("linkage", ""))
            if linkage not in ALLOWED_WEAK_LINKAGES:
                violations.append(
                    f"ADAPTER_BACKENDS[{name!r}] weak-copyleft {spdx!r} requires an "
                    f"explicit external boundary linkage, got {linkage!r}"
                )
        elif kind == "unknown":
            violations.append(
                f"ADAPTER_BACKENDS[{name!r}] has unknown/unclassified license {spdx!r}"
            )
    return violations


def _package_name(spec: str) -> str:
    head = str(spec).split(";")[0].split("[")[0].strip()
    name = re.split(r"[<>=!~]", head, maxsplit=1)[0].strip()
    return name.casefold().replace("_", "-")


def _extract_adapter_metadata(root: Path) -> object:
    path = root / "src" / "savvy" / "a11y.py"
    if not path.is_file():
        return None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "ADAPTER_BACKENDS":
                if value is None:
                    return None
                try:
                    return ast.literal_eval(value)
                except (ValueError, SyntaxError):
                    return None
    return None


def _scan_manifest(root: Path, violations: list[str], warnings: list[str]) -> None:
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            violations.append(f"pyproject.toml unreadable: {exc}")
            data = {}
        project = data.get("project", {}) if isinstance(data, dict) else {}
        if isinstance(project, dict):
            license_value = project.get("license", "")
            if isinstance(license_value, str):
                if classify_license(license_value) == "forbidden":
                    violations.append(f"pyproject.toml project license is forbidden: {license_value!r}")
            deps = project.get("dependencies") or []
            if deps:
                violations.append(
                    "pyproject.toml runtime dependencies must be empty (stdlib-only core): "
                    + ", ".join(str(dep) for dep in deps)
                )
            optional = project.get("optional-dependencies") or {}
            if isinstance(optional, dict):
                for extra, specs in sorted(optional.items()):
                    for spec in specs or ():
                        name = _package_name(spec)
                        if name in BANNED_PACKAGES:
                            violations.append(
                                f"pyproject.toml extra {extra!r} uses banned package {name!r}"
                            )
                            continue
                        license_hint = KNOWN_OPTIONAL_PACKAGES.get(name)
                        if license_hint is None:
                            warnings.append(
                                f"pyproject.toml extra {extra!r} package {name!r} "
                                "is not in the license scan table"
                            )
                        elif classify_license(license_hint) == "forbidden":
                            violations.append(
                                f"pyproject.toml extra {extra!r} package {name!r} "
                                f"has forbidden license {license_hint!r}"
                            )

    cargo = root / "rust" / "Cargo.toml"
    if cargo.is_file():
        try:
            data = tomllib.loads(cargo.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            violations.append(f"rust/Cargo.toml unreadable: {exc}")
            data = {}
        package = data.get("package", {}) if isinstance(data, dict) else {}
        if isinstance(package, dict):
            license_value = str(package.get("license", ""))
            if classify_license(license_value) == "forbidden":
                violations.append(f"rust/Cargo.toml package license is forbidden: {license_value!r}")
        deps = data.get("dependencies", {}) if isinstance(data, dict) else {}
        if isinstance(deps, dict) and deps:
            violations.append(
                "rust/Cargo.toml runtime dependencies must be empty (zero-dependency core): "
                + ", ".join(sorted(deps))
            )


def _import_roots(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name.split(".")[0], node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.module.split(".")[0], node.lineno))
        elif isinstance(node, ast.Call):
            func = node.func
            is_import_module = (
                isinstance(func, ast.Attribute) and func.attr == "import_module"
            ) or (
                isinstance(func, ast.Name) and func.id == "import_module"
            )
            if is_import_module and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.append((first.value.split(".")[0], node.lineno))
    return found


def _scan_imports(root: Path, violations: list[str], stats: dict) -> None:
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    own = {"savvy"}
    for module, spdx in sorted(OPTIONAL_MODULE_LICENSES.items()):
        if classify_license(spdx) == "forbidden":
            violations.append(f"scan allowlist has forbidden license for {module!r}: {spdx!r}")
    src = root / "src" / "savvy"
    if not src.is_dir():
        violations.append(f"source directory missing: {src}")
        return
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        stats["files_scanned"] += 1
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as exc:
            violations.append(f"{rel}: could not parse for import scan: {exc}")
            continue
        for module, lineno in _import_roots(tree):
            stats["imports_scanned"] += 1
            if module in BANNED_MODULES:
                violations.append(
                    f"{rel}:{lineno}: banned import {module!r} "
                    "(GPL/AGPL or unbundled platform library)"
                )
            elif module in stdlib or module in own:
                continue
            elif module in OPTIONAL_MODULE_LICENSES:
                spdx = OPTIONAL_MODULE_LICENSES[module]
                if classify_license(spdx) == "forbidden":
                    violations.append(
                        f"{rel}:{lineno}: optional import {module!r} has forbidden license {spdx!r}"
                    )
            else:
                violations.append(
                    f"{rel}:{lineno}: unapproved third-party import {module!r} "
                    "(add to optional allowlist only after license review)"
                )


def _scan_headers(root: Path, violations: list[str], stats: dict) -> None:
    candidates: list[Path] = []
    for base in (root / "src", root / "rust" / "src"):
        if base.is_dir():
            candidates.extend(sorted(base.rglob("*.py")))
            candidates.extend(sorted(base.rglob("*.rs")))
    for path in candidates:
        rel = path.relative_to(root).as_posix()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            violations.append(f"{rel}: unreadable during license scan: {exc}")
            continue
        stats["files_scanned"] += 1
        for index, line in enumerate(lines, start=1):
            if "SPDX-License-Identifier:" in line:
                if any(pattern.search(line) for pattern in FORBIDDEN_LICENSE_PATTERNS):
                    violations.append(f"{rel}:{index}: forbidden SPDX license marker")
            if index <= 12:
                if any(marker.casefold() in line.casefold()
                       for marker in FORBIDDEN_TEXT_MARKERS):
                    violations.append(f"{rel}:{index}: forbidden license text marker")
                if any(pattern.search(line) for pattern in FORBIDDEN_LICENSE_PATTERNS):
                    violations.append(f"{rel}:{index}: forbidden license identifier in header")


@dataclass(frozen=True)
class ScanResult:
    root: str
    files_scanned: int
    imports_scanned: int
    adapters: tuple[str, ...]
    violations: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "clean": self.clean,
            "files_scanned": self.files_scanned,
            "imports_scanned": self.imports_scanned,
            "adapters": list(self.adapters),
            "violations": list(self.violations),
            "warnings": list(self.warnings),
        }


def scan_repository(root: str | Path, *,
                    adapter_backends: dict | None = None) -> ScanResult:
    """Scan one repository root and return a deterministic result."""
    base = Path(root).resolve()
    violations: list[str] = []
    warnings: list[str] = []
    stats = {"files_scanned": 0, "imports_scanned": 0}

    _scan_manifest(base, violations, warnings)
    _scan_imports(base, violations, stats)
    _scan_headers(base, violations, stats)

    metadata = adapter_backends
    if metadata is None:
        metadata = _extract_adapter_metadata(base)
    violations.extend(validate_backend_metadata(metadata, required=REQUIRED_ADAPTERS))
    adapters = tuple(sorted(metadata)) if isinstance(metadata, dict) else ()

    return ScanResult(
        root=str(base),
        files_scanned=stats["files_scanned"],
        imports_scanned=stats["imports_scanned"],
        adapters=adapters,
        violations=tuple(violations),
        warnings=tuple(warnings),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline license/linkage scan for Savvy")
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)
    result = scan_repository(args.root)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    elif result.clean:
        print(
            f"license scan clean: {result.files_scanned} files, "
            f"{result.imports_scanned} imports, adapters={','.join(result.adapters)}"
        )
        for warning in result.warnings:
            print(f"  warning: {warning}")
    else:
        print(f"license scan FAILED ({len(result.violations)} violation(s)):", file=sys.stderr)
        for violation in result.violations:
            print(f"  - {violation}", file=sys.stderr)
    return 0 if result.clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
