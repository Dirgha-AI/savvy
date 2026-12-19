#!/usr/bin/env python3
"""Emit a CycloneDX 1.5 SBOM (and optional SHA256SUMS) for built Savvy artifacts.

Stdlib only. Reads project metadata from pyproject.toml, hashes every built
artifact in ``dist/`` (``savvy-*`` / ``dirgha_savvy-*`` wheel and binary files, excluding checksums and
the SBOM itself), and lists declared optional dependencies grouped by extra.
It does not sign anything: signing needs a certificate/key outside this repo.

Usage:
    python scripts/sbom.py --dist dist --out dist/sbom.cdx.json
    python scripts/sbom.py --dist dist --checksums dist/SHA256SUMS
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

ARTIFACT_SUFFIXES = (".whl", ".exe", ".tar.gz", ".zip")
EXCLUDE_NAMES = {"sbom.cdx.json", "SHA256SUMS"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_project(root: Path) -> dict:
    """Read [project] metadata from pyproject.toml (raises on missing/invalid)."""
    pyproject = root / "pyproject.toml"
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    project = data.get("project")
    if not isinstance(project, dict) or "name" not in project or "version" not in project:
        raise ValueError(f"no [project] name/version in {pyproject}")
    return project


def find_artifacts(dist: Path) -> list[Path]:
    """Return deterministic sorted artifact files in dist, excluding checksums/SBOM."""
    if not dist.is_dir():
        raise FileNotFoundError(f"dist directory not found: {dist}")
    found: list[Path] = []
    for path in sorted(dist.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.name in EXCLUDE_NAMES:
            continue
        if not (path.name.startswith("savvy-") or path.name.startswith("dirgha_savvy-")):
            continue
        if path.name.endswith(".sha256"):
            continue
        if path.name.endswith(ARTIFACT_SUFFIXES):
            found.append(path)
    return found


def _optional_dependency_components(project: dict) -> list[dict]:
    components: list[dict] = []
    optional = project.get("optional-dependencies") or {}
    for extra, deps in sorted(optional.items()):
        for raw in deps:
            spec = str(raw).strip()
            head = spec.split(";")[0].split("[")[0].strip()
            name = re.split(r"[<>=!~]", head, maxsplit=1)[0].strip()
            if not name:
                continue
            match = re.search(r"(?:==|>=)\s*([^\s,]+)", head)
            version = match.group(1) if match else ""
            components.append(
                {
                    "type": "library",
                    "name": name,
                    "version": version or "unspecified",
                    "scope": "optional",
                    "properties": [{"name": "savvy:extra", "value": extra}],
                }
            )
    return components


def build_sbom(project: dict, artifacts: list[Path], timestamp: str | None = None) -> dict:
    """Build the CycloneDX document for the given artifact paths."""
    name = str(project["name"])
    version = str(project["version"])
    stamp = timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    file_components: list[dict] = []
    for artifact in artifacts:
        file_components.append(
            {
                "type": "file",
                "name": artifact.name,
                "version": version,
                "hashes": [{"alg": "SHA-256", "content": _sha256(artifact)}],
                "properties": [
                    {"name": "savvy:bytes", "value": str(artifact.stat().st_size)}
                ],
            }
        )
    dependency_components = _optional_dependency_components(project)
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "timestamp": stamp,
            "tools": {"components": [{"type": "application", "name": "savvy-sbom", "version": version}]},
            "component": {
                "type": "application",
                "name": name,
                "version": version,
                "licenses": [{"license": {"id": "Apache-2.0"}}],
                "purl": f"pkg:pypi/{name.lower()}@{version}",
                "properties": [{"name": "savvy:runtime-dependencies", "value": "stdlib-only"}],
            },
        },
        "components": file_components + dependency_components,
        "dependencies": [
            {
                "ref": f"pkg:pypi/{name.lower()}@{version}",
                "dependsOn": [],
            }
        ],
    }


def checksum_lines(artifacts: list[Path]) -> list[str]:
    return [f"{_sha256(path)}  {path.name}" for path in artifacts]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit a CycloneDX SBOM for dist/ artifacts")
    parser.add_argument("--dist", default="dist", help="artifact directory (default: dist)")
    parser.add_argument("--root", default=".", help="project root with pyproject.toml")
    parser.add_argument("--out", default="", help="SBOM JSON path (default: <dist>/sbom.cdx.json)")
    parser.add_argument("--checksums", default="", help="also write sha256sum-style lines here")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    dist = Path(args.dist)
    if not dist.is_absolute():
        dist = (root / dist).resolve()
    try:
        project = load_project(root)
        artifacts = find_artifacts(dist)
    except (OSError, ValueError) as exc:
        print(f"sbom: {exc}", file=sys.stderr)
        return 2
    if not artifacts:
        print(f"sbom: no savvy-* artifacts under {dist}", file=sys.stderr)
        return 1

    bom = build_sbom(project, artifacts)
    out = Path(args.out) if args.out else dist / "sbom.cdx.json"
    if not out.is_absolute():
        out = (dist / out).resolve() if out.parent == Path(".") else (root / out).resolve()
    out.write_text(json.dumps(bom, indent=2) + "\n", encoding="utf-8")
    print(f"sbom: {out} ({len(bom['components'])} components)")
    for line in checksum_lines(artifacts):
        print(f"  {line}")
    if args.checksums:
        cpath = Path(args.checksums)
        if not cpath.is_absolute():
            cpath = (root / cpath).resolve()
        cpath.write_text("\n".join(checksum_lines(artifacts)) + "\n", encoding="utf-8")
        print(f"checksums: {cpath}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
