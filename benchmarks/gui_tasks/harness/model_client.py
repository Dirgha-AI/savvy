"""Model clients for the GUI task benchmark.

``HttpModelClient`` talks to ``serve_vlm.py`` (or any endpoint exposing the
same ``POST /generate`` contract). ``ScriptedPolicy`` replays a fixed list of
replies per task and is used for CPU-only smoke tests of the live GUI loop.

Every client accepts an optional ``history_images`` list (PNG bytes, oldest
first) so the state-aware loop can send the last three screens in one turn;
the current screenshot is always ``image_png`` and is sent last.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request


class ModelError(RuntimeError):
    pass


def _image_parts(history_images, image_png: bytes) -> list[bytes]:
    return list(history_images or []) + [image_png]


class HttpModelClient:
    def __init__(self, base_url: str, model_name: str, timeout: float = 180.0):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.timeout = timeout

    def health(self) -> dict:
        with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96,
                 history_images: list[bytes] | None = None) -> str:
        images = _image_parts(history_images, image_png)
        payload = json.dumps({
            "model": self.model_name,
            "image_b64": base64.b64encode(image_png).decode("ascii"),
            "images_b64": [base64.b64encode(img).decode("ascii") for img in images],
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

    def build_payload(self, image_png: bytes, prompt: str, max_new_tokens: int = 96,
                      history_images: list[bytes] | None = None) -> dict:
        content = []
        for img in _image_parts(history_images, image_png):
            b64 = base64.b64encode(img).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        content.append({"type": "text", "text": prompt})
        return {
            "model": self.model_name,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
            "max_tokens": max_new_tokens,
        }

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96,
                 history_images: list[bytes] | None = None) -> str:
        payload = json.dumps(self.build_payload(image_png, prompt, max_new_tokens,
                                                history_images)).encode("utf-8")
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
    """Replay fixed replies per task id (smoke tests without a model).

    A reply is either a JSON string or an object ``{"reply": "...",
    "repeat_until": "<substring>"}``: the object form repeats ``reply`` until
    the prompt contains the substring (used by the naive dry-run policy to
    model a model that repeats a no-op until the loop's Recovery hint).
    """

    def __init__(self, script: dict[str, list]):
        self.script = {k: list(v) for k, v in script.items()}
        self.task_id: str | None = None
        self.calls: list[dict] = []

    def start_task(self, task_id: str) -> None:
        self.task_id = task_id

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96,
                 history_images: list[bytes] | None = None) -> str:
        self.calls.append({"task": self.task_id, "prompt": prompt,
                           "n_images": 1 + len(history_images or [])})
        replies = self.script.get(self.task_id or "", [])
        if replies:
            head = replies[0]
            if isinstance(head, dict):
                reply = str(head.get("reply", '{"action": "done"}'))
                cond = head.get("repeat_until")
                if cond and cond not in prompt:
                    return reply
                replies.pop(0)
                return reply
            return replies.pop(0)
        return '{"action": "done"}'


class DonePolicy:
    """Always answers done (pipeline sanity check)."""

    def start_task(self, task_id: str) -> None:
        return None

    def generate(self, image_png: bytes, prompt: str, max_new_tokens: int = 96,
                 history_images: list[bytes] | None = None) -> str:
        return '{"action": "done"}'
