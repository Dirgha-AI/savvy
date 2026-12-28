"""MedGemma candidate extractor (T4 spike) -- UNCONFIRMED candidates only.

License and acceptance policy (read before any use):

* HAI-DEF license check required before commercial use. MedGemma is released
  under Google's HAI-DEF terms, not under this repository's Apache-2.0
  license. Verify the current HAI-DEF license terms and your eligibility
  before any commercial use; this module grants no rights to the model.
* Never-auto-accept policy: every value returned here is an UNCONFIRMED
  candidate (``status: "UNCONFIRMED"``, ``confirmed: False``). A candidate
  is never auto-accepted as a reading of a medicine strip. A human must
  confirm or correct it before it is used for anything. Do not wire this
  provider into any path that dispenses, prescribes, purchases, or records
  a medication from its output alone.

The provider is env-gated and disabled by default (see ``is_enabled``).
Heavy optional dependencies (transformers / vLLM) are imported only inside
the default-transport function, never at module import time, and no model
is downloaded by importing this module or by running the tests, which
inject a fake transport instead.
"""

from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

DEFAULT_MODEL_ID = "google/medgemma-4b-it"
MODEL_ENV = "MEDGEMMA_MODEL_ID"
ENABLED_ENV = "MEDGEMMA_ENABLED"
_TRUTHY = {"1", "true", "yes", "on"}

# Live Cerebellum transport (opt-in, env-gated). The endpoint expects the
# short deployment name, not the Hugging Face ``google/`` id.
CEREBELLUM_API_KEY_ENV = "CEREBELLUM_API_KEY"
CEREBELLUM_MODEL_ENV = "CEREBELLUM_MODEL_ID"
CEREBELLUM_ENDPOINT = "https://api.cerebellumlabs.ai/v1/chat/completions"
DEFAULT_CEREBELLUM_MODEL_ID = "medgemma-4b-it"

PROMPT = (
    "Read the medicine strip in this image. Reply with JSON only, "
    'for example {"name": "Paracetamol", "strength": "500mg", '
    '"confidence": 0.0}. Use the name and strength exactly as printed.'
)

# Transport protocol: (image_bytes, model_id, prompt) -> mapping | list | str.
# Tests inject a fake callable; production uses the lazy default transport.
Transport = Callable[[bytes, str, str], object]


class ProviderDisabled(RuntimeError):
    """Raised when predict() is called while the env gate is off."""


class CandidateError(ValueError):
    """Raised when a transport returns something that is not a well-formed
    candidate. Malformed model output is an error, never a silent guess."""


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def resolve_model_id(environ: Mapping[str, str] | None = None,
                     model_id: str | None = None) -> str:
    """Explicit argument, else $MEDGEMMA_MODEL_ID, else the default model."""
    if model_id and model_id.strip():
        return model_id.strip()
    env_model = (_env(environ).get(MODEL_ENV) or "").strip()
    return env_model or DEFAULT_MODEL_ID


def is_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Env gate: enabled iff $MEDGEMMA_ENABLED is truthy,
    $MEDGEMMA_MODEL_ID is explicitly set, or $CEREBELLUM_API_KEY is
    present (which selects the live Cerebellum transport). Unset
    environment means off."""
    env = _env(environ)
    if (env.get(ENABLED_ENV) or "").strip().lower() in _TRUTHY:
        return True
    if (env.get(MODEL_ENV) or "").strip():
        return True
    return bool((env.get(CEREBELLUM_API_KEY_ENV) or "").strip())


def _cerebellum_model_id(model_id: str, environ: Mapping[str, str]) -> str:
    """Deployment model id for the Cerebellum endpoint: the explicit
    $CEREBELLUM_MODEL_ID wins, then a non-Google ``model_id`` argument,
    then ``medgemma-4b-it`` (a ``google/`` prefix is stripped)."""
    env_model = (environ.get(CEREBELLUM_MODEL_ENV) or "").strip()
    if env_model:
        return env_model
    candidate = (model_id or "").strip()
    if candidate.startswith("google/"):
        candidate = candidate[len("google/"):]
    return candidate or DEFAULT_CEREBELLUM_MODEL_ID


def cerebellum_transport(image_bytes: bytes, model_id: str, prompt: str,
                         environ: Mapping[str, str] | None = None) -> str:
    """Live Cerebellum transport (stdlib ``urllib`` only, no SDK).

    Env-gated: requires ``$CEREBELLUM_API_KEY`` and never logs it. The
    deployment model defaults to ``medgemma-4b-it`` and can be overridden
    with ``$CEREBELLUM_MODEL_ID``. Returns ``choices[0].message.content``
    verbatim so the existing candidate parser handles the JSON. License
    and acceptance policy unchanged: HAI-DEF license check required
    before commercial use, and every result stays an UNCONFIRMED
    candidate -- never auto-accept (see the module docstring).
    """
    env = _env(environ)
    api_key = (env.get(CEREBELLUM_API_KEY_ENV) or "").strip()
    if not api_key:
        raise ProviderDisabled(
            "Cerebellum transport is disabled: set "
            f"{CEREBELLUM_API_KEY_ENV} to enable it")
    payload = {
        "model": _cerebellum_model_id(model_id, env),
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64,"
                       + base64.b64encode(image_bytes).decode("ascii")}},
        ]}],
        "max_tokens": 128,
    }
    request = urllib.request.Request(
        CEREBELLUM_ENDPOINT, data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(
            f"Cerebellum transport HTTP {exc.code}: {detail}") from exc
    try:
        parsed = json.loads(body)
        content = parsed["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise CandidateError(
            "Cerebellum transport returned no "
            f"choices[0].message.content: {body[:500]!r}") from exc
    if not isinstance(content, str):
        raise CandidateError(
            f"Cerebellum content is not a string: {content!r}")
    return content


def _default_transport(image_bytes: bytes, model_id: str, prompt: str) -> str:
    """Lazy transformers transport. Imported here, inside the function, so
    importing this module (and running tests with a fake transport) never
    requires -- or downloads -- a model. Only reached when the provider is
    enabled and no transport was injected."""
    try:
        import torch  # noqa: F401  (required by transformers below)
        from PIL import Image
        from transformers import AutoModelForImageTextToText, AutoProcessor
    except ImportError as exc:
        raise RuntimeError(
            "MedGemma default transport needs optional dependencies: "
            "install transformers (+ torch) or vLLM, or inject a transport "
            f"callable. Original error: {exc}"
        ) from exc
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    processor = AutoProcessor.from_pretrained(model_id)
    model = AutoModelForImageTextToText.from_pretrained(model_id)
    inputs = processor(text=prompt, images=image, return_tensors="pt")
    generated = model.generate(**inputs, max_new_tokens=128)
    output = processor.batch_decode(generated, skip_special_tokens=True)
    return output[0] if output else ""


def _as_mapping_list(raw: object) -> list[Mapping]:
    """Normalize transport output: mapping, {"candidates": [...]}, list of
    mappings, or a JSON string of any of those."""
    if isinstance(raw, str):
        text = raw.strip()
        # Tolerate a fenced ```json block or leading prose around the JSON.
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end <= start:
                raise CandidateError(f"transport returned non-JSON text: {raw!r}")
            try:
                raw = json.loads(text[start:end + 1])
            except json.JSONDecodeError as exc:
                raise CandidateError(f"transport returned unparseable text: {raw!r}") from exc
    if isinstance(raw, Mapping):
        candidates = raw.get("candidates")
        if candidates is None:
            return [raw]
        raw = candidates
    if isinstance(raw, (list, tuple)):
        items = [r for r in raw if isinstance(r, Mapping)]
        if len(items) != len(raw):
            raise CandidateError(f"candidate list contains non-mappings: {raw!r}")
        return items
    raise CandidateError(f"transport returned unsupported type {type(raw).__name__}: {raw!r}")


def _normalize(candidate: Mapping, model_id: str) -> dict:
    name = candidate.get("name")
    strength = candidate.get("strength")
    confidence = candidate.get("confidence", 0.0)
    if not isinstance(name, str) or not name.strip():
        raise CandidateError(f"candidate missing a medicine name: {dict(candidate)!r}")
    if not isinstance(strength, str) or not strength.strip():
        raise CandidateError(f"candidate missing a strength: {dict(candidate)!r}")
    try:
        confidence = float(confidence)
    except (TypeError, ValueError) as exc:
        raise CandidateError(f"candidate confidence is not numeric: {confidence!r}") from exc
    if not 0.0 <= confidence <= 1.0:
        raise CandidateError(f"candidate confidence out of [0, 1]: {confidence!r}")
    return {
        "name": name.strip(),
        "strength": strength.strip(),
        "confidence": confidence,
        "status": "UNCONFIRMED",
        "confirmed": False,
        "model_id": model_id,
    }


def _image_bytes(image: bytes | bytearray | Path | str) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


class MedGemmaProvider:
    """Env-gated MedGemma extractor returning UNCONFIRMED candidates.

    ``transport`` is injectable for tests: a callable
    ``(image_bytes, model_id, prompt) -> mapping | list | str``. When it is
    None the lazy transformers default transport is used -- but only after
    the env gate passes, so a disabled provider never imports heavy deps
    or touches a model.
    """

    def __init__(self, model_id: str | None = None, transport: Transport | None = None,
                 environ: Mapping[str, str] | None = None,
                 enabled: bool | None = None):
        self._environ = environ
        self._enabled_override = enabled
        # Resolved eagerly (string only, no model load) so tests and callers
        # can inspect which model would be used.
        self.model_id = resolve_model_id(environ, model_id)
        self.transport = transport

    @property
    def enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return is_enabled(self._environ)

    def available(self) -> bool:
        return self.enabled

    def predict_candidates(self, image: bytes | bytearray | Path | str,
                           prompt: str = PROMPT) -> list[dict]:
        """All UNCONFIRMED candidates from one call. Raises
        ``ProviderDisabled`` when the env gate is off (transport untouched)."""
        if not self.enabled:
            raise ProviderDisabled(
                "MedGemma provider is disabled: set MEDGEMMA_ENABLED=1 "
                f"(and optionally {MODEL_ENV}) to enable it")
        if self.transport is not None:
            transport = self.transport
        elif (_env(self._environ).get(CEREBELLUM_API_KEY_ENV) or "").strip():
            def transport(image_bytes: bytes, model_id: str, prompt: str) -> str:
                return cerebellum_transport(
                    image_bytes, model_id, prompt, environ=self._environ)
        else:
            transport = _default_transport
        raw = transport(_image_bytes(image), self.model_id, prompt)
        return [_normalize(c, self.model_id) for c in _as_mapping_list(raw)]

    def predict(self, image: bytes | bytearray | Path | str,
                prompt: str = PROMPT) -> dict:
        """The first UNCONFIRMED candidate. Still never auto-accepted:
        ``confirmed`` stays False until a human confirms it."""
        candidates = self.predict_candidates(image, prompt)
        if not candidates:
            raise CandidateError("transport returned no candidates")
        return candidates[0]

    # Aliases matching the extractor role.
    extract = predict
    extract_candidates = predict_candidates


def predict_candidate(image: bytes | bytearray | Path | str,
                      transport: Transport | None = None,
                      model_id: str | None = None,
                      environ: Mapping[str, str] | None = None) -> dict:
    """Convenience one-shot: build a provider and return its first candidate."""
    return MedGemmaProvider(model_id=model_id, transport=transport,
                            environ=environ).predict(image)


__all__ = [
    "CEREBELLUM_API_KEY_ENV",
    "CEREBELLUM_ENDPOINT",
    "CEREBELLUM_MODEL_ENV",
    "DEFAULT_CEREBELLUM_MODEL_ID",
    "DEFAULT_MODEL_ID",
    "ENABLED_ENV",
    "MODEL_ENV",
    "PROMPT",
    "CandidateError",
    "MedGemmaProvider",
    "ProviderDisabled",
    "Transport",
    "cerebellum_transport",
    "is_enabled",
    "predict_candidate",
    "resolve_model_id",
]
