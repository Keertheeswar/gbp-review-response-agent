from conftest import make_context

from review_response.brands import BrandGuidelines
from review_response.guardrails import approval_decision, check_response

GUIDELINES = BrandGuidelines(banned_phrases=("thank you for your valuable feedback",), require_approval_for=("Negative", "Mixed"))


def test_positive_clean_review_needs_no_approval() -> None:
    assert approval_decision(make_context("Positive"), GUIDELINES) == (False, [])


def test_negative_and_mixed_require_approval_by_brand_policy() -> None:
    required, reasons = approval_decision(make_context("Negative"), GUIDELINES)
    assert required and reasons == ["Negative review requires human review (brand policy)"]
    assert approval_decision(make_context("Mixed"), GUIDELINES)[0]
    assert not approval_decision(make_context("Neutral"), GUIDELINES)[0]


def test_sensitive_flags_require_approval_even_for_positive_sentiment() -> None:
    required, reasons = approval_decision(make_context("Positive", legal_complaint=True, refund_request=True), GUIDELINES)
    assert required
    assert reasons == ["Legal complaint", "Refund or compensation request"]


def test_check_response_passes_a_good_reply() -> None:
    verdict = check_response("Priya, it was a pleasure having you at Spice Garden. Our kitchen team will be thrilled to hear this.", GUIDELINES, 400)
    assert verdict.passed and verdict.issues == []


def test_check_response_rejects_generic_phrases_promises_contacts_and_arguing() -> None:
    issues = check_response(
        "Thank you for your valuable feedback. We will refund the amount and give you a 20% discount. "
        "That's not true, nobody else complained. Call 98765 43210 or mail help@store.com.",
        GUIDELINES, 400,
    ).issues
    joined = " | ".join(issues)
    assert "banned generic phrase" in joined
    assert "refund" in joined and "discount" in joined
    assert "argues with the customer" in joined
    assert "contact details" in joined and "98765 43210" in joined and "help@store.com" in joined


def test_check_response_rejects_empty_and_too_long() -> None:
    assert check_response("   ", GUIDELINES, 400).issues == ["empty response"]
    assert "limit is 50" in check_response("word " * 20, GUIDELINES, 50).issues[0]


def test_check_response_is_case_insensitive_for_banned_phrases() -> None:
    assert not check_response("THANK YOU FOR YOUR VALUABLE FEEDBACK!", GUIDELINES, 400).passed


def test_reply_that_echoes_the_review_is_rejected() -> None:
    review = "Great collection and helpful staff, but the exchange policy is confusing."
    assert not check_response(review, GUIDELINES, 400, review).passed
    assert not check_response("Review: " + review.upper(), GUIDELINES, 400, review).passed
    assert check_response("Nithya, glad the collection and our team impressed you; we will make the exchange policy clearer in store.", GUIDELINES, 400, review).passed
    assert check_response("Good", GUIDELINES, 400, "Good").passed  # very short reviews are never treated as echoes
