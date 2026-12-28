"""Per-file SHA-256 dataset manifest and provenance.

The regression gate's ``dataset_digest`` is one 32-hex digest over
``tasks.jsonl`` and the PNGs. This module pins every file in a dataset
directory individually (tasks, dataset metadata, PNGs, DOM JSON, HTML), adds
the provenance that produced them (source commit, git commit, Chromium /
Playwright pin, OS, Python, bundled font hashes) and verifies the result
offline. ``twinsight verify-manifest`` fails closed on a missing file, a
changed byte, an unexpected extra file, or a manifest whose own digest does
not recompute.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "twinsight.manifest/1"
MANIFEST_NAME = "MANIFEST.json"
SOURCE_REPO = "salikshah/twinsight"
SOURCE_COMMIT = "a2bbc03f27c718c6ca9c80ce7f17f18247e8d8df"
PLAYWRIGHT_PIN = "1.65.3"
IMAGE_PIN = ("mcr.microsoft.com/playwright/python:v1.65.3-noble@"
             "sha256:480ed4660a817474a498c4d4f8cd58871a6d4354e57aa048d8ed53c3f2cc17f6")
PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _dataset_files(root: Path) -> list[str]:
    files = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == MANIFEST_NAME:
            continue
        files.append(rel)
    return files


def manifest_digest(files: dict[str, str]) -> str:
    """SHA-256 over the sorted ``<sha256>  <path>`` lines of the file table."""
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(f"{files[rel]}  {rel}\n".encode("utf-8"))
    return h.hexdigest()


def font_hashes(package_root: Path | None = None) -> dict[str, str]:
    root = Path(package_root or PACKAGE_ROOT) / "src" / "twinsight" / "assets"
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[path.relative_to(root).as_posix()] = file_sha256(path)
    return out


def _git_commit(cwd: Path) -> str | None:
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True,
                              text=True, timeout=10, check=True).stdout.strip()
        return head or None
    except Exception:
        return None


def _chromium_provenance() -> dict:
    version = None
    executable_sha256 = None
    try:
        version = importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        version = None
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        with sync_playwright() as p:
            exe = Path(p.chromium.executable_path)
            if exe.is_file():
                executable_sha256 = file_sha256(exe)
    except Exception:
        executable_sha256 = None
    return {
        "engine": "chromium",
        "playwright": version or PLAYWRIGHT_PIN,
        "executable_sha256": executable_sha256,
        "image": IMAGE_PIN,
    }


def build_manifest(dataset_dir: Path, *, package_root: Path | None = None,
                   created_at: str | None = None) -> dict:
    root = Path(dataset_dir)
    if not (root / "tasks.jsonl").is_file():
        raise FileNotFoundError(f"{root} has no tasks.jsonl")
    files = {rel: file_sha256(root / rel) for rel in _dataset_files(root)}
    meta_path = root / "dataset.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    git_commit = _git_commit(Path(package_root or PACKAGE_ROOT))
    return {
        "schema": SCHEMA,
        "dataset": meta.get("name") or root.name,
        "created_at": created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {
            "files": len(files),
            "images": sum(1 for rel in files
                          if rel.startswith("images/") and rel.endswith(".png")),
        },
        "files": files,
        "digest": manifest_digest(files),
        "provenance": {
            "source_repo": SOURCE_REPO,
            "source_commit": SOURCE_COMMIT,
            "git_commit": git_commit,
            "os": platform.platform(),
            "python": platform.python_version(),
            "chromium": _chromium_provenance(),
            "fonts": font_hashes(package_root),
            "viewport": meta.get("viewport", [1280, 720]),
            "device_scale_factor": 1,
        },
    }


def write_manifest(dataset_dir: Path, manifest: dict | None = None, *,
                   out: Path | None = None, package_root: Path | None = None) -> Path:
    root = Path(dataset_dir)
    data = manifest if manifest is not None else build_manifest(root, package_root=package_root)
    path = Path(out) if out else root / MANIFEST_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def verify_manifest(dataset_dir: Path, manifest_path: Path | None = None) -> dict:
    """Verify every file hash, the manifest digest and the provenance block."""
    root = Path(dataset_dir)
    path = Path(manifest_path) if manifest_path else root / MANIFEST_NAME
    errors: list[str] = []
    if not path.is_file():
        return {"ok": False, "checked": 0, "errors": [f"manifest not found: {path}"]}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"ok": False, "checked": 0, "errors": [f"manifest is not valid JSON: {exc}"]}
    if data.get("schema") != SCHEMA:
        errors.append(f"unexpected manifest schema {data.get('schema')!r}, want {SCHEMA}")
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        return {"ok": False, "checked": 0, "errors": errors + ["manifest has no files table"]}
    checked = 0
    for rel, expected in sorted(files.items()):
        target = root / rel
        if not target.is_file():
            errors.append(f"missing file: {rel}")
            continue
        checked += 1
        actual = file_sha256(target)
        if actual != expected:
            errors.append(f"hash mismatch: {rel}")
    present = set(_dataset_files(root))
    extra = sorted(present - set(files))
    if extra:
        errors.append(f"unexpected file(s) not in manifest: {', '.join(extra[:5])}"
                      + (f" (+{len(extra) - 5} more)" if len(extra) > 5 else ""))
    if manifest_digest(files) != data.get("digest"):
        errors.append("manifest digest does not recompute from the files table")
    provenance = data.get("provenance") or {}
    for key in ("source_commit", "os", "python", "chromium", "fonts"):
        if not provenance.get(key):
            errors.append(f"provenance.{key} is missing")
    return {"ok": not errors, "checked": checked, "errors": errors,
            "digest": data.get("digest"), "dataset": data.get("dataset")}
