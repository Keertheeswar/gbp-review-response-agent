"""The response pipeline: analyse → decide approval → generate → guardrails → uniqueness → persist."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import get_args

from .brands import BrandBook, BrandGuidelines
from .config import EngineConfig
from .guardrails import approval_decision, check_response, opener
from .history import ResponseHistory, ResponseRecord
from .language import detect_language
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
    relevance: float
    embedding: list[float]
    similarity: float  # highest combined similarity to any previous reply of the store/brand
    opener_reused: bool = False  # starts with the same words as a previous reply

    @property
    def rank(self) -> tuple[bool, float]:
        return (self.opener_reused, self.similarity)  # lower is better


@dataclass
class _Drafting:
    """What the draft loop produced: the best passing candidate (if any) and the last draft's state."""

    best: _Candidate | None = None
    last_text: str = ""
    last_issues: list[str] = field(default_factory=list)
    attempts: int = 0


_LANGUAGE_NAMES = {
    "en": "English", "eng": "English", "hi": "Hindi", "hin": "Hindi", "ta": "Tamil", "tam": "Tamil", "te": "Telugu",
    "kn": "Kannada", "ml": "Malayalam", "mr": "Marathi", "bn": "Bengali", "gu": "Gujarati", "pa": "Punjabi", "ur": "Urdu",
}
_NOT_A_LANGUAGE = {"", "auto", "auto-detect", "autodetect", "unknown", "none", "n/a", "not provided", "mixed"}


def normalize_language(value: str) -> str:
    """'en' -> 'English', 'hindi' -> 'Hindi', 'auto-detect' -> '' (unknown). Unknown names are title-cased."""
    text = (value or "").strip()
    if text.lower() in _NOT_A_LANGUAGE:
        return ""
    return _LANGUAGE_NAMES.get(text.lower(), text.title())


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

    def _draft(self, review: ReviewRow, context: ReviewContext, guidelines: BrandGuidelines, language: str) -> _Drafting:
        """Steps 3-4: show the model previous replies, then draft until a reply passes the guardrails
        and is dissimilar enough from store/brand history (bounded by ``max_regenerations``)."""
        previous_store, previous_brand = self.history.recent_responses(review.brand_name, review.location_id, self.config.history_recent_per_scope)
        at_risk = self._at_risk_replies(review, exclude=set(previous_store) | set(previous_brand))
        shown = previous_store + previous_brand + at_risk
        used_openers = sorted({opener(text) for text in shown if opener(text)})
        used_vocabulary = [v for v in guidelines.vocabulary if any(v.lower() in text.lower() for text in shown)]
        max_chars = self._reply_limit(review.review_text)
        outcome = _Drafting()
        avoid: list[str] = []
        feedback = ""
        for attempt in range(1, self.config.max_regenerations + 2):
            outcome.attempts = attempt
            draft = self.llm.complete_json(
                RESPONSE_SYSTEM,
                response_prompt(review_text=review.review_text, star_rating=review.star_rating, reviewer_name=review.reviewer_name,
                                business_name=review.business_name, business_category=review.business_category, context=context,
                                guidelines=guidelines, language=language, previous_store=previous_store, previous_brand=previous_brand,
                                at_risk=at_risk, avoid=avoid, feedback=feedback, used_openers=used_openers, used_vocabulary=used_vocabulary),
                GeneratedResponse,
            )
            outcome.last_text = draft.response.strip()
            verdict = check_response(outcome.last_text, guidelines, max_chars, review.review_text, language, (review.business_name, review.brand_name))
            if not verdict.passed:
                outcome.last_issues = verdict.issues
                feedback = "; ".join(verdict.issues)
                log.info("Review %s attempt %s rejected by guardrails: %s", review.review_id, attempt, feedback)
                continue

            embedding = self.embedder.embed(outcome.last_text)
            match = self.history.most_similar(embedding, outcome.last_text, review.brand_name, review.location_id, exclude_review_id=review.review_id,
                                              lexical_weight=self.config.lexical_weight, ignore_phrases=(guidelines.sign_off, review.business_name))
            similarity = match.similarity if match else 0.0
            candidate = _Candidate(outcome.last_text, draft.contextual_relevance, embedding, similarity, opener(outcome.last_text) in used_openers)
            if outcome.best is None or candidate.rank < outcome.best.rank:
                outcome.best = candidate
            outcome.last_issues = []
            too_similar = match is not None and similarity > self.config.uniqueness_threshold
            if not too_similar and not candidate.opener_reused:
                break
            problems = []
            if too_similar:
                log.info("Review %s attempt %s too similar (%.2f: meaning %.2f, wording %.2f) to %s reply %s",
                         review.review_id, attempt, similarity, match.cosine, match.lexical, match.scope, match.review_id)
                avoid.append(match.response)
                problems.append(f"too similar to an existing reply (similarity {similarity:.2f}, threshold {self.config.uniqueness_threshold}; "
                                f"shared wording {match.lexical:.0%}): use different phrases, not just different words")
            if candidate.opener_reused:
                problems.append(f"starts like a previous reply: '{opener(outcome.last_text)}'; choose a different opening")
            feedback = "; ".join(problems)
        return outcome

    def _at_risk_replies(self, review: ReviewRow, exclude: set[str]) -> list[str]:
        """Hybrid retrieval (embedding kNN + BM25) of the brand's replies most likely to be repeated for this review."""
        if self.config.history_similar_per_review <= 0 or not review.review_text.strip():
            return []
        query = self.embedder.embed(review.review_text)
        found = self.history.at_risk_responses(review.review_text, query, review.brand_name, review.location_id,
                                               self.config.history_similar_per_review, exclude_review_id=review.review_id)
        return [text for text in found if text not in exclude]  # already shown as "recent": do not repeat the quote

    def _reply_limit(self, review_text: str) -> int:
        """Short reviews ("Good", "Nice service") get a short reply; everything else the configured hard limit."""
        if len(review_text.split()) <= self.config.short_review_words:
            return min(self.config.max_response_chars, self.config.short_reply_max_chars)
        return self.config.max_response_chars

    def _run(self, review: ReviewRow, record: ResponseRecord) -> None:
        guidelines = self.brands.get(review.brand_name)

        # 1. Understand the review (sentiment, language, sensitivity flags); star-only reviews skip the model
        context = self._analyze(review)
        record.sentiment = context.sentiment
        record.rating_check = rating_consistency(review.star_rating, context.sentiment)
        # Reply language: brand override → input column → the review's script (deterministic) → English.
        # The model's own language guess (context.language) is informational only: small models mislabel it.
        language = normalize_language(guidelines.language) or normalize_language(review.language) or detect_language(review.review_text) or "English"

        # 2. Pre-generation guardrail: does a human need to approve this one?
        record.approval_required, reasons = approval_decision(context, guidelines, review.review_text)
        if record.rating_check == MISMATCH:  # words contradict the stars: sarcasm or a mis-tapped rating
            reasons.append(f"{context.sentiment} text contradicts the {review.star_rating:g}-star rating")
            record.approval_required = True
        record.approval_reason = "; ".join(reasons)
        sensitive = bool(context.flags.reasons)

        # 3 + 4. Draft → guardrail check → uniqueness check, regenerating when needed
        drafting = self._draft(review, context, guidelines, language)
        record.attempts = drafting.attempts
        best = drafting.best

        # 5. Record the outcome
        notes: list[str] = []
        if best is None:  # every draft failed a guardrail: keep the last draft for a human to edit, never auto-approve
            record.response, record.language = drafting.last_text, language
            record.guardrail_status, record.guardrail_notes = "Flagged", "All drafts failed guardrails: " + "; ".join(drafting.last_issues)
            record.approval_required, record.approval_reason = True, "; ".join(filter(None, [record.approval_reason, record.guardrail_notes]))
            record.status, record.error = "Partial", record.guardrail_notes
            return

        record.response, record.language, record.embedding = best.text, language, best.embedding
        record.embedding_model = self.embedder.model_name
        record.uniqueness_score, record.contextual_relevance = round(1 - best.similarity, 4), best.relevance
        if best.similarity > self.config.uniqueness_threshold:
            notes.append(f"Uniqueness {record.uniqueness_score:.2f} still below target after {record.attempts} attempts")
            record.approval_required = True
        if best.opener_reused:
            notes.append(f"Opens like a previous reply ('{opener(best.text)}') after {record.attempts} attempts")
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
