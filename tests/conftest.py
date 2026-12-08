"""Shared fixtures: fake LLM + fake embedder (deterministic, offline), real brand config, in-memory history."""

from __future__ import annotations

import hashlib
import math
from typing import TypeVar

import pytest
from pydantic import BaseModel

from review_response.brands import BrandBook, load_brands
from review_response.config import DEFAULT_BRANDS_PATH, EngineConfig
from review_response.generator import ResponseGenerator, ReviewRow
from review_response.history import ResponseHistory
from review_response.llm import LLMError
from review_response.schemas import GeneratedResponse, ReviewContext, SensitivityFlags

T = TypeVar("T", bound=BaseModel)


class FakeLLM:
    """Returns a fixed ReviewContext and then successive scripted drafts for GeneratedResponse."""

    def __init__(self, context: ReviewContext, drafts: list[str]) -> None:
        self.context = context
        self.drafts = list(drafts)
        self.prompts: list[tuple[type, str]] = []

    def complete_json(self, system: str, user: str, schema: type[T]) -> T:
        self.prompts.append((schema, user))
        if schema is ReviewContext:
            return self.context.model_copy(deep=True)  # type: ignore[return-value]
        if not self.drafts:
            raise LLMError("fake model ran out of scripted drafts")
        return GeneratedResponse(response=self.drafts.pop(0), contextual_relevance=0.9)  # type: ignore[return-value]


class FakeEmbedder:
    """Bag-of-words embedding over 64 hashed buckets: identical text → 1.0, unrelated text → ~0."""

    model_name = "fake-bow-64"

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * 64
        for word in text.lower().split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


def make_context(sentiment: str = "Positive", **flags: bool) -> ReviewContext:
    return ReviewContext(sentiment=sentiment, language="English", summary="Customer liked the staff.", key_points=["staff"], flags=SensitivityFlags(**flags))


@pytest.fixture(scope="session")
def brands() -> BrandBook:
    return load_brands(DEFAULT_BRANDS_PATH)


@pytest.fixture
def config() -> EngineConfig:
    return EngineConfig(uniqueness_threshold=0.85, max_regenerations=2, history_recent_per_scope=3, max_response_chars=400, short_reply_max_chars=200)


@pytest.fixture
def history() -> ResponseHistory:
    return ResponseHistory(":memory:")


@pytest.fixture
def review() -> ReviewRow:
    return ReviewRow(
        review_id="RV1", review_text="Good staff", location_id="loc-anna-nagar", business_name="Spice Garden - Anna Nagar",
        brand_name="Spice Garden", business_category="Restaurant", star_rating=5, reviewer_name="Priya",
    )


@pytest.fixture
def make_generator(history, brands, config):
    def _make(context: ReviewContext, drafts: list[str]) -> tuple[ResponseGenerator, FakeLLM]:
        llm = FakeLLM(context, drafts)
        return ResponseGenerator(llm, FakeEmbedder(), history, brands, config), llm

    return _make
