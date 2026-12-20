"""Licence audit tests: clean inventory, planted copyleft, SBOM, NOTICE, CLI."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import license_audit  # noqa: E402


def _pyproject(*, dependencies=(), optional=None, license="Apache-2.0", tool=""):
    lines = [
        "[project]",
        'name = "fixture-project"',
        'version = "0.1.0"',
        f"license = {json.dumps(license)}",
        f"dependencies = {json.dumps(list(dependencies))}",
        "",
    ]
    if optional is not None:
        lines.append("[project.optional-dependencies]")
        for extra, specs in optional.items():
            lines.append(f"{extra} = {json.dumps(list(specs))}")
        lines.append("")
    if tool:
        lines.append(tool)
    return "\n".join(lines)


CLEAN_PYPROJECT = _pyproject(
    optional={"ui": ["playwright>=1.40"], "dev": ["pytest"]},
)


class LicenseAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-license-audit-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_repo(self, *, pyproject=CLEAN_PYPROJECT, files=None):
        (self.root / "LICENSE").write_text("Apache License\nVersion 2.0\n", encoding="utf-8")
        (self.root / "NOTICE").write_text(
            "fixture-project\nCopyright 2026 Test\n", encoding="utf-8"
        )
        (self.root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
        for rel, content in (files or {}).items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return self.root

    # -- inventory and gate -------------------------------------------------

    def test_repository_audit_is_clean(self):
        result = license_audit.audit(ROOT)
        self.assertTrue(result.clean, result.violations)
        self.assertEqual(result.project_license, "Apache-2.0")
        names = {dep.name for dep in result.dependencies}
        self.assertTrue({"playwright", "pytest"} <= names, names)
        self.assertEqual(result.summary()["copyleftLinked"], 0)

    def test_clean_fixture_is_clean(self):
        result = license_audit.audit(self.make_repo())
        self.assertTrue(result.clean, result.violations)
        self.assertEqual(
            {dep.name: dep.spdx for dep in result.dependencies},
            {"playwright": "Apache-2.0", "pytest": "MIT"},
        )
        self.assertEqual(
            result.summary()["byClassification"], {"permissive": 2}
        )

    def test_planted_agpl_dependency_fails(self):
        pyproject = _pyproject(
            optional={"bad": ["copyleft-fixture"]},
            tool='[tool.license-audit.overrides]\ncopyleft-fixture = "AGPL-3.0-only"\n',
        )
        result = license_audit.audit(self.make_repo(pyproject=pyproject))
        self.assertFalse(result.clean)
        self.assertTrue(
            any("copyleft-fixture" in v and "AGPL-3.0-only" in v for v in result.violations),
            result.violations,
        )
        self.assertEqual(result.summary()["copyleftLinked"], 1)

    def test_planted_gpl_dependency_fails(self):
        pyproject = _pyproject(
            optional={"bad": ["gpl-fixture"]},
            tool='[tool.license-audit.overrides]\ngpl-fixture = "GPL-3.0-or-later"\n',
        )
        result = license_audit.audit(self.make_repo(pyproject=pyproject))
        self.assertFalse(result.clean)
        self.assertTrue(
            any("gpl-fixture" in v and "forbidden" in v for v in result.violations),
            result.violations,
        )

    def test_lgpl_requires_external_boundary(self):
        base = _pyproject(
            optional={"dbus": ["at-spi2-core"]},
            tool='[tool.license-audit.overrides]\nat-spi2-core = "LGPL-2.1-only"\n',
        )
        result = license_audit.audit(self.make_repo(pyproject=base))
        self.assertFalse(result.clean)
        self.assertTrue(any("weak-copyleft" in v for v in result.violations), result.violations)

        bounded = base + (
            "\n[tool.license-audit.weak-copyleft-boundaries]\n"
            'at-spi2-core = "external-dbus-boundary"\n'
        )
        result = license_audit.audit(self.make_repo(pyproject=bounded))
        self.assertTrue(result.clean, result.violations)
        self.assertEqual(
            next(d for d in result.dependencies if d.name == "at-spi2-core").linkage,
            "external-dbus-boundary",
        )

    def test_unlisted_dependency_fails_for_missing_metadata(self):
        pyproject = _pyproject(optional={"misc": ["mystery-package"]})
        result = license_audit.audit(self.make_repo(pyproject=pyproject))
        self.assertFalse(result.clean)
        self.assertTrue(
            any("mystery-package" in v and "no licence metadata" in v for v in result.violations),
            result.violations,
        )

    def test_requirements_file_dependencies_are_scanned(self):
        pyproject = _pyproject(
            tool='[tool.license-audit.overrides]\ncopyleft-fixture = "AGPL-3.0-only"\n',
        )
        root = self.make_repo(
            pyproject=pyproject,
            files={"requirements-dev.txt": "copyleft-fixture==1.2.3\n"},
        )
        result = license_audit.audit(root)
        self.assertFalse(result.clean)
        dep = next(d for d in result.dependencies if d.name == "copyleft-fixture")
        self.assertEqual(dep.version, "1.2.3")
        self.assertEqual(dep.scope, "requirements:dev")

    def test_lockfile_dependencies_are_scanned(self):
        pyproject = _pyproject(
            tool='[tool.license-audit.overrides]\nlocked-fixture = "GPL-3.0-only"\n',
        )
        lock = 'version = 1\n\n[[package]]\nname = "locked-fixture"\nversion = "2.0"\n'
        result = license_audit.audit(
            self.make_repo(pyproject=pyproject, files={"uv.lock": lock})
        )
        self.assertFalse(result.clean)
        dep = next(d for d in result.dependencies if d.name == "locked-fixture")
        self.assertEqual((dep.version, dep.origin), ("2.0", "uv.lock"))

    def test_rust_dependency_is_scanned(self):
        pyproject = _pyproject(
            tool='[tool.license-audit.overrides]\ncopyleft-crate = "GPL-2.0-only"\n',
        )
        cargo = (
            '[package]\nname = "savvy"\nversion = "0.1.0"\nlicense = "Apache-2.0"\n\n'
            '[dependencies]\ncopyleft-crate = "1"\n'
        )
        result = license_audit.audit(
            self.make_repo(pyproject=pyproject, files={"rust/Cargo.toml": cargo})
        )
        self.assertFalse(result.clean)
        self.assertTrue(
            any("copyleft-crate" in v and "GPL-2.0-only" in v for v in result.violations),
            result.violations,
        )

    def test_forbidden_project_license_fails(self):
        result = license_audit.audit(self.make_repo(pyproject=_pyproject(license="GPL-3.0-only")))
        self.assertFalse(result.clean)
        self.assertTrue(any("project licence is forbidden" in v for v in result.violations))

    def test_missing_notice_fails(self):
        root = self.make_repo()
        (root / "NOTICE").unlink()
        result = license_audit.audit(root)
        self.assertFalse(result.clean)
        self.assertIn("NOTICE file is missing", result.violations)

    # -- SBOM ---------------------------------------------------------------

    def test_sbom_is_structurally_valid(self):
        result = license_audit.audit(self.make_repo())
        bom = license_audit.build_sbom(result, timestamp="2026-01-02T03:04:05Z")
        self.assertEqual(license_audit.validate_sbom(bom), [])
        self.assertEqual(bom["metadata"]["timestamp"], "2026-01-02T03:04:05Z")
        refs = [component["bom-ref"] for component in bom["components"]]
        self.assertEqual(refs, sorted(refs))
        self.assertEqual(
            bom["dependencies"][0]["dependsOn"], refs
        )
        playwright = next(c for c in bom["components"] if c["name"] == "playwright")
        self.assertEqual(playwright["licenses"], [{"license": {"id": "Apache-2.0"}}])
        self.assertEqual(playwright["purl"], "pkg:pypi/playwright")

    def test_sbom_validator_rejects_planted_defects(self):
        result = license_audit.audit(self.make_repo())
        bom = license_audit.build_sbom(result)
        broken = json.loads(json.dumps(bom))
        broken["components"][0].pop("bom-ref")
        self.assertTrue(license_audit.validate_sbom(broken))
        broken = json.loads(json.dumps(bom))
        broken["specVersion"] = "1.4"
        self.assertTrue(license_audit.validate_sbom(broken))
        broken = json.loads(json.dumps(bom))
        broken["dependencies"][0]["dependsOn"].append("pkg:pypi/unknown")
        self.assertTrue(license_audit.validate_sbom(broken))

    def test_sbom_is_deterministic(self):
        root = self.make_repo()
        first = license_audit.sbom_json(license_audit.audit(root))
        second = license_audit.sbom_json(license_audit.audit(root))
        self.assertEqual(first, second)
        self.assertNotIn("timestamp", json.loads(first)["metadata"])
        stamped = license_audit.sbom_json(license_audit.audit(root), "2026-01-02T03:04:05Z")
        self.assertEqual(
            stamped, license_audit.sbom_json(license_audit.audit(root), "2026-01-02T03:04:05Z")
        )

    # -- NOTICE / CREDITS ---------------------------------------------------

    def test_notice_contains_attributions(self):
        notice = license_audit.render_notice(license_audit.audit(self.make_repo()))
        self.assertIn("fixture-project", notice)
        self.assertIn("Apache-2.0 (see LICENSE)", notice)
        self.assertIn("playwright (Apache-2.0)", notice)
        self.assertIn("pytest (MIT)", notice)
        self.assertIn("Licensed under the MIT License.", notice)
        self.assertIn("does not bundle them", notice)

    def test_notice_and_credits_are_deterministic(self):
        root = self.make_repo()
        self.assertEqual(
            license_audit.render_notice(license_audit.audit(root)),
            license_audit.render_notice(license_audit.audit(root)),
        )
        credits = license_audit.render_credits(license_audit.audit(root))
        self.assertEqual(credits, license_audit.render_credits(license_audit.audit(root)))
        self.assertIn("| playwright | unspecified | Apache-2.0 |", credits)

    # -- CLI ----------------------------------------------------------------

    def test_cli_clean_fixture_writes_outputs(self):
        root = self.make_repo()
        out = self.root / "out"
        with redirect_stdout(io.StringIO()):
            code = license_audit.main(
                [
                    "--root", str(root),
                    "--sbom", str(out / "sbom.json"),
                    "--notice", str(out / "NOTICE"),
                    "--credits", str(out / "CREDITS.md"),
                    "--report", str(out / "report.json"),
                ]
            )
        self.assertEqual(code, 0)
        sbom_data = json.loads((out / "sbom.json").read_text())
        self.assertEqual(license_audit.validate_sbom(sbom_data), [])
        report = json.loads((out / "report.json").read_text())
        self.assertTrue(report["summary"]["clean"])
        self.assertIn("playwright (Apache-2.0)", (out / "NOTICE").read_text())
        self.assertIn("# Credits", (out / "CREDITS.md").read_text())

    def test_cli_violation_returns_one(self):
        pyproject = _pyproject(
            optional={"bad": ["copyleft-fixture"]},
            tool='[tool.license-audit.overrides]\ncopyleft-fixture = "AGPL-3.0-only"\n',
        )
        root = self.make_repo(pyproject=pyproject)
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = license_audit.main(["--root", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("FAILED", err.getvalue())
        self.assertIn("AGPL-3.0-only", err.getvalue())

    def test_cli_invalid_pyproject_returns_two(self):
        root = self.make_repo()
        (root / "pyproject.toml").write_text("[project\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            code = license_audit.main(["--root", str(root)])
        self.assertEqual(code, 2)
        self.assertIn("license audit:", err.getvalue())

    def test_cli_repository_is_clean(self):
        with redirect_stdout(io.StringIO()):
            code = license_audit.main(["--root", str(ROOT)])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
