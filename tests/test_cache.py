"""Exact-match cache: repeated analysis calls and embeddings are served locally; reply drafts never are."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from review_response.cache import RedisCache, SqliteCache, cache_key, open_cache
from review_response.config import Settings
from review_response.llm import LLMClient
from review_response.schemas import GeneratedResponse


class Pong(BaseModel):
    ok: bool


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value.encode()


@pytest.fixture
def client(monkeypatch) -> LLMClient:
    monkeypatch.setattr("review_response.llm.time.sleep", lambda _: None)
    return LLMClient(Settings(max_retries=3), cache=SqliteCache(), uncached=(GeneratedResponse,))


def test_identical_analysis_calls_hit_the_cache(client: LLMClient, monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(client, "_create", lambda messages, response_format: calls.append(1) or '{"ok": true}')
    assert client.complete_json("sys", "same review", Pong).ok
    assert client.complete_json("sys", "same review", Pong).ok
    assert client.complete_json("sys", "another review", Pong).ok
    assert len(calls) == 2


def test_reply_drafts_are_never_cached(client: LLMClient, monkeypatch) -> None:
    calls: list[int] = []
    draft = '{"response": "Thanks Priya!", "contextual_relevance": 0.9, "reasoning": "x"}'
    monkeypatch.setattr(client, "_create", lambda messages, response_format: calls.append(1) or draft)
    client.complete_json("sys", "same review", GeneratedResponse)
    client.complete_json("sys", "same review", GeneratedResponse)
    assert len(calls) == 2


def test_embeddings_are_cached_per_text(client: LLMClient, monkeypatch) -> None:
    calls: list[str] = []

    class FakeEmbeddings:
        def create(self, model: str, input: str):  # noqa: A002 - mirrors the SDK signature
            calls.append(input)
            return type("R", (), {"data": [type("D", (), {"embedding": [1.0, 0.0]})()]})()

    monkeypatch.setattr(client._client, "embeddings", FakeEmbeddings())
    assert client.embed("Good staff") == client.embed("Good staff") == [1.0, 0.0]
    client.embed("Good  staff")  # different text (two spaces): a miss, by design
    assert calls == ["Good staff", "Good  staff"]


def test_cache_key_covers_model_and_settings() -> None:
    a = LLMClient(Settings(model="gemma3:4b"), cache=SqliteCache())._key("chat", "Pong", {}, [])
    b = LLMClient(Settings(model="qwen2.5:7b"), cache=SqliteCache())._key("chat", "Pong", {}, [])
    c = LLMClient(Settings(model="gemma3:4b", temperature=0.0), cache=SqliteCache())._key("chat", "Pong", {}, [])
    assert len({a, b, c}) == 3
    assert cache_key("x", 1) == cache_key("x", 1)


def test_stale_entry_for_a_changed_schema_is_ignored(client: LLMClient, monkeypatch) -> None:
    class PongV2(BaseModel):
        ok: bool
        detail: str

    key = client._key("chat", "Pong", {}, [{"role": "system", "content": "x"}])
    client._cache.set(key, '{"ok": true}')  # type: ignore[union-attr]
    monkeypatch.setattr(client, "_create", lambda messages, response_format: '{"ok": true, "detail": "fresh"}')
    assert client.complete_json("x", "y", PongV2).detail == "fresh"


def test_redis_backend_and_open_cache(tmp_path) -> None:
    redis = RedisCache("redis://unused", client=FakeRedis())
    redis.set("k", "v")
    assert redis.get("k") == "v" and redis.get("missing") is None
    assert open_cache(None) is None
    sqlite = open_cache(tmp_path / "cache.db")
    sqlite.set("k", "v")  # type: ignore[union-attr]
    assert sqlite.get("k") == "v" and (tmp_path / "cache.db").exists()  # type: ignore[union-attr]


def test_settings_can_switch_the_cache_off(monkeypatch) -> None:
    monkeypatch.setenv("LLM_CACHE_DB", "off")
    assert Settings.from_env().cache_path is None
    monkeypatch.setenv("LLM_CACHE_DB", "custom/x.db")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    settings = Settings.from_env()
    assert settings.cache_path == Path("custom/x.db")  # Path, not str: separators differ on Windows
    assert settings.redis_url.startswith("redis://")
