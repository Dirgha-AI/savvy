"""T4 spike: MedGemma provider candidate shape and env-gate behavior.

Fake transport only: no network, no transformers/vLLM import, no model
downloads. The provider must refuse to run (and must not call the
transport) while its env gate is off.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from twinsight.runner.medgemma import (
    DEFAULT_MODEL_ID,
    CandidateError,
    MedGemmaProvider,
    ProviderDisabled,
    is_enabled,
    resolve_model_id,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n-fake-strip-bytes"


def _recording_transport(payload):
    calls = []

    def transport(image_bytes, model_id, prompt):
        calls.append((image_bytes, model_id, prompt))
        return payload

    return transport, calls


def test_candidate_shape_from_fake_transport():
    transport, calls = _recording_transport(
        {"name": "Paracetamol", "strength": "500mg", "confidence": 0.91})
    provider = MedGemmaProvider(
        transport=transport, environ={"MEDGEMMA_ENABLED": "1"})
    candidate = provider.predict(PNG_BYTES)

    assert candidate["name"] == "Paracetamol"
    assert candidate["strength"] == "500mg"
    assert candidate["confidence"] == pytest.approx(0.91)
    # Never-auto-accept policy is part of the shape, not a convention.
    assert candidate["status"] == "UNCONFIRMED"
    assert candidate["confirmed"] is False
    assert candidate["model_id"] == DEFAULT_MODEL_ID

    assert calls and calls[0][0] == PNG_BYTES
    assert calls[0][1] == DEFAULT_MODEL_ID


def test_candidate_list_and_json_string_transports():
    listed, _ = _recording_transport(
        {"candidates": [{"name": "Ibuprofen", "strength": "200mg", "confidence": 0.5}]})
    provider = MedGemmaProvider(transport=listed, environ={"MEDGEMMA_MODEL_ID": "custom/model"})
    candidates = provider.predict_candidates(PNG_BYTES)
    assert [c["strength"] for c in candidates] == ["200mg"]
    assert candidates[0]["model_id"] == "custom/model"

    as_json, _ = _recording_transport('{"name": "Cetirizine", "strength": "10mg"}')
    provider = MedGemmaProvider(transport=as_json, environ={"MEDGEMMA_ENABLED": "true"})
    candidate = provider.predict(PNG_BYTES)
    assert candidate["name"] == "Cetirizine"
    assert candidate["confidence"] == 0.0  # absent confidence is never invented


def test_malformed_candidates_are_errors():
    for payload in ({"strength": "500mg"},                     # no name
                    {"name": "Paracetamol"},                    # no strength
                    {"name": "Paracetamol", "strength": "500mg", "confidence": 1.5},
                    "not json at all"):
        transport, _ = _recording_transport(payload)
        provider = MedGemmaProvider(transport=transport, environ={"MEDGEMMA_ENABLED": "1"})
        with pytest.raises(CandidateError):
            provider.predict(PNG_BYTES)


def test_env_off_refuses_and_never_calls_transport(monkeypatch):
    monkeypatch.delenv("MEDGEMMA_ENABLED", raising=False)
    monkeypatch.delenv("MEDGEMMA_MODEL_ID", raising=False)
    transport, calls = _recording_transport(
        {"name": "Paracetamol", "strength": "500mg", "confidence": 0.9})
    provider = MedGemmaProvider(transport=transport)  # live os.environ: gate off

    assert provider.enabled is False
    assert provider.available() is False
    with pytest.raises(ProviderDisabled):
        provider.predict(PNG_BYTES)
    assert calls == []


def test_env_gate_and_model_resolution():
    assert is_enabled({}) is False
    assert is_enabled({"MEDGEMMA_ENABLED": "1"}) is True
    assert is_enabled({"MEDGEMMA_ENABLED": "0"}) is False
    assert is_enabled({"MEDGEMMA_MODEL_ID": "some/model"}) is True

    assert resolve_model_id({}) == DEFAULT_MODEL_ID == "google/medgemma-4b-it"
    assert resolve_model_id({"MEDGEMMA_MODEL_ID": "some/model"}) == "some/model"
    assert resolve_model_id({"MEDGEMMA_MODEL_ID": "some/model"}, "explicit/model") == "explicit/model"
    assert resolve_model_id({}, "  ") == DEFAULT_MODEL_ID


def test_module_docstring_states_license_and_never_auto_accept():
    import twinsight.runner.medgemma as medgemma

    doc = medgemma.__doc__ or ""
    assert "HAI-DEF license check required before commercial use" in doc
    assert "never-auto-accept" in doc.lower() or "never auto-accept" in doc.lower()


def test_no_heavy_imports_at_module_level():
    source = Path(__file__).parent.parent / "src" / "twinsight" / "runner" / "medgemma.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    top_level_imports = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.append(node.module.split(".")[0])
    assert "transformers" not in top_level_imports
    assert "vllm" not in top_level_imports
    assert "torch" not in top_level_imports
