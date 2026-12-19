"""SBOM script tests: hashing, artifact discovery, CycloneDX shape, CLI."""
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sbom  # noqa: E402


def _write_pyproject(root: Path, version: str = "0.1.0") -> None:
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "savvy"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.11"\n'
        "dependencies = []\n"
        "\n[project.optional-dependencies]\n"
        'voice-local = ["faster-whisper", "openwakeword"]\n'
        "voice-phonon = []\n"
        'ui = ["playwright>=1.40", "playwright-plugin"]\n',
        encoding="utf-8",
    )


class SbomTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write_pyproject(self.root)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.dist / "savvy-0.1.0-py3-none-any.whl").write_bytes(b"wheel-bytes")
        (self.dist / "savvy-0.1.0-windows-x64.exe").write_bytes(b"MZ-binary")
        (self.dist / "savvy-0.1.0-windows-x64.sha256").write_text("ignored", encoding="utf-8")
        (self.dist / "other.txt").write_text("ignored", encoding="utf-8")
        (self.dist / "SHA256SUMS").write_text("ignored", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_load_project_reads_name_version_and_extras(self):
        project = sbom.load_project(self.root)
        self.assertEqual(project["name"], "savvy")
        self.assertEqual(project["version"], "0.1.0")
        self.assertIn("voice-local", project["optional-dependencies"])

    def test_load_project_missing_file_raises(self):
        with self.assertRaises(OSError):
            sbom.load_project(self.root / "nope")

    def test_load_project_without_name_raises(self):
        (self.root / "pyproject.toml").write_text("[project]\nversion='1'\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            sbom.load_project(self.root)

    def test_find_artifacts_keeps_only_savvy_artifacts_sorted(self):
        names = [p.name for p in sbom.find_artifacts(self.dist)]
        self.assertEqual(names, ["savvy-0.1.0-py3-none-any.whl", "savvy-0.1.0-windows-x64.exe"])

    def test_find_artifacts_missing_dir_raises(self):
        with self.assertRaises(FileNotFoundError):
            sbom.find_artifacts(self.root / "missing")

    def test_find_artifacts_empty_dir_is_empty(self):
        empty = self.root / "empty"
        empty.mkdir()
        self.assertEqual(sbom.find_artifacts(empty), [])

    def test_build_sbom_shape_and_hashes(self):
        artifacts = sbom.find_artifacts(self.dist)
        bom = sbom.build_sbom(sbom.load_project(self.root), artifacts, timestamp="2026-12-18T00:00:00Z")
        self.assertEqual(bom["bomFormat"], "CycloneDX")
        self.assertEqual(bom["specVersion"], "1.5")
        self.assertEqual(bom["metadata"]["timestamp"], "2026-12-18T00:00:00Z")
        component = bom["metadata"]["component"]
        self.assertEqual(component["name"], "savvy")
        self.assertEqual(component["version"], "0.1.0")
        self.assertEqual(component["purl"], "pkg:pypi/savvy@0.1.0")
        self.assertEqual(component["licenses"], [{"license": {"id": "Apache-2.0"}}])

        files = [c for c in bom["components"] if c["type"] == "file"]
        self.assertEqual(len(files), 2)
        wheel = next(c for c in files if c["name"].endswith(".whl"))
        expected = hashlib.sha256(b"wheel-bytes").hexdigest()
        self.assertEqual(wheel["hashes"], [{"alg": "SHA-256", "content": expected}])
        self.assertEqual(wheel["properties"], [{"name": "savvy:bytes", "value": "11"}])

    def test_build_sbom_lists_optional_dependencies(self):
        bom = sbom.build_sbom(sbom.load_project(self.root), [], timestamp="t")
        libs = [c for c in bom["components"] if c["type"] == "library"]
        by_name = {c["name"]: c for c in libs}
        self.assertEqual(set(by_name), {"faster-whisper", "openwakeword", "playwright", "playwright-plugin"})
        self.assertEqual(by_name["playwright"]["version"], "1.40")
        self.assertEqual(by_name["playwright-plugin"]["version"], "unspecified")
        self.assertEqual(
            sorted(c["properties"][0]["value"] for c in libs),
            ["ui", "ui", "voice-local", "voice-local"],
        )
        self.assertTrue(all(c["scope"] == "optional" for c in libs))

    def test_build_sbom_empty_optional_deps_tolerated(self):
        project = {"name": "savvy", "version": "0.1.0"}
        bom = sbom.build_sbom(project, [], timestamp="t")
        self.assertEqual(bom["components"], [])

    def test_checksum_lines_format(self):
        lines = sbom.checksum_lines(sbom.find_artifacts(self.dist))
        self.assertEqual(len(lines), 2)
        for line in lines:
            digest, name = line.split("  ", 1)
            self.assertEqual(len(digest), 64)
            self.assertTrue(digest.islower())
            self.assertTrue(name.startswith("savvy-"))

    def test_cli_writes_sbom_and_checksums(self):
        out = self.dist / "sbom.cdx.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = sbom.main(["--root", str(self.root), "--dist", "dist",
                              "--checksums", "dist/SHA256SUMS"])
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["bomFormat"], "CycloneDX")
        sums = (self.dist / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(sums), 2)
        self.assertIn("savvy-0.1.0-py3-none-any.whl", sums[0])
        self.assertIn("sbom.cdx.json", buf.getvalue())

    def test_cli_empty_dist_returns_one(self):
        empty = self.root / "empty-dist"
        empty.mkdir()
        err = io.StringIO()
        with redirect_stderr(err):
            code = sbom.main(["--root", str(self.root), "--dist", str(empty)])
        self.assertEqual(code, 1)
        self.assertIn("no savvy-* artifacts", err.getvalue())

    def test_cli_missing_dist_returns_two(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = sbom.main(["--root", str(self.root), "--dist", "nope"])
        self.assertEqual(code, 2)
        self.assertIn("dist directory not found", err.getvalue())

    def test_cli_does_not_hash_its_own_sbom_on_rerun(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sbom.main(["--root", str(self.root), "--dist", "dist"]), 0)
            self.assertEqual(sbom.main(["--root", str(self.root), "--dist", "dist"]), 0)
        data = json.loads((self.dist / "sbom.cdx.json").read_text(encoding="utf-8"))
        names = [c["name"] for c in data["components"] if c["type"] == "file"]
        self.assertNotIn("sbom.cdx.json", names)
        self.assertEqual(len(names), 2)


if __name__ == "__main__":
    unittest.main()
