"""Provider adapters, tested against fake HTTP responses (no network)."""

import json

import pytest

from text2sql_mcp.agent import SYSTEM
from text2sql_mcp.providers import (
    AnthropicRouter,
    GeminiRouter,
    OpenAIRouter,
    Usage,
    make_router,
    missing_key,
    parse_spec,
    parse_tool_call,
)

CALL = {"tool": "query_metrics", "args": {"metrics": ["revenue"], "group_by": ["region"]}}
CONTEXT = {"metrics": ["revenue"], "dimensions": ["region"]}


class FakeTransport:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def __call__(self, url, body, headers):
        self.requests.append((url, body, headers))
        return self.response


def test_anthropic_request_and_usage():
    fake = FakeTransport(
        {"content": [{"type": "text", "text": json.dumps(CALL)}], "usage": {"input_tokens": 812, "output_tokens": 41}}
    )
    router = AnthropicRouter("claude-sonnet-5-5", api_key="k", transport=fake)
    assert router.route("Revenue by region", CONTEXT) == CALL
    assert router.last_usage == Usage(812, 41)
    assert router.name == "anthropic:claude-sonnet-5-5"
    url, body, headers = fake.requests[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "k" and headers["anthropic-version"] == "2023-06-01"
    assert body["model"] == "claude-sonnet-5-5" and body["system"] == SYSTEM
    assert json.loads(body["messages"][0]["content"]) == {"question": "Revenue by region", "catalog": CONTEXT}


def test_openai_request_and_usage():
    fake = FakeTransport(
        {
            "choices": [{"message": {"role": "assistant", "content": json.dumps(CALL)}}],
            "usage": {"prompt_tokens": 790, "completion_tokens": 120, "total_tokens": 910},
        }
    )
    router = OpenAIRouter("gpt-5", api_key="k", transport=fake)
    assert router.route("Revenue by region", CONTEXT) == CALL
    assert router.last_usage == Usage(790, 120)
    url, body, headers = fake.requests[0]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert headers["authorization"] == "Bearer k"
    assert body["messages"][0] == {"role": "system", "content": SYSTEM}


def test_gemini_request_and_usage_counts_thinking_as_output():
    fake = FakeTransport(
        {
            "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(CALL)}]}}],
            "usageMetadata": {"promptTokenCount": 700, "candidatesTokenCount": 30, "thoughtsTokenCount": 200},
        }
    )
    router = GeminiRouter("gemini-2.5-pro", api_key="k", transport=fake)
    assert router.route("Revenue by region", CONTEXT) == CALL
    assert router.last_usage == Usage(700, 230)
    url, body, headers = fake.requests[0]
    assert url.endswith("/models/gemini-2.5-pro:generateContent")
    assert headers["x-goog-api-key"] == "k"
    assert body["systemInstruction"]["parts"][0]["text"] == SYSTEM


def test_missing_usage_fields_count_as_zero():
    router = AnthropicRouter("m", api_key="k", transport=FakeTransport({"content": []}))
    assert router.route("q", CONTEXT) == {"tool": "none", "args": {}}
    assert router.last_usage == Usage(0, 0)


@pytest.mark.parametrize(
    "text, expected",
    [
        ('Sure: {"tool": "run_sql", "args": {"sql": "SELECT 1"}} done', {"tool": "run_sql", "args": {"sql": "SELECT 1"}}),
        ("no json here", {"tool": "none", "args": {}}),
        ("{not json}", {"tool": "none", "args": {}}),
    ],
)
def test_parse_tool_call(text, expected):
    assert parse_tool_call(text) == expected


def test_specs_and_keys(monkeypatch):
    for env in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    assert parse_spec("openai:gpt-5") == ("openai", "gpt-5")
    assert parse_spec("anthropic") == ("anthropic", None)
    with pytest.raises(ValueError):
        parse_spec("cohere:command")
    assert missing_key("mock") is None
    assert missing_key("openai:gpt-5") == "OPENAI_API_KEY"
    assert missing_key("gemini:gemini-2.5-pro") == "GEMINI_API_KEY or GOOGLE_API_KEY"
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    assert missing_key("gemini:gemini-2.5-pro") is None
    assert make_router("mock").name == "mock"
    assert make_router("gemini:gemini-2.5-flash").name == "gemini:gemini-2.5-flash"
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        make_router("anthropic:claude-sonnet-5-5").route("q", CONTEXT)
