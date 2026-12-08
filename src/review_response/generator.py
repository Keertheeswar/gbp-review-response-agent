"""The response pipeline: analyse → decide approval → generate → guardrails → uniqueness → persist."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, get_args

from .brands import BrandBook
from .config import EngineConfig
from .guardrails import approval_decision, check_response
from .history import ResponseHistory, ResponseRecord
from .llm import Embedder, JsonLLM
from .prompts import ANALYSIS_SYSTEM, RESPONSE_SYSTEM, analysis_prompt, response_prompt
from .rating import MISMATCH, rating_consistency, sentiment_from_rating
from .schemas import GeneratedResponse, ReviewContext, Sentiment

log = logging.getLogger(__name__)
VALID_SENTIMENTS = set(get_args(Sentiment))


@dataclass(frozen=True)
class ReviewRow:
    """One row of the input Excel."""

    review_id: str
    review_text: str
    location_id: str = ""
    business_name: str = ""
    brand_name: str = ""
    business_category: str = ""
    star_rating: float | None = None
    reviewer_name: str = ""
    review_date: str = ""
    language: str = ""  # preferred reply language (optional)
    sentiment: str = ""  # pre-computed sentiment, e.g. from the review intelligence agent (optional)


@dataclass
class _Candidate:
    text: str
    language: str
    relevance: float
    embedding: list[float]
    similarity: float  # highest cosine similarity to any previous reply of the store/brand


def _is_decided(record: ResponseRecord) -> bool:
    """True when a human (or the publisher) has acted on the record, so it must not be silently replaced."""
    return record.publishing_status == "Published" or record.approval_status in ("Approved", "Rejected")


class ResponseGenerator:
    """Generates one reply per review, guaranteeing guardrails and uniqueness against history."""

    def __init__(self, llm: JsonLLM, embedder: Embedder, history: ResponseHistory, brands: BrandBook, config: EngineConfig) -> None:
        self.llm = llm
        self.embedder = embedder
        self.history = history
        self.brands = brands
        self.config = config

    def generate(self, review: ReviewRow, force: bool = False) -> ResponseRecord:
        """Run the full pipeline for one review. Never raises: failures are recorded on the record.

        A review that already has a human decision or a published reply is returned as-is (``reused``)
        unless ``force`` is set, so re-running an input file never silently discards decisions or
        re-publishes a different reply.
        """
        existing = self.history.get(review.review_id)
        if existing and not force and _is_decided(existing):
            log.info("Review %s already %s/%s: keeping existing reply", review.review_id, existing.approval_status, existing.publishing_status)
            existing.reused = True
            return existing
        record = ResponseRecord(
            review_id=review.review_id, location_id=review.location_id, brand_name=review.brand_name,
            business_name=review.business_name, business_category=review.business_category,
            review_text=review.review_text, star_rating=review.star_rating, reviewer_name=review.reviewer_name,
            review_date=review.review_date, processed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        if not review.review_text.strip() and review.star_rating is None:
            record.error = "Review Text is empty and no Star Rating given"
            self.history.save(record)
            return record
        try:
            self._run(review, record)
        except Exception as exc:  # noqa: BLE001 - any failure is reported on the row, not raised
            log.error("Review %s failed: %s", review.review_id, exc)
            record.status, record.error = "Failed", str(exc)
        self.history.save(record)
        return record

    def generate_many(
        self, reviews: list[ReviewRow], on_progress: Callable[[int, int, ResponseRecord], None] | None = None, force: bool = False
    ) -> list[ResponseRecord]:
        """Sequential by design: each saved reply becomes history for the next one in the same batch."""
        records = []
        for index, review in enumerate(reviews, start=1):
            records.append(self.generate(review, force=force))
            if on_progress:
                on_progress(index, len(reviews), records[-1])
        return records

    # -- pipeline -------------------------------------------------------------------------------

    def _analyze(self, review: ReviewRow) -> ReviewContext:
        """Step 1. An upstream sentiment (e.g. from the review intelligence agent) overrides the derived one."""
        if not review.review_text.strip():
            context = ReviewContext(
                sentiment=sentiment_from_rating(review.star_rating),  # type: ignore[arg-type]
                language=review.language or "English",
                summary=f"The customer left a {review.star_rating:g}-star rating without writing a comment.",
            )
        else:
            context = self.llm.complete_json(
                ANALYSIS_SYSTEM,
                analysis_prompt(review_text=review.review_text, star_rating=review.star_rating, business_name=review.business_name,
                                business_category=review.business_category, language_hint=review.language),
                ReviewContext,
            )
        supplied = review.sentiment.strip().title()
        if supplied in VALID_SENTIMENTS:
            context.sentiment = supplied  # type: ignore[assignment]
        return context

    def _run(self, review: ReviewRow, record: ResponseRecord) -> None:
        guidelines = self.brands.get(review.brand_name)

        # 1. Understand the review (sentiment, language, sensitivity flags); star-only reviews skip the model
        context = self._analyze(review)
        record.sentiment = context.sentiment
        record.rating_check = rating_consistency(review.star_rating, context.sentiment)
        language = guidelines.language or review.language or context.language or "English"

        # 2. Pre-generation guardrail: does a human need to approve this one?
        record.approval_required, reasons = approval_decision(context, guidelines)
        if record.rating_check == MISMATCH:  # words contradict the stars: sarcasm or a mis-tapped rating
            reasons.append(f"{context.sentiment} text contradicts the {review.star_rating:g}-star rating")
            record.approval_required = True
        record.approval_reason = "; ".join(reasons)
        sensitive = bool(context.flags.reasons)

        # 3. Previous replies for this store and for the brand's other stores
        previous_store, previous_brand = self.history.recent_responses(review.brand_name, review.location_id, self.config.history_recent_per_scope)

        # 4. Generate → guardrail check → uniqueness check, regenerating when needed
        best: _Candidate | None = None
        avoid: list[str] = []
        feedback = ""
        guardrail_issues: list[str] = []
        for attempt in range(1, self.config.max_regenerations + 2):
            record.attempts = attempt
            draft = self.llm.complete_json(
                RESPONSE_SYSTEM,
                response_prompt(review_text=review.review_text, star_rating=review.star_rating, reviewer_name=review.reviewer_name,
                                business_name=review.business_name, business_category=review.business_category, context=context,
                                guidelines=guidelines, language=language, previous_store=previous_store, previous_brand=previous_brand,
                                avoid=avoid, feedback=feedback),
                GeneratedResponse,
            )
            text = draft.response.strip()
            verdict = check_response(text, guidelines, self.config.max_response_chars)
            if not verdict.passed:
                guardrail_issues = verdict.issues
                feedback = "; ".join(verdict.issues)
                log.info("Review %s attempt %s rejected by guardrails: %s", review.review_id, attempt, feedback)
                continue

            embedding = self.embedder.embed(text)
            match = self.history.most_similar(embedding, review.brand_name, review.location_id, exclude_review_id=review.review_id)
            similarity = match.similarity if match else 0.0
            candidate = _Candidate(text, draft.language or language, draft.contextual_relevance, embedding, similarity)
            if best is None or candidate.similarity < best.similarity:
                best = candidate
            guardrail_issues, feedback = [], ""
            if similarity <= self.config.uniqueness_threshold:
                break
            log.info("Review %s attempt %s too similar (%.2f) to %s reply %s", review.review_id, attempt, similarity, match.scope, match.review_id)  # type: ignore[union-attr]
            avoid.append(match.response)  # type: ignore[union-attr]
            feedback = f"too similar (cosine {similarity:.2f}) to an existing reply; threshold is {self.config.uniqueness_threshold}"

        # 5. Record the outcome
        notes: list[str] = []
        if best is None:  # every draft failed a guardrail: keep the last draft for a human to edit, never auto-approve
            record.response, record.language = text, language
            record.guardrail_status, record.guardrail_notes = "Flagged", "All drafts failed guardrails: " + "; ".join(guardrail_issues)
            record.approval_required, record.approval_reason = True, record.guardrail_notes
            record.status, record.error = "Partial", record.guardrail_notes
            return

        record.response, record.language, record.embedding = best.text, best.language, best.embedding
        record.embedding_model = self.embedder.model_name
        record.uniqueness_score, record.contextual_relevance = round(1 - best.similarity, 4), best.relevance
        if best.similarity > self.config.uniqueness_threshold:
            notes.append(f"Uniqueness {record.uniqueness_score:.2f} still below target after {record.attempts} attempts")
            record.approval_required = True
        if sensitive:
            notes.append("Sensitive scenario: " + "; ".join(context.flags.reasons))
        record.guardrail_status = "Flagged" if sensitive or notes else "Passed"
        record.guardrail_notes = "; ".join(notes)
        if record.approval_required and not record.approval_reason:
            record.approval_reason = record.guardrail_notes
        auto_approve = not record.approval_required and context.sentiment in self.config.auto_approve_sentiments
        record.approval_status = "Approved" if auto_approve else "Pending"
        record.status = "Success"
