"""Exact-match cache for model calls: SQLite by default, Redis when ``REDIS_URL`` is set.

Why exact-match and not semantic: with ``nomic-embed-text``, "Staff were helpful" and "Staff were not helpful"
score 0.90 cosine, *higher* than "Good" and "Good!" (0.85). Any similarity threshold loose enough to merge the
second pair would also serve a negated review its opposite's cached classification. So a cache hit requires
the same model, settings and prompt text. Reply generation is never cached at all: every draft must be fresh
for the uniqueness requirement, so the client is told which schemas to bypass.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Protocol


class CompletionCache(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str) -> None: ...


def cache_key(*parts: object) -> str:
    """Stable key over everything that determines the answer (model, settings, prompts, schema)."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


class SqliteCache:
    """Zero-dependency cache in a local SQLite file (``:memory:`` for tests)."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, created_at REAL NOT NULL)")
        self._db.commit()

    def get(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM cache WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO cache (key, value, created_at) VALUES (?, ?, ?)", [key, value, time.time()])
        self._db.commit()

    def __len__(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM cache").fetchone()[0])


class RedisCache:
    """Shared cache for several workers or machines. Needs the ``redis`` package; keys expire after ``ttl_seconds``."""

    def __init__(self, url: str, prefix: str = "llm-cache:", ttl_seconds: int | None = 7 * 24 * 3600, client: object | None = None) -> None:
        if client is None:
            import redis  # imported here so the package is only needed when Redis is actually configured

            client = redis.Redis.from_url(url)
        self._client, self._prefix, self._ttl = client, prefix, ttl_seconds

    def get(self, key: str) -> str | None:
        value = self._client.get(self._prefix + key)  # type: ignore[attr-defined]
        return value.decode() if isinstance(value, bytes) else value

    def set(self, key: str, value: str) -> None:
        self._client.set(self._prefix + key, value, ex=self._ttl)  # type: ignore[attr-defined]


def open_cache(cache_path: Path | None, redis_url: str = "") -> CompletionCache | None:
    """Redis when configured, else the SQLite file, else no cache (``LLM_CACHE_DB=off``)."""
    if redis_url:
        return RedisCache(redis_url)
    return SqliteCache(cache_path) if cache_path else None
