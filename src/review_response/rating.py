"""Star-rating cross-check: the rating supports, but never overrides, the text-based sentiment."""

from __future__ import annotations

CONSISTENT, MISMATCH, NOT_APPLICABLE = "Consistent", "Mismatch", "N/A"


def sentiment_from_rating(rating: float | None) -> str:
    """Sentiment implied by the stars alone: 1-2 Negative, 3 Neutral, 4-5 Positive, '' when unknown."""
    if rating is None:
        return ""
    if rating <= 2:
        return "Negative"
    if rating < 4:
        return "Neutral"
    return "Positive"


def rating_consistency(rating: float | None, text_sentiment: str) -> str:
    """Flag reviews whose words contradict their stars (sarcasm, mis-tapped stars, 'great but 1 star').

    A 3-star rating is treated as ambiguous and never flagged.
    """
    if rating is None or not text_sentiment:
        return NOT_APPLICABLE
    if rating <= 2 and text_sentiment == "Positive":
        return MISMATCH
    if rating >= 4 and text_sentiment == "Negative":
        return MISMATCH
    return CONSISTENT
