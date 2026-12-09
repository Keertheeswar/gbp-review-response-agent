"""Runtime settings (.env) and behavioural configuration (config/settings.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_PATH = PACKAGE_ROOT / "data" / "cache.db"
DEFAULT_BRANDS_PATH = PACKAGE_ROOT / "config" / "brands.yaml"
DEFAULT_SETTINGS_PATH = PACKAGE_ROOT / "config" / "settings.yaml"
DEFAULT_GOLDEN_PATH = PACKAGE_ROOT / "eval" / "golden.yaml"
DEFAULT_DB_PATH = PACKAGE_ROOT / "data" / "history.db"


@dataclass(frozen=True)
class Settings:
    """Connection settings for an OpenAI-compatible endpoint (Ollama by default) and integrations."""

    base_url: str = "http://localhost:11434/v1"
    api_key: str = "ollama"
    model: str = "gemma3:4b"
    embedding_model: str = "nomic-embed-text"
    timeout_seconds: float = 600.0  # a 7B model on CPU can need several minutes per call
    max_retries: int = 3
    max_tokens: int = 1024  # hard cap per completion: stops a model that fails to close its JSON from running for minutes
    json_mode: str = "object"  # "object": response_format=json_object (default); "schema": grammar-enforced json_schema
    temperature: float = 0.7  # higher than an analysis task: variety is a requirement here
    cache_path: Path | None = DEFAULT_CACHE_PATH  # exact-match cache of analysis calls and embeddings; None = off
    redis_url: str = ""  # shared cache for several workers (REDIS_URL); the SQLite file is used when empty
    db_path: Path = DEFAULT_DB_PATH
    gbp_access_token: str = ""

    def __post_init__(self) -> None:
        if self.max_retries < 1:
            raise ValueError("LLM_MAX_RETRIES must be at least 1")
        if self.timeout_seconds <= 0:
            raise ValueError("LLM_TIMEOUT_SECONDS must be positive")
        if self.max_tokens <= 0:
            raise ValueError("LLM_MAX_TOKENS must be positive")
        if self.json_mode not in ("object", "schema"):
            raise ValueError("LLM_JSON_MODE must be 'object' or 'schema'")

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> Settings:
        load_dotenv(env_file)
        return cls(
            base_url=os.getenv("LLM_BASE_URL", cls.base_url),
            api_key=os.getenv("LLM_API_KEY", cls.api_key),
            model=os.getenv("LLM_MODEL", cls.model),
            embedding_model=os.getenv("LLM_EMBEDDING_MODEL", cls.embedding_model),
            timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", cls.timeout_seconds)),
            max_retries=int(os.getenv("LLM_MAX_RETRIES", cls.max_retries)),
            max_tokens=int(os.getenv("LLM_MAX_TOKENS", cls.max_tokens)),
            json_mode=os.getenv("LLM_JSON_MODE", cls.json_mode).strip().lower(),
            temperature=float(os.getenv("LLM_TEMPERATURE", cls.temperature)),
            cache_path=None if os.getenv("LLM_CACHE_DB", "").lower() == "off" else Path(os.getenv("LLM_CACHE_DB", str(cls.cache_path))),
            redis_url=os.getenv("REDIS_URL", ""),
            db_path=Path(os.getenv("HISTORY_DB", str(cls.db_path))),
            gbp_access_token=os.getenv("GBP_ACCESS_TOKEN", ""),
        )


@dataclass(frozen=True)
class EngineConfig:
    """Tunable behaviour of the generation pipeline (config/settings.yaml)."""

    uniqueness_threshold: float = 0.6  # max allowed combined similarity (cosine + phrase overlap) to any previous response
    lexical_weight: float = 0.5  # share of the combined similarity that comes from phrase overlap (0 = cosine only)
    max_regenerations: int = 3  # extra attempts when a response is too similar or fails a guardrail
    history_recent_per_scope: int = 5  # previous responses shown to the model per scope (store / brand)
    history_similar_per_review: int = 3  # previous replies most at risk of repetition (hybrid kNN + BM25) shown to the model
    auto_approve_sentiments: tuple[str, ...] = ("Positive", "Neutral")
    max_response_chars: int = 600  # hard limit for any reply
    short_review_words: int = 5  # a review with at most this many words is "short" ("Good", "Nice service")
    short_reply_max_chars: int = 320  # ...and gets a proportionally short reply

    @classmethod
    def load(cls, path: str | Path | None = None) -> EngineConfig:
        path = Path(path or DEFAULT_SETTINGS_PATH)
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        data = data or {}
        return cls(
            uniqueness_threshold=float(data.get("uniqueness_threshold", cls.uniqueness_threshold)),
            lexical_weight=float(data.get("lexical_weight", cls.lexical_weight)),
            max_regenerations=int(data.get("max_regenerations", cls.max_regenerations)),
            history_recent_per_scope=int(data.get("history_recent_per_scope", cls.history_recent_per_scope)),
            history_similar_per_review=int(data.get("history_similar_per_review", cls.history_similar_per_review)),
            auto_approve_sentiments=tuple(str(s).strip().title() for s in data.get("auto_approve_sentiments", list(cls.auto_approve_sentiments))),
            max_response_chars=int(data.get("max_response_chars", cls.max_response_chars)),
            short_review_words=int(data.get("short_review_words", cls.short_review_words)),
            short_reply_max_chars=int(data.get("short_reply_max_chars", cls.short_reply_max_chars)),
        )
