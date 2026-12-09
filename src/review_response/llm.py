"""Minimal LLM client: validated JSON completions and text embeddings.

JSON is requested with ``response_format``. The default mode is ``json_object`` (Ollama's JSON mode, native on
OpenAI); the reply is validated against the pydantic schema and invalid replies are sent back with the error so
the model can correct itself, up to ``max_retries`` times. ``LLM_JSON_MODE=schema`` switches to grammar-enforced
``json_schema`` output, useful for very small models. It is not the default because some models (gemma3 on
Ollama) close a string with a typographic quote, which the grammar treats as content: the string never ends and
the model runs to ``max_tokens`` producing junk. ``max_tokens`` caps that cost in either mode.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Protocol, TypeVar

from openai import APIConnectionError, APIError, APIStatusError, BadRequestError, OpenAI
from pydantic import BaseModel, ValidationError

from .cache import CompletionCache, cache_key
from .config import Settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """Raised when the model could not produce a valid response after all retries."""


def is_retryable(exc: Exception) -> bool:
    """Retry network problems, timeouts, rate limits and server errors; never auth/validation (4xx) errors."""
    if isinstance(exc, APIConnectionError):  # includes APITimeoutError
        return True
    return isinstance(exc, APIStatusError) and (exc.status_code == 429 or exc.status_code >= 500)


class JsonLLM(Protocol):
    def complete_json(self, system: str, user: str, schema: type[T]) -> T: ...


class Embedder(Protocol):
    model_name: str

    def embed(self, text: str) -> list[float]: ...


def compact_schema(schema: dict) -> dict:
    """Drop auto-generated 'title' keys so the schema hint costs fewer prompt tokens."""
    if isinstance(schema, dict):
        return {k: compact_schema(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [compact_schema(v) for v in schema]
    return schema


_TYPOGRAPHIC_CLOSE = re.compile(r"[\u201c\u201d](?=\s*[,}\]:])")  # ” used as a closing delimiter
_TYPOGRAPHIC_OPEN = re.compile(r"(?<=[{,:\[])(\s*)[\u201c\u201d]")  # “ used as an opening delimiter


def example_from_schema(schema: dict, definitions: dict | None = None) -> object:
    """An example instance of a JSON schema: placeholders built from each field's type and description.

    Small models sometimes echo a raw schema back ({"properties": ...}) instead of filling it; showing the
    shape they must produce, with the field meaning as the placeholder, removes that failure mode.
    """
    definitions = definitions if definitions is not None else schema.get("$defs", {})
    if "$ref" in schema:
        return example_from_schema(definitions[schema["$ref"].rsplit("/", 1)[-1]], definitions)
    if "enum" in schema:
        return schema["enum"][0]
    for option in schema.get("anyOf", []):  # Optional[X] → use X
        if option.get("type") != "null":
            return example_from_schema(option, definitions)
    kind = schema.get("type")
    if kind == "object":
        return {name: example_from_schema(prop, definitions) for name, prop in schema.get("properties", {}).items()}
    if kind == "array":
        return [example_from_schema(schema.get("items", {}), definitions)]
    if kind == "boolean":
        return False
    if kind in ("number", "integer"):
        return 0
    return f"<{schema.get('description', 'text')}>"


def extract_json(text: str) -> str:
    """Return the JSON object embedded in ``text`` (tolerates markdown fences, chatter and typographic quotes).

    Some models (gemma3) close a JSON string with ” instead of ". Only quotes in delimiter positions are repaired,
    so typographic quotes inside the reply text are left alone; the result is still validated by pydantic.
    """
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("no JSON object found in model output")
    candidate = text[start : end + 1]
    try:
        json.loads(candidate)
        return candidate
    except ValueError:
        return _TYPOGRAPHIC_OPEN.sub(r'\1"', _TYPOGRAPHIC_CLOSE.sub('"', candidate))


class LLMClient:
    """Thin wrapper over the OpenAI SDK: schema-validated chat completions plus embeddings."""

    def __init__(self, settings: Settings, cache: CompletionCache | None = None, uncached: tuple[type, ...] = ()) -> None:
        self.settings = settings
        self._cache, self._uncached = cache, uncached  # schemas in ``uncached`` (reply drafts) always go to the model
        self._schema_enforced = settings.json_mode == "schema"  # switched off for endpoints that reject json_schema
        self.model_name = settings.embedding_model
        self._client = OpenAI(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=settings.timeout_seconds,
            max_retries=0,  # retries are handled here so JSON errors and API errors share one loop
        )

    def complete_json(self, system: str, user: str, schema: type[T]) -> T:
        """Ask the model for a JSON object and validate it against ``schema``."""
        json_schema = compact_schema(schema.model_json_schema())
        shape = json.dumps(example_from_schema(json_schema), ensure_ascii=False)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": f"{system}\n\nRespond with a single JSON object of exactly this shape, with real values "
                                          f"(placeholders describe each field; the JSON schema is {json.dumps(json_schema, separators=(',', ':'))}):\n{shape}"},
            {"role": "user", "content": user},
        ]
        key = self._key("chat", schema.__name__, json_schema, messages) if schema not in self._uncached else None
        cached = self._cache.get(key) if key and self._cache is not None else None
        if cached is not None:
            try:
                return schema.model_validate_json(cached)
            except ValidationError:
                pass  # the schema changed since the entry was written: ask the model again
        last_error: Exception | None = None
        for attempt in range(1, self.settings.max_retries + 1):
            try:
                text = self._chat(messages, schema.__name__, json_schema)
                result = schema.model_validate_json(extract_json(text))
                if key and self._cache is not None:
                    self._cache.set(key, result.model_dump_json())
                return result
            except (ValidationError, ValueError) as exc:
                last_error = exc
                log.warning("Invalid JSON from model (attempt %s/%s): %s", attempt, self.settings.max_retries, exc)
                messages += [
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": f"That was not valid. Error: {exc}\nReturn only the corrected JSON object with real values, shaped like:\n{shape}"},
                ]
            except APIError as exc:
                last_error = exc
                if not is_retryable(exc):
                    raise LLMError(f"model '{self.settings.model}' request rejected: {exc}") from exc
                log.warning("LLM API error (attempt %s/%s): %s", attempt, self.settings.max_retries, exc)
                self._backoff(attempt)
        raise LLMError(f"model '{self.settings.model}' failed after {self.settings.max_retries} attempts: {last_error}") from last_error

    def embed(self, text: str) -> list[float]:
        """Embed ``text`` with the configured embedding model (cached: the same text always gets the same vector)."""
        key = cache_key("embed", self.settings.embedding_model, text)
        cached = self._cache.get(key) if self._cache is not None else None
        if cached is not None:
            return json.loads(cached)
        last_error: Exception | None = None
        for attempt in range(1, self.settings.max_retries + 1):
            try:
                result = self._client.embeddings.create(model=self.settings.embedding_model, input=text)
                vector = list(result.data[0].embedding)
                if self._cache is not None:
                    self._cache.set(key, json.dumps(vector))
                return vector
            except APIError as exc:
                last_error = exc
                if not is_retryable(exc):
                    raise LLMError(f"embedding model '{self.settings.embedding_model}' request rejected: {exc}") from exc
                log.warning("Embedding API error (attempt %s/%s): %s", attempt, self.settings.max_retries, exc)
                self._backoff(attempt)
        raise LLMError(f"embedding model '{self.settings.embedding_model}' failed: {last_error}") from last_error

    def _key(self, kind: str, *parts: object) -> str:
        s = self.settings
        return cache_key(kind, s.model, s.temperature, s.json_mode, s.max_tokens, *parts)

    def _backoff(self, attempt: int) -> None:
        """Exponential backoff between attempts; no sleep after the last one."""
        if attempt < self.settings.max_retries:
            time.sleep(min(2**attempt, 10))

    def _chat(self, messages: list[dict[str, str]], name: str, json_schema: dict) -> str:
        if self._schema_enforced:
            try:
                return self._create(messages, {"type": "json_schema", "json_schema": {"name": name, "schema": json_schema}})
            except BadRequestError as exc:
                log.info("Endpoint rejected response_format=json_schema, using json_object from now on: %s", exc)
                self._schema_enforced = False
        return self._create(messages, {"type": "json_object"})

    def _create(self, messages: list[dict[str, str]], response_format: dict) -> str:
        response = self._client.chat.completions.create(
            model=self.settings.model,
            messages=messages,  # type: ignore[arg-type]
            temperature=self.settings.temperature,
            max_tokens=self.settings.max_tokens,
            response_format=response_format,  # type: ignore[arg-type]
        )
        return response.choices[0].message.content or ""

    def ping(self) -> None:
        """Round-trip both the chat and the embedding model; raises on failure."""

        class Pong(BaseModel):
            ok: bool

        self.complete_json("You are a health check.", 'Reply with {"ok": true}', Pong)
        self.embed("health check")
