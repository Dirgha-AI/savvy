"""Planner over streamed provider output: transport plug + line-command loop.

The planner proposes one command per line, and each line executes as its
newline arrives, so a slow model still acts early. Core stays stdlib-only:
`Transport` is a Protocol, `UrllibSSETransport` is the explicit OpenAI-
compatible adapter (no vendor SDKs), and tests inject a scripted fake.
Fail closed: a transport error or an empty plan becomes `PlannerError`.
"""
from __future__ import annotations

import json
import urllib.request
from collections.abc import Iterator
from typing import Protocol

from .grammar import LineParser, ParsedCommand
from .privacy import known_secret_values, redact_for_model
from .providers import parse_provider


class PlannerError(RuntimeError):
    """Fail-closed planner failure: transport error or empty plan."""


class Transport(Protocol):
    """A streaming chat-completions transport (vendor SDKs stay out of core)."""

    def stream(self, messages: list[dict], model: str) -> Iterator[str]:
        ...  # pragma: no cover - protocol


class UrllibSSETransport:
    """OpenAI-compatible `/chat/completions` SSE streaming over stdlib urllib.

    Constructed explicitly (`UrllibSSETransport(base_url, api_key=...)`) by
    embeddings that opt into network I/O; core and tests never instantiate it.
    """

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    @staticmethod
    def _model_id(model: str) -> str:
        # LinePlanner carries the full `vendor:model` spec; the API wants the id.
        return model.split(":", 1)[1] if ":" in model else model

    def stream(self, messages: list[dict], model: str) -> Iterator[str]:
        payload = json.dumps({
            "model": self._model_id(model),
            "messages": messages,
            "stream": True,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    return
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "error" in event:
                    raise RuntimeError(f"provider error: {event['error']}")
                choices = event.get("choices") or []
                if not choices:
                    continue
                content = (choices[0].get("delta") or {}).get("content")
                if content:
                    yield content


def _provider_label(model: str) -> str:
    try:
        return parse_provider(model).vendor
    except ValueError:
        return model or "transport"


class LinePlanner:
    """Streams a transport through `LineParser`, one command per completed line."""

    def __init__(self, transport: Transport, model: str, system_prompt: str,
                 parser: LineParser | None = None, element_ids: set[int] | None = None,
                 secrets: object | None = None):
        self.transport = transport
        self.model = model
        self.system_prompt = system_prompt
        self.parser = parser if parser is not None else LineParser(element_ids=element_ids)
        self.secrets = secrets
        self.last_raw = ""
        self.command_count = 0

    def plan(self, intent: str, context: str = "",
             allow_empty: bool = False) -> Iterator[ParsedCommand]:
        values = known_secret_values(self.secrets)
        user = intent if not context else f"{intent}\n\nContext:\n{context}"
        messages = [
            {"role": "system", "content": redact_for_model(self.system_prompt, secrets=values)},
            {"role": "user", "content": redact_for_model(user, secrets=values)},
        ]
        self.last_raw = ""
        self.command_count = 0
        try:
            for chunk in self.transport.stream(messages, self.model):
                if not chunk:
                    continue
                self.last_raw += chunk
                for command in self.parser.feed(chunk):
                    self.command_count += 1
                    yield command
        except PlannerError:
            raise
        except Exception as exc:  # fail closed: any transport failure is a PlannerError
            detail = redact_for_model(str(exc), secrets=values)
            raise PlannerError(
                f"planner transport error ({_provider_label(self.model)}): {detail}") from exc
        for command in self.parser.flush():
            self.command_count += 1
            yield command
        if self.command_count == 0 and not allow_empty:
            raise PlannerError("empty plan")


def build_plan_prompt(intent: str, skills: str = "",
                      elements: set[int] | None = None,
                      secrets: object | None = None) -> str:
    """Planner prompt: intent + optional skills + grammar one-liner + element hint.

    Secret values known to ``secrets`` (vault or iterable) are scrubbed;
    ``{{secret:name}}`` handles are left intact for the actuator boundary.
    """
    values = known_secret_values(secrets)
    safe_intent = redact_for_model(intent, secrets=values)
    safe_skills = redact_for_model(skills, secrets=values) if skills else ""
    lines = [
        "You are Savvy's planner. Reply with one command per line; each line runs as its newline arrives.",
        f"Intent: {safe_intent}",
        "Grammar: one command per line as `verb args` "
        "(e.g. `click 10 20`, `type hello`, `press #3`, `say done`).",
    ]
    if skills:
        lines.append("Skills available:")
        lines.append(safe_skills)
    if elements:
        ids = ", ".join(f"#{e}" for e in sorted(elements))
        lines.append(f"Element table: {ids}. `press/type/focus #N` is valid only for these ids.")
    return "\n".join(lines)
