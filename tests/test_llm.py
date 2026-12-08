"""LLM client behaviour with simulated API responses (no network)."""

import json

import httpx
import pytest
from openai import APIConnectionError, AuthenticationError, BadRequestError, InternalServerError, RateLimitError
from pydantic import BaseModel

from review_response.config import Settings
from review_response.llm import LLMClient, LLMError, compact_schema, example_from_schema, extract_json, is_retryable


class Pong(BaseModel):
    ok: bool


def _status_error(cls, code: int):
    response = httpx.Response(code, request=httpx.Request("POST", "http://test/v1/chat/completions"))
    return cls("simulated", response=response, body=None)


def _raise(exc):
    raise exc


@pytest.fixture
def client(monkeypatch) -> LLMClient:
    monkeypatch.setattr("review_response.llm.time.sleep", lambda _: None)
    return LLMClient(Settings(max_retries=3))


def test_retry_classification() -> None:
    assert is_retryable(APIConnectionError(request=httpx.Request("POST", "http://test")))
    assert is_retryable(_status_error(RateLimitError, 429))
    assert is_retryable(_status_error(InternalServerError, 503))
    assert not is_retryable(_status_error(AuthenticationError, 401))


def test_non_retryable_error_fails_immediately(client: LLMClient, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(client, "_chat", lambda messages, *_: calls.append(1) or _raise(_status_error(AuthenticationError, 401)))
    with pytest.raises(LLMError, match="request rejected"):
        client.complete_json("sys", "user", Pong)
    assert len(calls) == 1


def test_transient_errors_are_retried_then_reported(client: LLMClient, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(client, "_chat", lambda messages, *_: calls.append(1) or _raise(_status_error(InternalServerError, 502)))
    with pytest.raises(LLMError, match="failed after 3 attempts"):
        client.complete_json("sys", "user", Pong)
    assert len(calls) == 3


def test_embedding_errors_follow_the_same_policy(client: LLMClient, monkeypatch) -> None:
    calls = []

    class FakeEmbeddings:
        def create(self, **kwargs):
            calls.append(kwargs["model"])
            raise _status_error(AuthenticationError, 401)

    monkeypatch.setattr(client._client, "embeddings", FakeEmbeddings())
    with pytest.raises(LLMError, match="request rejected"):
        client.embed("text")
    assert calls == [client.model_name]


def test_invalid_json_is_corrected_on_retry(client: LLMClient, monkeypatch) -> None:
    replies = iter(["not json at all", '```json\n{"ok": "maybe"}\n```', '{"ok": true}'])
    seen_messages = []
    monkeypatch.setattr(client, "_chat", lambda messages, *_: seen_messages.append(list(messages)) or next(replies))
    assert client.complete_json("sys", "user", Pong).ok is True
    assert len(seen_messages) == 3 and "not valid" in seen_messages[-1][-1]["content"]


def test_extract_json_tolerates_chatter() -> None:
    assert extract_json('Sure! {"a": {"b": 1}} hope this helps') == '{"a": {"b": 1}}'
    with pytest.raises(ValueError):
        extract_json("no braces here")


def test_settings_validation() -> None:
    with pytest.raises(ValueError, match="LLM_MAX_RETRIES"):
        Settings(max_retries=0)


def test_schema_enforcement_is_requested_then_falls_back_when_rejected(client: LLMClient, monkeypatch) -> None:
    client._schema_enforced = True  # LLM_JSON_MODE=schema
    formats = []

    def create(messages, response_format):
        formats.append(response_format["type"])
        if response_format["type"] == "json_schema":
            raise _status_error(BadRequestError, 400)
        return '{"ok": true}'

    monkeypatch.setattr(client, "_create", create)
    assert client.complete_json("sys", "user", Pong).ok is True
    assert client.complete_json("sys", "user", Pong).ok is True
    assert formats == ["json_schema", "json_object", "json_object"]  # fallback remembered for the session


def test_schema_enforcement_passes_the_model_schema(client: LLMClient, monkeypatch) -> None:
    client._schema_enforced = True  # LLM_JSON_MODE=schema
    seen = []
    monkeypatch.setattr(client, "_create", lambda messages, response_format: seen.append(response_format) or '{"ok": true}')
    client.complete_json("sys", "user", Pong)
    assert seen[0]["type"] == "json_schema" and seen[0]["json_schema"]["name"] == "Pong"
    assert seen[0]["json_schema"]["schema"]["properties"] == {"ok": {"type": "boolean"}}  # titles stripped


def test_compact_schema_strips_titles_only() -> None:
    schema = {"title": "X", "properties": {"a": {"title": "A", "type": "string", "description": "keep"}}, "items": [{"title": "t"}]}
    assert compact_schema(schema) == {"properties": {"a": {"type": "string", "description": "keep"}}, "items": [{}]}


def test_default_json_mode_is_json_object_with_a_token_cap(monkeypatch) -> None:
    client = LLMClient(Settings())
    seen = {}

    class FakeCompletions:
        def create(self, **kwargs):
            seen.update(kwargs)
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": '{"ok": true}'})()})()]})()

    monkeypatch.setattr(client._client.chat, "completions", FakeCompletions())
    assert client.complete_json("sys", "user", Pong).ok is True
    assert seen["response_format"] == {"type": "json_object"} and seen["max_tokens"] == 1024
    assert LLMClient(Settings(json_mode="schema"))._schema_enforced is True
    with pytest.raises(ValueError):
        Settings(json_mode="grammar")
    with pytest.raises(ValueError):
        Settings(max_tokens=0)


def test_extract_json_repairs_typographic_quotes_used_as_delimiters() -> None:
    broken = '{"response": "We’re glad you came, Arun.", "contextual_relevance": 1.0, "reasoning": "Warm and specific.”}'
    assert json.loads(extract_json(broken))["reasoning"] == "Warm and specific."
    nested = '{“a”: “x”, "b": "He said “hi” to us", "c": [“y”]}'
    assert json.loads(extract_json(nested)) == {"a": "x", "b": "He said “hi” to us", "c": ["y"]}
    assert extract_json('{"a": "already fine”"}') == '{"a": "already fine”"}'  # valid JSON is returned untouched


def test_example_from_schema_builds_a_placeholder_instance() -> None:
    class Inner(BaseModel):
        flag: bool = False

    class Outer(BaseModel):
        text: str
        score: float
        items: list[str]
        inner: Inner
        mode: str | None = None

    example = example_from_schema(compact_schema(Outer.model_json_schema()))
    assert example == {"text": "<text>", "score": 0, "items": ["<text>"], "inner": {"flag": False}, "mode": "<text>"}


def test_prompt_shows_the_shape_and_corrections_repeat_it(client: LLMClient, monkeypatch) -> None:
    replies = iter(['{"properties": {"ok": {"type": "boolean"}}}', '{"ok": true}'])
    seen = []
    monkeypatch.setattr(client, "_chat", lambda messages, *_: seen.append(list(messages)) or next(replies))
    assert client.complete_json("sys", "user", Pong).ok is True
    assert 'exactly this shape' in seen[0][0]["content"] and '{"ok": false}' in seen[0][0]["content"]
    assert 'shaped like:\n{"ok": false}' in seen[-1][-1]["content"]
