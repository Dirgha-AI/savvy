#!/usr/bin/env python3
"""Offline licence inventory, SBOM and NOTICE audit for Savvy.

Stdlib only. Reads declared dependencies from ``pyproject.toml``,
``requirements*.txt`` files, Python lockfiles (``uv.lock``, ``poetry.lock``,
``Pipfile.lock``), ``rust/Cargo.toml`` and ``rust/Cargo.lock``, resolves each
package to an SPDX licence from a small table plus ``[tool.license-audit]``
overrides, and fails closed when a dependency:

- has no recorded licence metadata,
- is linked under a strong-copyleft / source-available licence
  (AGPL, GPL, SSPL, BSL, Elastic), or
- is weak copyleft (LGPL) without a declared external process/D-Bus boundary.

The same inventory also produces a deterministic CycloneDX 1.5 SBOM,
third-party attribution text for NOTICE/CREDITS, and a machine-checkable
JSON audit report. No network access and no package installation are needed.

Policy overrides live in ``pyproject.toml``::

    [tool.license-audit.overrides]
    some-package = "MIT"

    [tool.license-audit.weak-copyleft-boundaries]
    at-spi2-core = "external-dbus-boundary"

Approved boundaries: ``external-process-boundary``,
``external-dbus-boundary``, ``external-binary-boundary``.

Usage:
    python scripts/license_audit.py --root .
    python scripts/license_audit.py --root . --report dist/license-audit.json \\
        --sbom dist/licenses.cdx.json --notice NOTICE --credits CREDITS.md

Exit codes: 0 clean, 1 policy violations, 2 unreadable/invalid input.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

AUDIT_TOOL = "savvy-license-audit"
AUDIT_VERSION = "1.0.0"

# Distribution name -> public product name used in NOTICE/CREDITS.
PRODUCT_NAMES = {"dirgha-savvy": "Savvy"}

# Strong copyleft / source-available tokens that are never allowed. The
# negative lookbehind keeps LGPL-2.1 (a weak-copyleft boundary) distinct from
# GPL-2.0/GPL-3.0 while still matching bare GPL-* tokens.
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
    "mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "mpl-2.0",
    "0bsd", "unlicense", "cc0-1.0",
}
OS_API_LICENSES = {"proprietary-os-api", "os-api"}
WEAK_COPYLEFT_LICENSES = {
    "lgpl-2.1-only", "lgpl-2.1-or-later", "lgpl-3.0-only", "lgpl-3.0-or-later",
}
ALLOWED_BOUNDARIES = {
    "external-process-boundary", "external-dbus-boundary", "external-binary-boundary",
}

# Declared package -> SPDX licence. Anything not listed (and not overridden in
# pyproject.toml) is reported as missing metadata so the gate fails closed.
DEFAULT_LICENSE_TABLE: dict[str, str] = {
    "faster-whisper": "MIT",
    "openwakeword": "Apache-2.0",
    "sherpa-onnx": "Apache-2.0",
    "sounddevice": "MIT",
    "livekit-agents": "Apache-2.0",
    "pipecat-ai": "BSD-2-Clause",
    "playwright": "Apache-2.0",
    "cryptography": "Apache-2.0",
    "pytest": "MIT",
}

ATTRIBUTION_TEXT = {
    "MIT": "Licensed under the MIT License.",
    "Apache-2.0": "Licensed under the Apache License, Version 2.0.",
    "BSD-2-Clause": "Licensed under the BSD 2-Clause License.",
    "BSD-3-Clause": "Licensed under the BSD 3-Clause License.",
    "ISC": "Licensed under the ISC License.",
    "MPL-2.0": "Licensed under the Mozilla Public License, v. 2.0.",
}

_UPSTREAM_NOTE = (
    "See the upstream distribution for the full licence text and copyright notice."
)


def normalize_name(name: str) -> str:
    """Normalize a package name the way Python packaging does (PEP 503)."""
    return re.sub(r"[-_.]+", "-", str(name or "")).strip().casefold()


def classify_license(spdx: str) -> str:
    """Return forbidden | weak-copyleft | permissive | os-api | unknown."""
    text = str(spdx or "").strip()
    if not text:
        return "unknown"
    lower = text.casefold()
    if any(pattern.search(text) for pattern in FORBIDDEN_LICENSE_PATTERNS):
        return "forbidden"
    if any(marker.casefold() in lower for marker in FORBIDDEN_TEXT_MARKERS):
        return "forbidden"
    if lower in WEAK_COPYLEFT_LICENSES or lower.startswith("lgpl-"):
        return "weak-copyleft"
    if lower in PERMISSIVE_LICENSES:
        return "permissive"
    if lower in OS_API_LICENSES:
        return "os-api"
    return "unknown"


@dataclass(frozen=True, order=True)
class Dependency:
    """One declared dependency after name/licence resolution."""

    name: str
    version: str
    spec: str
    scope: str
    origin: str
    spdx: str
    linkage: str = "in-process"

    @property
    def classification(self) -> str:
        return classify_license(self.spdx)


@dataclass(frozen=True)
class AuditResult:
    project_name: str
    project_version: str
    project_license: str
    dependencies: tuple[Dependency, ...]
    violations: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.violations

    def summary(self) -> dict:
        by_classification: dict[str, int] = {}
        by_scope: dict[str, int] = {}
        copyleft_linked = 0
        for dep in self.dependencies:
            kind = dep.classification
            by_classification[kind] = by_classification.get(kind, 0) + 1
            by_scope[dep.scope] = by_scope.get(dep.scope, 0) + 1
            if kind == "forbidden" or (
                kind == "weak-copyleft" and dep.linkage not in ALLOWED_BOUNDARIES
            ):
                copyleft_linked += 1
        return {
            "clean": self.clean,
            "dependencies": len(self.dependencies),
            "byClassification": dict(sorted(by_classification.items())),
            "byScope": dict(sorted(by_scope.items())),
            "copyleftLinked": copyleft_linked,
            "violations": len(self.violations),
            "warnings": len(self.warnings),
        }

    def to_dict(self) -> dict:
        return {
            "schemaVersion": 1,
            "tool": AUDIT_TOOL,
            "project": {
                "name": self.project_name,
                "version": self.project_version,
                "license": self.project_license or None,
            },
            "summary": self.summary(),
            "dependencies": [
                {
                    "name": dep.name,
                    "version": dep.version or None,
                    "spec": dep.spec,
                    "scope": dep.scope,
                    "origin": dep.origin,
                    "license": dep.spdx or None,
                    "classification": dep.classification,
                    "linkage": dep.linkage,
                }
                for dep in self.dependencies
            ],
            "violations": list(self.violations),
            "warnings": list(self.warnings),
        }


def _read_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _parse_requirement(spec: str) -> tuple[str, str, str]:
    """Return (normalized name, exact version or '', raw spec) for a PEP 508 spec."""
    text = str(spec).strip()
    head = text.split(";")[0].strip()
    match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", head)
    name = normalize_name(match.group(1)) if match else ""
    version = ""
    exact = re.search(r"(?:===|==)\s*([^,\s;]+)", head)
    if exact:
        version = exact.group(1).strip()
    return name, version, text


def _detect_license_text(text: str) -> str:
    upper = text.upper()
    if "APACHE LICENSE" in upper:
        return "Apache-2.0"
    if "GNU AFFERO GENERAL PUBLIC LICENSE" in upper:
        return "AGPL-3.0-only"
    if "GNU LESSER GENERAL PUBLIC LICENSE" in upper:
        return "LGPL-2.1-only"
    if "GNU GENERAL PUBLIC LICENSE" in upper:
        return "GPL-3.0-only"
    if "MOZILLA PUBLIC LICENSE" in upper:
        return "MPL-2.0"
    if "MIT LICENSE" in upper or "PERMISSION IS HEREBY GRANTED" in upper:
        return "MIT"
    if "BSD 3-CLAUSE" in upper or "REDISTRIBUTION AND USE IN SOURCE AND BINARY FORMS" in upper:
        return "BSD-3-Clause"
    return "LicenseRef-custom"


def _project_license(project: dict, root: Path) -> str:
    value = project.get("license")
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        filename = value.get("file")
        if isinstance(filename, str) and filename:
            path = root / filename
            try:
                head = path.read_text(encoding="utf-8", errors="replace")[:4000]
            except OSError:
                return ""
            return _detect_license_text(head)
    return ""


def _pyproject_entries(data: dict) -> list[tuple[str, str, str, str, str]]:
    project = data.get("project") or {}
    entries: list[tuple[str, str, str, str, str]] = []
    for spec in project.get("dependencies") or ():
        name, version, text = _parse_requirement(spec)
        if name:
            entries.append((name, version, text, "runtime", "pyproject.toml"))
    optional = project.get("optional-dependencies") or {}
    if isinstance(optional, dict):
        for extra, specs in sorted(optional.items()):
            for spec in specs or ():
                name, version, text = _parse_requirement(spec)
                if name:
                    entries.append((name, version, text, f"optional:{extra}", "pyproject.toml"))
    return entries


def _requirement_scope(path: Path) -> str:
    stem = path.stem
    if stem == "requirements":
        return "runtime"
    suffix = stem.removeprefix("requirements").lstrip("-_")
    return f"requirements:{suffix}" if suffix else "runtime"


def _requirements_entries(root: Path) -> list[tuple[str, str, str, str, str]]:
    files = sorted(root.glob("requirements*.txt"))
    req_dir = root / "requirements"
    if req_dir.is_dir():
        files.extend(sorted(req_dir.glob("*.txt")))
    entries: list[tuple[str, str, str, str, str]] = []
    for path in files:
        origin = path.relative_to(root).as_posix()
        scope = _requirement_scope(path)
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            text = line.split("#", 1)[0].strip()
            if not text or text.startswith("-"):
                continue
            if re.match(r"^(git\+|https?://|file:|\.)", text):
                continue
            name, version, spec = _parse_requirement(text)
            if name:
                entries.append((name, version, spec, scope, origin))
    return entries


def _lock_entries(root: Path, project_name: str) -> list[tuple[str, str, str, str, str]]:
    entries: list[tuple[str, str, str, str, str]] = []
    for filename in ("uv.lock", "poetry.lock"):
        path = root / filename
        if not path.is_file():
            continue
        data = _read_toml(path)
        for package in data.get("package") or ():
            if not isinstance(package, dict):
                continue
            name = normalize_name(str(package.get("name") or ""))
            version = str(package.get("version") or "")
            if not name or name == project_name:
                continue
            spec = f"{name}=={version}" if version else name
            entries.append((name, version, spec, "lock", filename))
    pipfile = root / "Pipfile.lock"
    if pipfile.is_file():
        data = json.loads(pipfile.read_text(encoding="utf-8"))
        for section in ("default", "develop"):
            for raw_name, meta in sorted((data.get(section) or {}).items()):
                name = normalize_name(str(raw_name))
                version = str((meta or {}).get("version") or "").lstrip("=")
                spec = f"{name}=={version}" if version else name
                entries.append((name, version, spec, f"lock:{section}", "Pipfile.lock"))
    return entries


def _cargo_dependencies(table: dict) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for key, value in (table or {}).items():
        if key == "target" and isinstance(value, dict):
            for target in value.values():
                if isinstance(target, dict):
                    found.extend(_cargo_dependencies(target))
        elif key.endswith("dependencies") and isinstance(value, dict):
            for dep_name, dep_value in value.items():
                actual = dep_name
                constraint = ""
                if isinstance(dep_value, dict):
                    actual = str(dep_value.get("package") or dep_name)
                    constraint = str(dep_value.get("version") or "")
                else:
                    constraint = str(dep_value)
                exact = re.search(r"=\s*([^,\s]+)", constraint)
                version = exact.group(1) if exact else ""
                spec = f"{actual} {constraint}".strip()
                found.append((normalize_name(actual), version, spec))
    return found


def _cargo_entries(root: Path) -> list[tuple[str, str, str, str, str]]:
    entries: list[tuple[str, str, str, str, str]] = []
    manifest = root / "rust" / "Cargo.toml"
    if manifest.is_file():
        data = _read_toml(manifest)
        for name, version, spec in _cargo_dependencies(data):
            entries.append((name, version, spec, "rust", "rust/Cargo.toml"))
    lock = root / "rust" / "Cargo.lock"
    if lock.is_file():
        data = _read_toml(lock)
        for package in data.get("package") or ():
            if not isinstance(package, dict) or not package.get("source"):
                continue  # workspace/path packages are covered by Cargo.toml
            name = normalize_name(str(package.get("name") or ""))
            version = str(package.get("version") or "")
            if not name:
                continue
            spec = f"{name}=={version}" if version else name
            entries.append((name, version, spec, "rust:lock", "rust/Cargo.lock"))
    return entries


def _merge_entries(
    entries: list[tuple[str, str, str, str, str]],
) -> list[Dependency]:
    merged: dict[tuple[str, str, str], dict[str, set[str]]] = {}
    for name, version, spec, scope, origin in entries:
        item = merged.setdefault((name, version, scope), {"specs": set(), "origins": set()})
        item["specs"].add(spec)
        item["origins"].add(origin)
    dependencies = [
        Dependency(
            name=name,
            version=version,
            spec="; ".join(sorted(item["specs"])),
            scope=scope,
            origin=", ".join(sorted(item["origins"])),
            spdx="",
        )
        for (name, version, scope), item in merged.items()
    ]
    return sorted(dependencies)


def _audit_table(tool: dict, key: str, violations: list[str]) -> dict:
    value = tool.get(key) or {}
    if not isinstance(value, dict):
        violations.append(f"[tool.license-audit] {key!r} must be a table")
        return {}
    return value


def audit(root: str | Path = ".") -> AuditResult:
    """Audit one repository root and return a deterministic result."""
    base = Path(root)
    violations: list[str] = []
    warnings: list[str] = []

    data: dict = {}
    pyproject_path = base / "pyproject.toml"
    if not pyproject_path.is_file():
        violations.append("pyproject.toml is missing")
    else:
        data = _read_toml(pyproject_path)
    project = data.get("project") or {}
    if not isinstance(project, dict):
        project = {}

    project_name = normalize_name(str(project.get("name") or ""))
    project_version = str(project.get("version") or "")
    project_license = _project_license(project, base)

    if not project_name:
        violations.append("pyproject.toml [project] has no name")
    if not project_version:
        violations.append("pyproject.toml [project] has no version")
    if not project_license:
        violations.append("pyproject.toml [project] has no licence metadata")
    else:
        kind = classify_license(project_license)
        if kind == "forbidden":
            violations.append(f"project licence is forbidden: {project_license!r}")
        elif kind == "unknown":
            violations.append(
                f"project licence is not a recognised SPDX identifier: {project_license!r}"
            )
    for classifier in project.get("classifiers") or ():
        text = str(classifier)
        if any(marker.casefold() in text.casefold() for marker in FORBIDDEN_TEXT_MARKERS):
            violations.append(f"project classifier points at a forbidden licence: {text!r}")

    if not (base / "LICENSE").is_file():
        violations.append("LICENSE file is missing")
    notice = base / "NOTICE"
    if not notice.is_file():
        violations.append("NOTICE file is missing")
    elif not notice.read_text(encoding="utf-8", errors="replace").strip():
        violations.append("NOTICE file is empty")
    license_files = project.get("license-files")
    if isinstance(license_files, list) and license_files:
        if "NOTICE" not in [str(item) for item in license_files]:
            warnings.append("NOTICE is not listed in project.license-files")

    tool = data.get("tool") or {}
    tool = tool.get("license-audit") if isinstance(tool, dict) else None
    tool = tool if isinstance(tool, dict) else {}
    overrides = _audit_table(tool, "overrides", violations)
    boundaries = _audit_table(tool, "weak-copyleft-boundaries", violations)

    table = dict(DEFAULT_LICENSE_TABLE)
    for raw_name, raw_spdx in sorted(overrides.items()):
        name = normalize_name(str(raw_name))
        spdx = str(raw_spdx).strip()
        if not name or not spdx:
            violations.append(f"[tool.license-audit] invalid override {raw_name!r}: {raw_spdx!r}")
            continue
        table[name] = spdx
    declared_boundaries: dict[str, str] = {}
    for raw_name, raw_boundary in sorted(boundaries.items()):
        name = normalize_name(str(raw_name))
        boundary = str(raw_boundary).strip()
        if boundary not in ALLOWED_BOUNDARIES:
            violations.append(
                f"[tool.license-audit] {raw_name!r} has unknown boundary {boundary!r} "
                f"(approved: {', '.join(sorted(ALLOWED_BOUNDARIES))})"
            )
            continue
        declared_boundaries[name] = boundary

    cargo = base / "rust" / "Cargo.toml"
    if cargo.is_file():
        cargo_data = _read_toml(cargo)
        package = cargo_data.get("package") or {}
        cargo_license = str(package.get("license") or "")
        if not cargo_license:
            violations.append("rust/Cargo.toml [package] has no licence metadata")
        elif classify_license(cargo_license) == "forbidden":
            violations.append(f"rust/Cargo.toml package licence is forbidden: {cargo_license!r}")

    raw_entries = _pyproject_entries(data)
    raw_entries.extend(_requirements_entries(base))
    raw_entries.extend(_lock_entries(base, project_name))
    raw_entries.extend(_cargo_entries(base))

    dependencies: list[Dependency] = []
    for dep in _merge_entries(raw_entries):
        spdx = table.get(dep.name, "")
        linkage = declared_boundaries.get(dep.name, "in-process")
        dependencies.append(replace(dep, spdx=spdx, linkage=linkage))

    for dep in dependencies:
        kind = dep.classification
        if not dep.spdx:
            violations.append(
                f"dependency {dep.name!r} ({dep.scope}) has no licence metadata"
            )
        elif kind == "forbidden":
            violations.append(
                f"dependency {dep.name!r} ({dep.scope}) is linked under "
                f"forbidden licence {dep.spdx!r}"
            )
        elif kind == "weak-copyleft" and dep.linkage not in ALLOWED_BOUNDARIES:
            violations.append(
                f"dependency {dep.name!r} ({dep.scope}) is weak-copyleft {dep.spdx!r} "
                f"without an approved external boundary (linkage={dep.linkage!r})"
            )
        elif kind == "unknown":
            violations.append(
                f"dependency {dep.name!r} ({dep.scope}) has unrecognised licence {dep.spdx!r}"
            )

    return AuditResult(
        project_name=project_name,
        project_version=project_version,
        project_license=project_license,
        dependencies=tuple(dependencies),
        violations=tuple(sorted(set(violations))),
        warnings=tuple(sorted(set(warnings))),
    )


def _purl(name: str, version: str = "") -> str:
    base = f"pkg:pypi/{name or 'unknown'}"
    return f"{base}@{version}" if version else base


def _license_entry(spdx: str) -> dict:
    if not spdx:
        return {"license": {"name": "NOASSERTION"}}
    kind = classify_license(spdx)
    if kind in ("permissive", "weak-copyleft", "forbidden") and re.fullmatch(
        r"[A-Za-z0-9.+-]+", spdx
    ):
        return {"license": {"id": spdx}}
    return {"license": {"name": spdx}}


def _grouped_dependencies(result: AuditResult) -> list[dict]:
    groups: dict[tuple[str, str], dict] = {}
    for dep in result.dependencies:
        key = (dep.name, dep.version)
        entry = groups.get(key)
        if entry is None:
            entry = {
                "name": dep.name,
                "version": dep.version,
                "spdx": dep.spdx,
                "scopes": set(),
                "extras": set(),
                "origins": set(),
                "specs": set(),
            }
            groups[key] = entry
        entry["scopes"].add(dep.scope)
        if dep.scope.startswith("optional:"):
            entry["extras"].add(dep.scope.split(":", 1)[1])
        entry["origins"].add(dep.origin)
        entry["specs"].add(dep.spec)
        if not entry["spdx"] and dep.spdx:
            entry["spdx"] = dep.spdx
    return [groups[key] for key in sorted(groups)]


def build_sbom(result: AuditResult, timestamp: str | None = None) -> dict:
    """Build a deterministic CycloneDX 1.5 SBOM from the audit inventory."""
    components: list[dict] = []
    for group in _grouped_dependencies(result):
        ref = _purl(group["name"], group["version"])
        component: dict = {
            "type": "library",
            "bom-ref": ref,
            "name": group["name"],
            "scope": "required" if "runtime" in group["scopes"] else "optional",
            "licenses": [_license_entry(group["spdx"])],
            "purl": ref,
        }
        if group["version"]:
            component["version"] = group["version"]
        properties = []
        for extra in sorted(group["extras"]):
            properties.append({"name": "savvy:extra", "value": extra})
        for origin in sorted(group["origins"]):
            properties.append({"name": "savvy:origin", "value": origin})
        for spec in sorted(group["specs"]):
            properties.append({"name": "savvy:spec", "value": spec})
        if properties:
            component["properties"] = properties
        components.append(component)

    root_ref = _purl(result.project_name, result.project_version)
    canonical = json.dumps(
        {
            "name": result.project_name,
            "version": result.project_version,
            "components": [
                [component["bom-ref"], component["licenses"]] for component in components
            ],
        },
        sort_keys=True,
    )
    bom: dict = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, canonical)),
        "version": 1,
        "metadata": {
            "tools": {
                "components": [
                    {"type": "application", "name": AUDIT_TOOL, "version": AUDIT_VERSION}
                ]
            },
            "component": {
                "type": "application",
                "bom-ref": root_ref,
                "name": result.project_name or "unknown",
                "version": result.project_version or "0.0.0",
                "licenses": [_license_entry(result.project_license)],
                "purl": root_ref,
            },
        },
        "components": components,
        "dependencies": [
            {"ref": root_ref, "dependsOn": [component["bom-ref"] for component in components]}
        ],
    }
    if timestamp:
        bom["metadata"]["timestamp"] = timestamp
    return bom


def sbom_json(result: AuditResult, timestamp: str | None = None) -> str:
    return json.dumps(build_sbom(result, timestamp), indent=2, sort_keys=True) + "\n"


_SERIAL_RE = re.compile(
    r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def validate_sbom(bom: dict) -> list[str]:
    """Return structural CycloneDX 1.5 problems (empty when valid)."""
    problems: list[str] = []
    if not isinstance(bom, dict):
        return ["SBOM is not an object"]
    if bom.get("bomFormat") != "CycloneDX":
        problems.append("bomFormat must be 'CycloneDX'")
    if bom.get("specVersion") != "1.5":
        problems.append("specVersion must be '1.5'")
    if not isinstance(bom.get("version"), int) or bom["version"] < 1:
        problems.append("version must be a positive integer")
    if not _SERIAL_RE.match(str(bom.get("serialNumber") or "")):
        problems.append("serialNumber must be a urn:uuid URN")

    metadata = bom.get("metadata")
    if not isinstance(metadata, dict):
        problems.append("metadata must be an object")
        metadata = {}
    root_component = metadata.get("component")
    if not isinstance(root_component, dict):
        problems.append("metadata.component must be an object")
        root_component = {}
    root_ref = str(root_component.get("bom-ref") or "")
    if not root_ref:
        problems.append("metadata.component.bom-ref is required")
    if not root_component.get("name"):
        problems.append("metadata.component.name is required")
    if not root_component.get("type"):
        problems.append("metadata.component.type is required")

    components = bom.get("components")
    if not isinstance(components, list):
        problems.append("components must be an array")
        components = []
    refs: set[str] = set()
    for index, component in enumerate(components):
        label = f"components[{index}]"
        if not isinstance(component, dict):
            problems.append(f"{label} must be an object")
            continue
        for field in ("type", "name", "bom-ref"):
            if not component.get(field):
                problems.append(f"{label}.{field} is required")
        ref = str(component.get("bom-ref") or "")
        if ref:
            if ref in refs:
                problems.append(f"{label}.bom-ref is duplicated: {ref}")
            refs.add(ref)
        if component.get("purl") != ref:
            problems.append(f"{label}.purl must equal bom-ref")
        licenses = component.get("licenses")
        if not isinstance(licenses, list) or not licenses:
            problems.append(f"{label}.licenses must be a non-empty array")
        else:
            for entry in licenses:
                license_value = entry.get("license") if isinstance(entry, dict) else None
                if not isinstance(license_value, dict) or not (
                    license_value.get("id") or license_value.get("name")
                ):
                    problems.append(f"{label}.licenses entries need license.id or license.name")

    dependencies = bom.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        problems.append("dependencies must be a non-empty array")
        dependencies = []
    known = refs | ({root_ref} if root_ref else set())
    for index, entry in enumerate(dependencies):
        label = f"dependencies[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{label} must be an object")
            continue
        ref = str(entry.get("ref") or "")
        if ref not in known:
            problems.append(f"{label}.ref is unknown: {ref!r}")
        depends_on = entry.get("dependsOn")
        if not isinstance(depends_on, list):
            problems.append(f"{label}.dependsOn must be an array")
            continue
        for target in depends_on:
            if target not in refs:
                problems.append(f"{label}.dependsOn references unknown component: {target!r}")
    return problems


def _display_name(name: str) -> str:
    return PRODUCT_NAMES.get(name, name or "Savvy")


def _attribution(spdx: str) -> str:
    if not spdx:
        return "Licence metadata unavailable; the audit gate fails until it is recorded."
    text = ATTRIBUTION_TEXT.get(spdx, f"Licensed under {spdx}.")
    return f"{text} {_UPSTREAM_NOTE}"


def render_notice(result: AuditResult) -> str:
    """Render deterministic NOTICE attribution text."""
    name = _display_name(result.project_name)
    licence = result.project_license or "unspecified"
    lines = [
        name,
        "Copyright 2026 Salik Shah",
        "",
        f"{name} is licensed under {licence} (see LICENSE).",
        "",
    ]
    groups = _grouped_dependencies(result)
    if groups:
        lines.extend(
            [
                "This distribution declares the following third-party components.",
                "They are installed separately as optional extras or tooling; "
                f"{name} does not bundle them.",
                "",
            ]
        )
        for group in groups:
            label = group["name"]
            if group["version"]:
                label += f" {group['version']}"
            lines.append(
                f"- {label} ({group['spdx'] or 'licence unknown'}): "
                f"{_attribution(group['spdx'])}"
            )
    else:
        lines.append("No third-party components are bundled with this distribution.")
    return "\n".join(lines) + "\n"


def render_credits(result: AuditResult) -> str:
    """Render deterministic Markdown credits for third-party components."""
    lines = [
        "# Credits",
        "",
        "Savvy is built by Salik Shah (Dirgha AI).",
        "",
        f"First-party licence: {result.project_license or 'unspecified'} (see LICENSE).",
        "",
    ]
    groups = _grouped_dependencies(result)
    if groups:
        lines.extend(
            [
                "## Third-party components",
                "",
                "Declared as optional extras or tooling; installed separately by the user.",
                "",
                "| Component | Version | Licence |",
                "|---|---|---|",
            ]
        )
        for group in groups:
            lines.append(
                f"| {group['name']} | {group['version'] or 'unspecified'} "
                f"| {group['spdx'] or 'unknown'} |"
            )
    else:
        lines.append("No third-party components are bundled.")
    return "\n".join(lines) + "\n"


def _source_date_epoch() -> str | None:
    raw = os.environ.get("SOURCE_DATE_EPOCH")
    if not raw:
        return None
    try:
        seconds = int(raw)
    except ValueError:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(path: Path, content: str) -> None:
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline licence inventory, SBOM and NOTICE audit for Savvy"
    )
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--json", action="store_true", help="print the audit report as JSON")
    parser.add_argument("--report", default="", help="write the JSON audit report here")
    parser.add_argument("--sbom", default="", help="write the CycloneDX SBOM here")
    parser.add_argument("--notice", default="", help="write NOTICE attribution text here")
    parser.add_argument("--credits", default="", help="write Markdown credits here")
    parser.add_argument(
        "--timestamp",
        default="",
        help="SBOM timestamp (default: SOURCE_DATE_EPOCH, else omitted for determinism)",
    )
    args = parser.parse_args(argv)

    try:
        result = audit(args.root)
        timestamp = args.timestamp or _source_date_epoch()
        if args.sbom:
            _write(Path(args.sbom), sbom_json(result, timestamp))
        if args.notice:
            _write(Path(args.notice), render_notice(result))
        if args.credits:
            _write(Path(args.credits), render_credits(result))
        if args.report:
            _write(
                Path(args.report),
                json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n",
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"license audit: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    if result.clean:
        summary = result.summary()
        print(
            f"license audit: clean ({summary['dependencies']} dependencies, "
            f"{summary['copyleftLinked']} copyleft-linked)"
        )
        for warning in result.warnings:
            print(f"  warning: {warning}")
        return 0
    print(f"license audit: FAILED ({len(result.violations)} violation(s))", file=sys.stderr)
    for violation in result.violations:
        print(f"  - {violation}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
