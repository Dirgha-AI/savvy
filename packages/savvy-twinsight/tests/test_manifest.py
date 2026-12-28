"""Per-file SHA-256 manifest and provenance: build, verify, tamper detection."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from twinsight.__main__ import main
from twinsight.manifest import (MANIFEST_NAME, SCHEMA, build_manifest, file_sha256,
                                manifest_digest, verify_manifest, write_manifest)

PACKAGE = Path(__file__).resolve().parents[1]
DATASET = PACKAGE / "datasets" / "twinsight-v0.3"


def _tiny_dataset(tmp_path):
    root = tmp_path / "ds"
    (root / "images").mkdir(parents=True)
    (root / "tasks.jsonl").write_text('{"id":"a"}\n', encoding="utf-8")
    (root / "dataset.json").write_text(json.dumps({"name": "tiny", "viewport": [1280, 720]}),
                                       encoding="utf-8")
    (root / "images" / "a.png").write_bytes(b"one")
    (root / "images" / "a.dom.json").write_text("{}", encoding="utf-8")
    return root


def test_build_and_verify_roundtrip(tmp_path):
    root = _tiny_dataset(tmp_path)
    manifest = build_manifest(root)
    assert manifest["schema"] == SCHEMA
    assert manifest["counts"] == {"files": 4, "images": 1}
    assert manifest["files"]["tasks.jsonl"] == file_sha256(root / "tasks.jsonl")
    assert manifest["digest"] == manifest_digest(manifest["files"])
    prov = manifest["provenance"]
    for key in ("source_commit", "os", "python", "chromium", "fonts"):
        assert prov.get(key), key
    assert prov["fonts"]["fonts/LiberationSans-Regular.ttf"]
    write_manifest(root, manifest)
    result = verify_manifest(root)
    assert result["ok"] is True and result["checked"] == 4 and result["errors"] == []


def test_tampered_png_fails(tmp_path):
    root = _tiny_dataset(tmp_path)
    write_manifest(root)
    (root / "images" / "a.png").write_bytes(b"two")
    result = verify_manifest(root)
    assert result["ok"] is False
    assert any("hash mismatch: images/a.png" in e for e in result["errors"])


def test_missing_and_extra_files_fail(tmp_path):
    root = _tiny_dataset(tmp_path)
    write_manifest(root)
    (root / "images" / "a.dom.json").unlink()
    result = verify_manifest(root)
    assert any("missing file: images/a.dom.json" in e for e in result["errors"])
    (root / "images" / "extra.png").write_bytes(b"x")
    result = verify_manifest(root)
    assert any("unexpected file" in e for e in result["errors"])


def test_digest_and_provenance_tamper_fail(tmp_path):
    root = _tiny_dataset(tmp_path)
    manifest = build_manifest(root)
    manifest["digest"] = "0" * 64
    manifest["provenance"].pop("fonts")
    write_manifest(root, manifest)
    result = verify_manifest(root)
    assert any("digest does not recompute" in e for e in result["errors"])
    assert any("provenance.fonts" in e for e in result["errors"])


def test_verify_manifest_cli_exit_codes(tmp_path, monkeypatch):
    root = _tiny_dataset(tmp_path)
    write_manifest(root)
    monkeypatch.chdir(tmp_path)
    assert main(["verify-manifest", "--dataset", str(root)]) == 0
    (root / "images" / "a.png").write_bytes(b"tampered")
    assert main(["verify-manifest", "--dataset", str(root)]) == 1


def test_committed_dataset_manifest_verifies():
    manifest_path = DATASET / MANIFEST_NAME
    assert manifest_path.is_file(), "datasets/twinsight-v0.3/MANIFEST.json is missing"
    result = verify_manifest(DATASET)
    assert result["ok"] is True, result["errors"]
    assert result["checked"] == 1442  # tasks.jsonl + dataset.json + 1440 image-dir files
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["counts"]["images"] == 480
    assert data["provenance"]["source_commit"] == "a2bbc03f27c718c6ca9c80ce7f17f18247e8d8df"
    assert data["provenance"]["chromium"]["image"].startswith(
        "mcr.microsoft.com/playwright/python:v1.65.3-noble")
