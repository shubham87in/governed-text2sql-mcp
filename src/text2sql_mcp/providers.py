"""LLM provider adapters behind the agent's `Router` interface.

Every adapter sends the same system prompt and user message (question + catalog), parses the
same JSON tool call, and records the token usage the provider reports in `last_usage`, so the
model-comparison runner can price a run without provider-specific code.

Adapters use only the standard library (`urllib`). The HTTP call goes through `transport`, which
tests replace with a fake, so nothing here needs the network to be unit-tested.

A router is chosen by a spec string: `mock`, `anthropic[:model]`, `openai[:model]`, `gemini[:model]`.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .agent import SYSTEM, MockRouter, Router

Transport = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


def http_post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data: dict[str, Any] = json.load(resp)
    return data


def parse_tool_call(text: str) -> dict[str, Any]:
    """Pull the JSON tool call out of a model reply; anything unparseable becomes a no-op call."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {"tool": "none", "args": {}}
    try:
        call = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"tool": "none", "args": {}}
    return call if isinstance(call, dict) else {"tool": "none", "args": {}}


def _user_message(question: str, context: dict[str, Any]) -> str:
    return json.dumps({"question": question, "catalog": context})


class _HTTPRouter:
    provider = ""
    key_envs: tuple[str, ...] = ()
    model_env = ""
    default_model = ""

    def __init__(self, model: str | None = None, api_key: str | None = None, transport: Transport | None = None):
        self.model = model or os.environ.get(self.model_env) or self.default_model
        self.name = f"{self.provider}:{self.model}"
        self._api_key = api_key
        self._transport = transport or http_post_json
        self.last_usage = Usage()

    @classmethod
    def find_key(cls) -> str | None:
        return next((os.environ[e] for e in cls.key_envs if os.environ.get(e)), None)

    @property
    def api_key(self) -> str:
        key = self._api_key or self.find_key()
        if not key:
            raise RuntimeError(f"{self.provider}: set {' or '.join(self.key_envs)}")
        return key

    def route(self, question: str, context: dict[str, Any]) -> dict[str, Any]:
        url, body, headers = self._request(_user_message(question, context))
        data = self._transport(url, body, headers)
        self.last_usage = self._usage(data)
        return parse_tool_call(self._text(data))

    def _request(self, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        raise NotImplementedError

    def _text(self, data: dict[str, Any]) -> str:
        raise NotImplementedError

    def _usage(self, data: dict[str, Any]) -> Usage:
        raise NotImplementedError


class AnthropicRouter(_HTTPRouter):
    """Anthropic Messages API. Usage: `usage.input_tokens` / `usage.output_tokens`."""

    provider = "anthropic"
    key_envs = ("ANTHROPIC_API_KEY",)
    model_env = "ANTHROPIC_MODEL"
    default_model = "claude-sonnet-5-5"

    def _request(self, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "model": self.model,
            "max_tokens": 1000,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": user}],
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        return "https://api.anthropic.com/v1/messages", body, headers

    def _text(self, data: dict[str, Any]) -> str:
        return "".join(b.get("text", "") for b in data.get("content", []))

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usage") or {}
        # No prompt caching is requested, so input_tokens is the whole billed input.
        return Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0))


class OpenAIRouter(_HTTPRouter):
    """OpenAI Chat Completions. Usage: `usage.prompt_tokens` / `usage.completion_tokens` (incl. reasoning)."""

    provider = "openai"
    key_envs = ("OPENAI_API_KEY",)
    model_env = "OPENAI_MODEL"
    default_model = "gpt-5"

    def _request(self, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        return "https://api.openai.com/v1/chat/completions", body, {"authorization": f"Bearer {self.api_key}"}

    def _text(self, data: dict[str, Any]) -> str:
        choices = data.get("choices") or [{}]
        return str((choices[0].get("message") or {}).get("content") or "")

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usage") or {}
        return Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))


class GeminiRouter(_HTTPRouter):
    """Gemini generateContent. Usage: `usageMetadata.promptTokenCount` / `candidatesTokenCount` + `thoughtsTokenCount`."""

    provider = "gemini"
    key_envs = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    model_env = "GEMINI_MODEL"
    default_model = "gemini-2.5-pro"

    def _request(self, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        return url, body, {"x-goog-api-key": self.api_key}

    def _text(self, data: dict[str, Any]) -> str:
        candidates = data.get("candidates") or [{}]
        parts = (candidates[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts)

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usageMetadata") or {}
        # Thinking tokens are billed at the output rate.
        out = int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)
        return Usage(int(u.get("promptTokenCount") or 0), out)


PROVIDERS: dict[str, type[_HTTPRouter]] = {
    "anthropic": AnthropicRouter,
    "openai": OpenAIRouter,
    "gemini": GeminiRouter,
}

# Backwards-compatible name used before the provider adapters existed.
ClaudeRouter = AnthropicRouter


def parse_spec(spec: str) -> tuple[str, str | None]:
    provider, _, model = spec.strip().partition(":")
    provider = provider.lower()
    if provider != "mock" and provider not in PROVIDERS:
        raise ValueError(f"Unknown provider {provider!r}; use mock, {', '.join(PROVIDERS)}")
    return provider, model or None


def missing_key(spec: str) -> str | None:
    """The env var(s) a spec needs but doesn't have, or None if it can run here."""
    provider, _ = parse_spec(spec)
    if provider == "mock":
        return None
    cls = PROVIDERS[provider]
    return None if cls.find_key() else " or ".join(cls.key_envs)


def make_router(spec: str, transport: Transport | None = None) -> Router:
    provider, model = parse_spec(spec)
    if provider == "mock":
        return MockRouter()
    return PROVIDERS[provider](model, transport=transport)
