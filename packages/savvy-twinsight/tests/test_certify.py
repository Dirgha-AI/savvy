"""Certificate issuance: canonical config hashing must match downstream
verifiers byte-for-byte on shared inputs, non-passing gates must be refused,
and the Lokahi-bound EVALUATION_VERDICT envelope must be integer-only with a
lowercase-hex Ed25519 signature over the canonical unsigned object."""
import argparse
import base64
import hashlib
import json

import pytest

from twinsight.certify import PRODUCT, build_certificate, canonical_dumps, config_hash
from twinsight.outcome import (KIND, build_evaluation_verdict, load_hex_signer,
                               tolerance_ppm, verify_evaluation_verdict)


def _verdict(status="pass", failing=0):
    return {
        "schema": "twinsight.gate/1",
        "status": status,
        "tolerance": 0.03,
        "run": "demo",
        "dataset": {"name": "twinsight-v0.3", "n_pairs": 240, "digest": "abc123digest"},
        "counts": {"checks": 37, "failing": failing},
    }


def _has_float(obj):
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_float(v) for v in obj)
    return False


def test_config_hash_matches_literal_canonical_form():
    # Independently computed expectation: canonical form is '{"a":2,"b":1}'.
    expected = hashlib.sha256(b'{"a":2,"b":1}').hexdigest()
    assert config_hash({"b": 1, "a": 2}) == expected
    assert config_hash({"a": 2, "b": 1}) == expected  # key order-insensitive


def test_build_certificate_unsigned():
    cert = build_certificate(_verdict(), {"asr": "fixture"}, expires_days=365,
                             issued_at="2026-12-08T00:00:00Z")
    assert cert["version"] == 1 and cert["product"] == "savvy-twinsight"
    assert PRODUCT == "savvy-twinsight"
    assert cert["gate"]["counts"] == {"checks": 37, "failing": 0}
    assert cert["gate"]["dataset"]["digest"] == "abc123digest"
    assert cert["configHash"] == config_hash({"asr": "fixture"})
    assert cert["issuedAt"] == "2026-12-08T00:00:00Z"
    assert cert["expiresAt"] == "2027-12-08T00:00:00Z"
    assert cert["signatures"] == []


def test_build_certificate_product_is_parameterizable():
    cert = build_certificate(_verdict(), {"asr": "fixture"}, product="other-product",
                             issued_at="2026-12-08T00:00:00Z")
    assert cert["product"] == "other-product"


def test_build_certificate_signed_with_fake_signer():
    fake = lambda payload: base64.b64encode(hashlib.sha256(payload).digest()).decode()
    cert = build_certificate(_verdict(), {"asr": "fixture"}, key_id="test-key",
                             signer=fake, issued_at="2026-12-08T00:00:00Z")
    assert len(cert["signatures"]) == 1
    sig = cert["signatures"][0]
    assert sig["alg"] == "Ed25519" and sig["keyId"] == "test-key"
    unsigned = {k: v for k, v in cert.items() if k != "signatures"}
    assert sig["value"] == fake(canonical_dumps(unsigned).encode("utf-8"))


def test_build_certificate_refuses_fail_gate():
    with pytest.raises(ValueError, match="not pass"):
        build_certificate(_verdict(status="fail"), {})


def test_build_certificate_refuses_failing_checks():
    with pytest.raises(ValueError, match="failing"):
        build_certificate(_verdict(failing=2), {})


def test_cmd_certify_writes_and_refuses(tmp_path):
    from twinsight.__main__ import cmd_certify

    gate = tmp_path / "gate.json"
    config = tmp_path / "config.json"
    out = tmp_path / "cert.json"
    config.write_text(json.dumps({"asr": "fixture"}), encoding="utf-8")

    gate.write_text(json.dumps(_verdict(status="fail")), encoding="utf-8")
    ns = argparse.Namespace(gate=str(gate), config=str(config), out=str(out),
                            sign_key=None, key_id="test", expires_days=365,
                            format="certificate")
    assert cmd_certify(ns) == 1
    assert not out.exists()

    gate.write_text(json.dumps(_verdict()), encoding="utf-8")
    assert cmd_certify(ns) == 0
    cert = json.loads(out.read_text(encoding="utf-8"))
    assert cert["gate"]["status"] == "pass"
    assert cert["configHash"] == config_hash({"asr": "fixture"})


# --- EVALUATION_VERDICT envelope (Lokahi adapter input) --------------------

def test_evaluation_verdict_is_integer_only_and_canonical():
    record = build_evaluation_verdict(_verdict(), {"model": "fixture"},
                                      issued_at=1798502400, expires_days=30)
    assert record["kind"] == KIND == "EVALUATION_VERDICT"
    assert record["product"] == "savvy-twinsight"
    assert record["gate"]["tolerance_ppm"] == 30000 == tolerance_ppm(_verdict())
    assert record["gate"]["counts"] == {"checks": 37, "failing": 0}
    assert record["gate"]["dataset"] == {"name": "twinsight-v0.3", "n_pairs": 240,
                                         "digest": "abc123digest"}
    assert record["issuedAt"] == 1798502400
    assert record["expiresAt"] == 1798502400 + 30 * 86400
    assert record["configHash"] == config_hash({"model": "fixture"})
    assert not _has_float(record)
    assert record["signatures"] == []


def test_evaluation_verdict_refuses_fail_gate_and_bad_tolerance():
    with pytest.raises(ValueError, match="not pass"):
        build_evaluation_verdict(_verdict(status="fail"), {})
    with pytest.raises(ValueError, match="failing"):
        build_evaluation_verdict(_verdict(failing=1), {})
    bad = dict(_verdict(), tolerance="three percent")
    with pytest.raises(ValueError, match="tolerance"):
        build_evaluation_verdict(bad, {})


def test_evaluation_verdict_signed_with_real_ed25519_key(tmp_path):
    cryptography = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    key_path = tmp_path / "key.pem"
    key_path.write_bytes(pem)
    signer, key_id, pubkey = load_hex_signer(key_path)
    assert len(pubkey) == 64 and len(key_id) == 64

    record = build_evaluation_verdict(_verdict(), {"model": "fixture"}, signer=signer,
                                      pubkey=pubkey, issued_at=1798502400)
    sig = record["signatures"][0]
    assert sig["alg"] == "Ed25519" and sig["keyId"] == key_id
    assert sig["pubkey"] == pubkey and len(sig["value"]) == 128
    assert sig["value"] == sig["value"].lower()
    assert verify_evaluation_verdict(record) is True

    tampered = json.loads(json.dumps(record))
    tampered["gate"]["counts"]["checks"] = 36
    assert verify_evaluation_verdict(tampered) is False
    assert verify_evaluation_verdict(record, pubkey="00" * 32) is False


def test_evaluation_verdict_rejects_non_hex_signer():
    with pytest.raises(ValueError, match="lowercase-hex"):
        build_evaluation_verdict(_verdict(), {}, signer=lambda payload: "not-hex",
                                 pubkey="11" * 32)


def test_cmd_certify_evaluation_verdict_format(tmp_path):
    from twinsight.__main__ import cmd_certify

    gate = tmp_path / "gate.json"
    config = tmp_path / "config.json"
    out = tmp_path / "verdict.json"
    gate.write_text(json.dumps(_verdict()), encoding="utf-8")
    config.write_text(json.dumps({"model": "fixture"}), encoding="utf-8")
    ns = argparse.Namespace(gate=str(gate), config=str(config), out=str(out),
                            sign_key=None, key_id="default", expires_days=30,
                            format="evaluation-verdict")
    assert cmd_certify(ns) == 0
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["kind"] == "EVALUATION_VERDICT"
    assert record["product"] == "savvy-twinsight"
    assert not _has_float(record)
