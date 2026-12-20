"""License scan tests: clean repo, forbidden imports/deps/headers, metadata."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import license_scan  # noqa: E402
from savvy.a11y import ADAPTER_BACKENDS  # noqa: E402

DEFAULT_PYPROJECT = """\
[project]
name = "dirgha-savvy"
version = "0.2.0"
license = "Apache-2.0"
dependencies = []

[project.optional-dependencies]
voice-local = ["faster-whisper", "openwakeword"]
ui = ["playwright"]
dev = ["pytest"]
"""


class LicenseScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-license-scan-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_repo(self, *, pyproject=DEFAULT_PYPROJECT, files=None, cargo=None):
        (self.root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
        src = self.root / "src" / "savvy"
        src.mkdir(parents=True, exist_ok=True)
        (src / "__init__.py").write_text("", encoding="utf-8")
        for rel, content in (files or {}).items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        if cargo is not None:
            path = self.root / "rust" / "Cargo.toml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(cargo, encoding="utf-8")
        return self.root

    # -- repository scan ---------------------------------------------------

    def test_repository_scan_is_clean(self):
        result = license_scan.scan_repository(ROOT)
        self.assertTrue(result.clean, result.violations)
        self.assertEqual(result.adapters, ("accesskit", "atspi", "ax", "uia"))
        self.assertGreater(result.files_scanned, 0)
        self.assertGreater(result.imports_scanned, 0)
        self.assertEqual(result.warnings, ())

    def test_adapter_metadata_records_documented_licenses_not_bundled(self):
        self.assertEqual(
            license_scan.validate_backend_metadata(
                ADAPTER_BACKENDS, required=license_scan.REQUIRED_ADAPTERS
            ),
            [],
        )
        expected = {
            "atspi": ("LGPL-2.1-only", "external-dbus-boundary"),
            "uia": ("Proprietary-OS-API", "os-api"),
            "ax": ("Proprietary-OS-API", "os-api"),
            "accesskit": ("BSD-3-Clause", "schema-only"),
        }
        self.assertEqual(set(ADAPTER_BACKENDS), set(expected))
        for name, (spdx, linkage) in expected.items():
            meta = ADAPTER_BACKENDS[name]
            self.assertEqual(meta["spdx"], spdx)
            self.assertEqual(meta["linkage"], linkage)
            self.assertIs(meta["bundled"], False)
            self.assertEqual(tuple(meta["python_imports"]), ())

    def test_validate_backend_metadata_rejects_forbidden_licenses(self):
        for spdx in (
            "GPL-2.0-only", "GPL-3.0-or-later", "AGPL-3.0-only",
            "SSPL-1.0", "BSL-1.1", "Elastic-2.0",
        ):
            with self.subTest(spdx=spdx):
                meta = {
                    "atspi": {
                        "backend": "test", "spdx": spdx,
                        "linkage": "external-dbus-boundary", "bundled": False,
                    }
                }
                violations = license_scan.validate_backend_metadata(meta)
                self.assertTrue(any("forbidden" in v for v in violations), violations)

    def test_validate_backend_metadata_requires_boundary_and_no_bundle(self):
        base = {
            "backend": "at-spi2-core", "spdx": "LGPL-2.1-only",
            "linkage": "external-dbus-boundary", "bundled": False,
        }
        self.assertEqual(license_scan.validate_backend_metadata({"atspi": base}), [])
        linked = dict(base, linkage="static-link")
        self.assertTrue(license_scan.validate_backend_metadata({"atspi": linked}))
        bundled = dict(base, bundled=True)
        self.assertTrue(license_scan.validate_backend_metadata({"atspi": bundled}))
        unknown = dict(base, spdx="WTFPL")
        self.assertTrue(license_scan.validate_backend_metadata({"atspi": unknown}))
        imports = dict(base, python_imports=("gi",))
        self.assertTrue(license_scan.validate_backend_metadata({"atspi": imports}))
        self.assertTrue(license_scan.validate_backend_metadata({}, required=("atspi",)))

    def test_scan_rejects_banned_and_unapproved_imports(self):
        for module, needle in (
            ("pyatom", "banned import"),
            ("atomac", "banned import"),
            ("dbus", "banned import"),
            ("codeql", "banned import"),
            ("piper1_gpl", "banned import"),
            ("requests", "unapproved third-party import"),
        ):
            with self.subTest(module=module):
                root = self.make_repo(files={
                    "src/savvy/bad.py": f"import {module}\n",
                })
                result = license_scan.scan_repository(
                    root, adapter_backends=ADAPTER_BACKENDS
                )
                self.assertFalse(result.clean)
                self.assertTrue(
                    any(needle in v and module in v for v in result.violations),
                    result.violations,
                )

    def test_scan_allows_declared_optional_module_import(self):
        root = self.make_repo(files={
            "src/savvy/optional.py": "def load():\n    import piper\n    return piper\n",
        })
        result = license_scan.scan_repository(root, adapter_backends=ADAPTER_BACKENDS)
        self.assertTrue(result.clean, result.violations)

    def test_scan_rejects_runtime_dependencies(self):
        pyproject = DEFAULT_PYPROJECT.replace(
            "dependencies = []", 'dependencies = ["requests"]'
        )
        root = self.make_repo(pyproject=pyproject)
        result = license_scan.scan_repository(root, adapter_backends=ADAPTER_BACKENDS)
        self.assertFalse(result.clean)
        self.assertTrue(any("runtime dependencies" in v for v in result.violations))

    def test_scan_rejects_banned_optional_package(self):
        pyproject = DEFAULT_PYPROJECT + '\nbad = ["pyatom"]\n'
        root = self.make_repo(pyproject=pyproject)
        result = license_scan.scan_repository(root, adapter_backends=ADAPTER_BACKENDS)
        self.assertFalse(result.clean)
        self.assertTrue(any("pyatom" in v for v in result.violations))

    def test_scan_rejects_forbidden_license_headers(self):
        for content, needle in (
            ("# SPDX-License-Identifier: GPL-3.0-only\n", "forbidden"),
            ("# GNU Affero General Public License\n", "forbidden"),
            ("# SPDX-License-Identifier: AGPL-3.0-or-later\n", "forbidden"),
        ):
            with self.subTest(content=content):
                root = self.make_repo(files={"src/savvy/bad.py": content})
                result = license_scan.scan_repository(
                    root, adapter_backends=ADAPTER_BACKENDS
                )
                self.assertFalse(result.clean)
                self.assertTrue(
                    any(needle in v for v in result.violations), result.violations
                )

    def test_scan_rejects_rust_runtime_dependency(self):
        cargo = (
            '[package]\nname = "savvy"\nversion = "0.2.0"\n'
            'license = "Apache-2.0"\n\n[dependencies]\nserde = "1"\n'
        )
        root = self.make_repo(cargo=cargo)
        result = license_scan.scan_repository(root, adapter_backends=ADAPTER_BACKENDS)
        self.assertFalse(result.clean)
        self.assertTrue(any("rust/Cargo.toml" in v for v in result.violations))

    def test_cli_clean_repository_returns_zero(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = license_scan.main(["--root", str(ROOT)])
        self.assertEqual(code, 0)
        self.assertIn("license scan clean", out.getvalue())
        self.assertIn("accesskit", out.getvalue())

    def test_cli_json_clean_repository(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = license_scan.main(["--root", str(ROOT), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["clean"])
        self.assertEqual(
            data["adapters"], ["accesskit", "atspi", "ax", "uia"]
        )

    def test_cli_violation_returns_one(self):
        root = self.make_repo(files={"src/savvy/bad.py": "import pyatom\n"})
        (root / "src" / "savvy" / "a11y.py").write_text(
            f"ADAPTER_BACKENDS = {ADAPTER_BACKENDS!r}\n", encoding="utf-8"
        )
        err = io.StringIO()
        with redirect_stderr(err):
            code = license_scan.main(["--root", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("FAILED", err.getvalue())
        self.assertIn("pyatom", err.getvalue())


if __name__ == "__main__":
    unittest.main()
