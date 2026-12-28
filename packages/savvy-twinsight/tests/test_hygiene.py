"""Security and claim-drift guards for the folded package."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]


def test_no_committed_audit_key():
    keys = [p for p in PACKAGE.rglob("audit_key.json")]
    assert keys == [], keys


def test_no_local_credential_store_references_in_source():
    for path in (PACKAGE / "src" / "twinsight").rglob("*.py"):
        text = path.read_text(encoding="utf-8").lower()
        for needle in ("opencode", "auth.json", "opencode.db"):
            assert needle not in text, f"{path}: {needle}"


def test_pyproject_declares_distribution_extras_and_signing():
    data = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["name"] == "savvy-twinsight"
    assert project["scripts"]["twinsight"] == "twinsight.__main__:main"
    extras = project["optional-dependencies"]
    assert any("cryptography" in dep for dep in extras["sign"])
    assert any("cryptography" in dep for dep in extras["dev"])
    # Base install stays light: no browser, imaging or provider SDK.
    base = " ".join(project["dependencies"]).lower()
    for heavy in ("playwright", "pillow", "numpy", "imagehash", "openai"):
        assert heavy not in base, heavy


def test_claim_drift_is_reconciled():
    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    assert "CI_Gate-37_Offline" not in readme
    assert "actions/workflows/ci-fast.yml/badge.svg" in readme
    submission = (PACKAGE / "SUBMISSION.md").read_text(encoding="utf-8")
    assert "246 passing" not in submission
    enterprise = (PACKAGE / "docs" / "ENTERPRISE_READINESS.md").read_text(encoding="utf-8")
    assert "corrupted manifest signature" not in enterprise
    assert "verify-manifest" in enterprise


def test_certify_product_is_not_sancho():
    from twinsight.certify import PRODUCT

    assert PRODUCT == "savvy-twinsight"
    source = (PACKAGE / "src" / "twinsight" / "certify.py").read_text(encoding="utf-8")
    assert "sancho" not in source.lower()
