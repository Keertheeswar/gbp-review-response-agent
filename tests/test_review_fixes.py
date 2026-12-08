"""Regression tests for issues found in code review: scoping, re-runs, edited approvals, safety checks."""

from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from conftest import FakeEmbedder, make_context
from openpyxl import load_workbook

from review_response.approvals import apply_decision
from review_response.brands import BrandGuidelines, load_brands
from review_response.config import EngineConfig
from review_response.excel_io import Decision, read_approvals, read_reviews, write_results
from review_response.guardrails import check_response
from review_response.history import ResponseHistory, ResponseRecord
from review_response.publisher import MockPublisher, publish_approved

GOOD = "Priya, it was a pleasure having you at Spice Garden. Our kitchen team will be thrilled you noticed them."
GOOD_2 = "Our Anna Nagar team is smiling after reading this. Come back soon for more home-style Chettinad flavours."


# --- history scoping -----------------------------------------------------------------------------

def _rec(review_id: str, response: str, location_id: str, brand: str) -> ResponseRecord:
    return ResponseRecord(review_id=review_id, location_id=location_id, brand_name=brand, response=response,
                          embedding=FakeEmbedder().embed(response), processed_at=review_id)


def test_blank_location_id_is_not_treated_as_one_shared_store(history: ResponseHistory) -> None:
    history.save(_rec("R1", "icici reply text", "", "ICICI Bank"))
    history.save(_rec("R2", "dominos reply text", "", "Domino's"))
    store, brand = history.recent_responses("Domino's", "", limit=5)
    assert store == [] and brand == ["dominos reply text"]  # no cross-brand leakage through the empty store id
    match = history.most_similar(FakeEmbedder().embed("icici reply text"), "icici reply text", "Domino's", "")
    assert match is not None and match.review_id == "R2" and match.scope == "brand"


def test_embeddings_of_a_different_dimension_are_compared_by_wording_only(history: ResponseHistory) -> None:
    history.save(ResponseRecord(review_id="OLD", brand_name="Spice Garden", response="old model reply", embedding=[1.0, 0.0, 0.0], processed_at="1"))
    history.save(_rec("NEW", "new model reply", "loc-1", "Spice Garden"))
    match = history.most_similar(FakeEmbedder().embed("new model reply"), "new model reply", "Spice Garden", "loc-1")
    assert match.review_id == "NEW"
    history.save(ResponseRecord(review_id="ONLY", brand_name="Brand X", response="the very same words here", embedding=[1.0, 0.0], processed_at="1"))
    match = history.most_similar(FakeEmbedder().embed("the very same words here"), "the very same words here", "Brand X", "")
    assert match.review_id == "ONLY" and match.cosine == 0.0 and match.lexical == 1.0 and match.similarity == 0.5  # no crash, wording still counts


# --- re-running an input file --------------------------------------------------------------------

def test_decided_reviews_are_kept_unless_forced(make_generator, history, review) -> None:
    generator, _ = make_generator(make_context("Positive"), [GOOD])
    first = generator.generate(review)
    assert first.approval_status == "Approved"
    history.update(review.review_id, publishing_status="Published", published_at="2026-12-08 12:00:00")

    generator, llm = make_generator(make_context("Positive"), [GOOD_2])
    again = generator.generate(review)
    assert again.reused and again.response == GOOD and again.publishing_status == "Published"
    assert llm.prompts == []  # no model call, nothing overwritten
    assert history.get(review.review_id).publishing_status == "Published"

    forced = generator.generate(review, force=True)
    assert not forced.reused and forced.response == GOOD_2 and forced.publishing_status == "Pending"


def test_pending_and_failed_reviews_are_regenerated(make_generator, history, review) -> None:
    generator, _ = make_generator(make_context("Negative"), [GOOD])
    assert generator.generate(review).approval_status == "Pending"
    generator, llm = make_generator(make_context("Negative"), [GOOD_2])
    record = generator.generate(review)
    assert not record.reused and record.response == GOOD_2 and len(llm.prompts) == 2


# --- approvals with edits and guardrail re-checks -----------------------------------------------

@pytest.fixture
def partial_record(history: ResponseHistory) -> ResponseRecord:
    record = ResponseRecord(review_id="P1", brand_name="Spice Garden", response="We will refund you fully.", status="Partial",
                            guardrail_status="Flagged", guardrail_notes="promises or offers compensation: 'refund'", processed_at="1")
    history.save(record)
    return record


def test_partial_draft_cannot_be_approved_or_published_unedited(history, brands, config, partial_record) -> None:
    result = apply_decision(history, Decision("P1", "Approved", ""), brands, config)
    assert not result.applied and "fails guardrails" in result.message
    assert history.get("P1").approval_status == "Pending"

    history.update("P1", approval_status="Approved")  # even if forced through the raw store, publishing refuses it
    touched = publish_approved(history, MockPublisher())
    assert touched[0].publishing_status == "Failed" and "failed guardrails" in touched[0].error


def test_edited_reply_is_rechecked_then_approved(history, brands, config, partial_record) -> None:
    fixed = "Priya, we are sorry about the mix-up with your order. Please reach the store manager so we can look into it."
    result = apply_decision(history, Decision("P1", "Approved", fixed), brands, config)
    assert result.applied and "reply edited" in result.message
    record = history.get("P1")
    assert record.response == fixed and record.status == "Success" and record.guardrail_status == "Passed"
    assert record.approval_status == "Approved"
    assert publish_approved(history, MockPublisher())[0].publishing_status == "Published"


def test_edited_reply_that_still_breaks_rules_stays_pending(history, brands, config, partial_record) -> None:
    result = apply_decision(history, Decision("P1", "Approved", "Call us on 98400 12345 for a refund."), brands, config)
    assert not result.applied
    record = history.get("P1")
    assert record.status == "Partial" and "refund" in record.guardrail_notes and record.approval_status == "Pending"


def test_reject_and_unknown_ids(history, brands, config, partial_record) -> None:
    assert apply_decision(history, Decision("P1", "Rejected", ""), brands, config).applied
    assert history.get("P1").approval_status == "Rejected"
    assert not apply_decision(history, Decision("NOPE", "Approved", ""), brands, config).applied


def test_read_approvals_returns_edited_text(tmp_path: Path) -> None:
    out = tmp_path / "r.xlsx"
    write_results([ResponseRecord(review_id="R1", response="old"), ResponseRecord(review_id="R2", response="keep")], out)
    frame = pd.read_excel(out)
    frame.loc[0, "Approval Status"], frame.loc[0, "Generated Response"] = "Approved", "new text"
    frame.loc[1, "Approval Status"] = "Rejected"
    frame.to_excel(out, index=False)
    assert read_approvals(out) == [Decision("R1", "Approved", "new text"), Decision("R2", "Rejected", "keep")]


# --- input validation and output safety ----------------------------------------------------------

def test_blank_or_duplicate_review_ids_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "in.xlsx"
    pd.DataFrame([{"Review ID": "R1", "Review Text": "a"}, {"Review ID": " ", "Review Text": "b"}]).to_excel(path, index=False)
    with pytest.raises(ValueError, match="row 3 has an empty Review ID"):
        read_reviews(path)
    pd.DataFrame([{"Review ID": "R1", "Review Text": "a"}, {"Review ID": "R1", "Review Text": "b"}]).to_excel(path, index=False)
    with pytest.raises(ValueError, match="duplicate Review ID"):
        read_reviews(path)


def test_cells_starting_with_formula_characters_are_written_as_text(tmp_path: Path) -> None:
    out = tmp_path / "out.xlsx"
    write_results([ResponseRecord(review_id="R1", review_text='=HYPERLINK("http://evil","click")', response="=1+1")], out)
    sheet = load_workbook(out)["Responses"]
    cells = {c.value: c.data_type for row in sheet.iter_rows(min_row=2) for c in row if isinstance(c.value, str) and c.value.startswith("=")}
    assert cells == {'=HYPERLINK("http://evil","click")': "s", "=1+1": "s"}


def test_phone_pattern_ignores_dates_but_catches_numbers() -> None:
    guidelines = BrandGuidelines()
    assert check_response("We looked into your visit on 2024-11-02 and spoke with the team.", guidelines, 400).passed
    assert not check_response("Reach me on +91 98400 12345 anytime.", guidelines, 400).passed
    assert not check_response("Call 9840012345.", guidelines, 400).passed


def test_sentiment_names_in_config_are_normalised(tmp_path: Path) -> None:
    brands_file = tmp_path / "brands.yaml"
    brands_file.write_text("default:\n  approval:\n    require_for_sentiments: [negative, MIXED]\n", encoding="utf-8")
    assert load_brands(brands_file).default.require_approval_for == ("Negative", "Mixed")
    settings_file = tmp_path / "settings.yaml"
    settings_file.write_text("auto_approve_sentiments: [positive]\n", encoding="utf-8")
    assert EngineConfig.load(settings_file).auto_approve_sentiments == ("Positive",)


def test_upstream_sentiment_applies_to_star_only_reviews(make_generator, review) -> None:
    generator, _ = make_generator(make_context("Positive"), [GOOD])
    record = generator.generate(replace(review, review_text="", star_rating=3, sentiment="Negative"))
    assert record.sentiment == "Negative" and record.approval_status == "Pending"


def test_uniqueness_boundary_is_consistent(make_generator, history, review, config) -> None:
    """A draft accepted by the loop at exactly the threshold must not be flagged afterwards."""
    from review_response.generator import ResponseGenerator
    from review_response.history import SimilarityMatch

    class EdgeHistory(ResponseHistory):
        def most_similar(self, *args, **kwargs):
            return SimilarityMatch("X", "x", config.uniqueness_threshold, "store")

    generator, _ = make_generator(make_context("Positive"), [GOOD])
    generator = ResponseGenerator(generator.llm, generator.embedder, EdgeHistory(":memory:"), generator.brands, config)
    record = generator.generate(review)
    assert record.attempts == 1 and record.guardrail_status == "Passed" and record.approval_status == "Approved"
    assert record.uniqueness_score == pytest.approx(1 - config.uniqueness_threshold)


def test_language_normalisation() -> None:
    from review_response.generator import normalize_language

    assert normalize_language("en") == "English" and normalize_language("hindi") == "Hindi" and normalize_language("TA") == "Tamil"
    assert normalize_language("auto-detect") == "" and normalize_language("") == "" and normalize_language("Unknown") == ""
    assert normalize_language("tanglish") == "Tanglish"


def test_language_column_never_contains_placeholders(make_generator, review) -> None:
    from conftest import make_context

    context = make_context("Positive").model_copy(update={"language": "auto-detect"})
    generator, _ = make_generator(context, [GOOD])
    assert generator.generate(review).language == "English"
