"""Model clients for the GUI task benchmark.

``HttpModelClient`` talks to ``serve_vlm.py`` (or any endpoint exposing the
same ``POST /generate`` contract). ``ScriptedPolicy`` replays a fixed list of
replies per task and is used for CPU-only smoke tests of the live GUI loop.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request


class ModelError(RuntimeError):
    pass


class HttpModelClient:
    def __init__(self, base_url: str, model_name: str, timeout: float = 180.0):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.timeout = timeout

    def health(self) -> dict:
        with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96) -> str:
        payload = json.dumps({
            "model": self.model_name,
            "image_b64": base64.b64encode(image_png).decode("ascii"),
            "prompt": prompt,
            "max_new_tokens": max_new_tokens,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/generate", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise ModelError(f"model server HTTP {exc.code}: {detail}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ModelError(f"model server error: {exc}") from exc
        if "text" not in body:
            raise ModelError(f"model server reply missing 'text': {body!r}")
        return str(body["text"])


class OpenAIClient:
    """OpenAI-compatible chat-completions client (llama-server, vLLM)."""

    def __init__(self, base_url: str, model_name: str, timeout: float = 180.0):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.timeout = timeout

    def health(self) -> dict:
        try:
            with urllib.request.urlopen(f"{self.base_url}/models", timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {"ok": True, "models": [m.get("id") for m in data.get("data", [])]}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96) -> str:
        b64 = base64.b64encode(image_png).decode("ascii")
        payload = json.dumps({
            "model": self.model_name,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    {"type": "text", "text": prompt},
                ],
            }],
            "temperature": 0,
            "max_tokens": max_new_tokens,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise ModelError(f"model server HTTP {exc.code}: {detail}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ModelError(f"model server error: {exc}") from exc
        try:
            content = body["choices"][0]["message"]["content"]
        except Exception as exc:  # noqa: BLE001
            raise ModelError(f"unexpected chat completion reply: {str(body)[:300]}") from exc
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return str(content)


class ScriptedPolicy:
    """Replay fixed replies per task id (smoke tests without a model)."""

    def __init__(self, script: dict[str, list[str]]):
        self.script = {k: list(v) for k, v in script.items()}
        self.task_id: str | None = None

    def start_task(self, task_id: str) -> None:
        self.task_id = task_id

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96) -> str:
        replies = self.script.get(self.task_id or "", [])
        if replies:
            return replies.pop(0)
        return '{"action": "done"}'


class DonePolicy:
    """Always answers done (pipeline sanity check)."""

    def start_task(self, task_id: str) -> None:
        return None

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96) -> str:
        return '{"action": "done"}'
