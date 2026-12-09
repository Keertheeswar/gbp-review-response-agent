"""Regression tests for the defects found by the second code review (see docs/ENGINEERING_LOG.md)."""

from __future__ import annotations

import io
import sqlite3

import pandas as pd

from review_response.approvals import apply_decision
from review_response.brands import BrandGuidelines
from review_response.config import EngineConfig
from review_response.excel_io import Decision, read_reviews
from review_response.guardrails import check_response
from review_response.history import ResponseHistory, ResponseRecord
from review_response.retrieval import trigram_containment

G = BrandGuidelines(banned_phrases=(), require_approval_for=("Negative",))


def test_business_name_with_an_honorific_is_not_a_third_party() -> None:
    verdict = check_response("Thank you for choosing Dr. Lal PathLabs.", G, 600, review_text="Got my test at Dr. Lal PathLabs", names=("Dr. Lal PathLabs", ""))
    assert verdict.passed, verdict.issues


def test_third_party_surname_must_match_a_whole_word() -> None:
    assert check_response("Glad the quality of care met your expectations.", G, 600, review_text="Mr. Ali was helpful").passed
    assert not check_response("Ali will be pleased to hear this.", G, 600, review_text="Mr. Ali was helpful").passed


def test_typographic_apostrophes_and_contractions_do_not_bypass_the_patterns() -> None:
    for reply in ["Your next coffee’s on us!", "We’ll ensure the team fixes this.", "That’s not true, our staff were polite.", "You're wrong about the bill."]:
        assert not check_response(reply, G, 600).passed, reply


def test_phone_numbers_with_dots_or_dashes_are_caught_but_dates_are_not() -> None:
    assert not check_response("Call us on 987.654.3210.", G, 600).passed
    assert not check_response("Call us on 9876–543–210.", G, 600).passed
    assert check_response("Sorry about your visit on 12-05-2024 at table 14.", G, 600).passed


def test_hyphenated_free_is_not_a_promise() -> None:
    assert check_response("So glad your visit was hassle-free.", G, 600).passed
    assert check_response("Glad you enjoyed our sugar-free sweets.", G, 600).passed
    assert not check_response("Your next sweet is free.", G, 600).passed


def _record(**kw) -> ResponseRecord:
    base = dict(review_id="R1", location_id="L1", brand_name="Spice Garden", business_name="Spice Garden Anna Nagar", review_text="Lovely dinner",
                language="English", response="Thanks Priya, see you soon.", status="Success", approval_status="Pending", publishing_status="Pending")
    return ResponseRecord(**{**base, **kw})


def test_re_approving_a_failed_publish_makes_it_publishable_again(brands, config: EngineConfig) -> None:
    history = ResponseHistory()
    history.save(_record(approval_status="Approved", publishing_status="Failed", error="GBP API error: 503"))
    result = apply_decision(history, Decision("R1", "Approved", ""), brands, config)
    assert result.applied
    stored = history.get("R1")
    assert stored.publishing_status == "Pending" and stored.error == ""


def test_human_edits_are_checked_with_the_same_rules_as_generation(brands, config: EngineConfig) -> None:
    history = ResponseHistory()
    history.save(_record(language="Tamil", response="நன்றி பிரியா."))
    result = apply_decision(history, Decision("R1", "Approved", "Thanks Priya, see you soon."), brands, config)
    assert not result.applied and "not written in Tamil" in result.message


def test_recent_replies_exclude_the_reviews_own_earlier_reply() -> None:
    history = ResponseHistory()
    history.save(_record(review_id="R1", response="Thank you so much, Priya."))
    history.save(_record(review_id="R2", response="Lovely to hear this, Arun."))
    store, _brand = history.recent_responses("Spice Garden", "L1", 5, exclude_review_id="R1")
    assert store == ["Lovely to hear this, Arun."]


def test_history_db_from_an_older_version_is_migrated(tmp_path) -> None:
    path = tmp_path / "history.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE responses (review_id TEXT PRIMARY KEY, brand_name TEXT, response TEXT, embedding BLOB)")
    db.execute("INSERT INTO responses (review_id, brand_name, response) VALUES ('OLD', 'Spice Garden', 'Thanks!')")
    db.commit()
    db.close()
    history = ResponseHistory(path)
    history.save(_record(review_id="NEW"))  # would fail with "no column named ..." without the migration
    assert history.get("OLD").response == "Thanks!" and history.get("NEW").language == "English"


def test_literal_na_cells_are_text_not_missing_values() -> None:
    frame = pd.DataFrame([{"Review ID": "NA", "GBP Location ID": "L1", "Business Name": "B", "Brand Name": "X", "Business Category": "Cafe",
                           "Review Text": "None of the staff smiled", "Star Rating": 2, "Reviewer Name": "null", "Review Date": "2026-01-01"}])
    buffer = io.BytesIO()
    frame.to_excel(buffer, index=False)
    buffer.seek(0)
    review = read_reviews(buffer)[0]
    assert review.review_id == "NA" and review.review_text.startswith("None of") and review.reviewer_name == "null"


def test_a_short_old_reply_does_not_taint_every_later_reply() -> None:
    assert trigram_containment("Thank you, Priya, glad you loved the biryani and the service.", "Thank you!") == 0.0
    assert trigram_containment("Thank you", "Thank you so much, Priya") == 1.0




def test_exact_duplicate_headers_are_rejected() -> None:
    import pytest

    frame = pd.DataFrame([["R1", "L1", "B", "X", "Cafe", "Nice", "Great", 5, "Priya", "2026-01-01"]],
                         columns=["Review ID", "GBP Location ID", "Business Name", "Brand Name", "Business Category", "Review Text", "Review Text", "Star Rating", "Reviewer Name", "Review Date"])
    buffer = io.BytesIO()
    frame.to_excel(buffer, index=False)
    buffer.seek(0)
    with pytest.raises(ValueError, match="duplicate column header"):
        read_reviews(buffer)
