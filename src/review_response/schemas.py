"""Pydantic schemas for the two LLM steps: review analysis and response generation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Sentiment = Literal["Positive", "Negative", "Neutral", "Mixed"]


def _title(value: object) -> object:
    return value.strip().title() if isinstance(value, str) else value


def _as_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return [str(v).strip() for v in value if str(v).strip()]  # type: ignore[union-attr]


class SensitivityFlags(BaseModel):
    """Scenarios from the guardrail table that need special handling or human review."""

    refund_request: bool = Field(default=False, description="Customer asks for a refund, replacement or compensation")
    legal_complaint: bool = Field(default=False, description="Mentions legal action, consumer court, police, lawyer, fraud")
    medical_or_financial_complaint: bool = Field(default=False, description="Harm to health, wrong medicine/treatment, money lost, wrong charges")
    abusive_language: bool = Field(default=False, description="Insults, profanity or threats")
    personal_information: bool = Field(default=False, description="Contains phone numbers, account numbers, names of staff/patients, addresses")
    angry_customer: bool = Field(default=False, description="Strong anger or frustration")

    @property
    def reasons(self) -> list[str]:
        labels = {
            "legal_complaint": "Legal complaint",
            "medical_or_financial_complaint": "Medical/financial complaint",
            "refund_request": "Refund or compensation request",
            "abusive_language": "Abusive language",
            "personal_information": "Personal information in review",
            "angry_customer": "Angry customer",
        }
        return [label for key, label in labels.items() if getattr(self, key)]


class ReviewContext(BaseModel):
    """Step 1 output: what the customer actually said and how sensitive it is."""

    sentiment: Sentiment
    language: str = Field(description="Language of the review, e.g. English, Hindi, Tamil, Tanglish")
    summary: str = Field(description="One sentence: what the customer experienced and wants")
    key_points: list[str] = Field(default_factory=list, description="Specific things praised or criticised")
    flags: SensitivityFlags = Field(default_factory=SensitivityFlags)

    _norm_sentiment = field_validator("sentiment", mode="before")(_title)
    _norm_points = field_validator("key_points", mode="before")(_as_list)


class GeneratedResponse(BaseModel):
    """Step 2 output: the reply itself plus the model's own assessment."""

    response: str = Field(min_length=1)
    language: str
    contextual_relevance: float = Field(ge=0.0, le=1.0, description="How specifically the reply addresses the review")
    reasoning: str = Field(default="", description="Why this reply fits the review and brand")
