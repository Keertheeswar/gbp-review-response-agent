from pathlib import Path

import pandas as pd
import pytest

from review_response.excel_io import OUTPUT_COLUMNS, Decision, read_approvals, read_reviews, write_results
from review_response.history import ResponseRecord
from review_response.publisher import GBPPublisher, MockPublisher, PublishError, publish_approved


def test_read_reviews_maps_columns_case_insensitively(tmp_path: Path) -> None:
    path = tmp_path / "in.xlsx"
    pd.DataFrame([
        {"Review ID": "R1", "GBP LOCATION ID": "accounts/1/locations/2", "Business Name": "Store", "Brand Name": "Brand",
         "Business Category": "Retail", "Review Text": "Nice", "Star Rating": "4", "Reviewer Name": "Asha", "Review Date": "2026-12-01",
         "Language": "Hindi", "Review Sentiment": "Positive"},
        {"Review ID": "R2", "Review Text": None, "Star Rating": "x"},
    ]).to_excel(path, index=False)
    rows = read_reviews(path)
    assert rows[0].location_id == "accounts/1/locations/2" and rows[0].star_rating == 4.0
    assert rows[0].language == "Hindi" and rows[0].sentiment == "Positive" and rows[0].reviewer_name == "Asha"
    assert rows[1].review_text == "" and rows[1].star_rating is None and rows[1].brand_name == ""


def test_read_reviews_requires_columns(tmp_path: Path) -> None:
    path = tmp_path / "bad.xlsx"
    pd.DataFrame([{"Review ID": "R1"}]).to_excel(path, index=False)
    with pytest.raises(ValueError, match="review text"):
        read_reviews(path)


def test_sample_input_is_valid() -> None:
    rows = read_reviews(Path(__file__).resolve().parents[1] / "samples" / "reviews_input.xlsx")
    assert len(rows) >= 12 and len({r.review_id for r in rows}) == len(rows)


def test_write_results_and_read_approvals_roundtrip(tmp_path: Path) -> None:
    records = [
        ResponseRecord(review_id="R1", response="Hello", approval_status="Pending", uniqueness_score=0.91, approval_required=True),
        ResponseRecord(review_id="R2", response="Hi", approval_status="Approved"),
    ]
    out = tmp_path / "out.xlsx"
    write_results(records, out)
    frame = pd.read_excel(out)
    assert list(frame.columns) == OUTPUT_COLUMNS
    assert frame.loc[0, "Approval Required"] == "Yes" and frame.loc[0, "Response Uniqueness Score"] == 0.91

    frame.loc[0, "Approval Status"] = "approved"
    frame.loc[1, "Approval Status"] = "Rejected"
    frame.to_excel(out, index=False)
    assert read_approvals(out) == [Decision("R1", "Approved", "Hello"), Decision("R2", "Rejected", "Hi")]


def test_publish_approved_updates_history(history) -> None:
    history.save(ResponseRecord(review_id="R1", response="Reply one", status="Success", approval_status="Approved", processed_at="1"))
    history.save(ResponseRecord(review_id="R2", response="", status="Success", approval_status="Approved", processed_at="2"))  # nothing to publish
    history.save(ResponseRecord(review_id="R3", response="Pending reply", status="Success", approval_status="Pending", processed_at="3"))
    history.save(ResponseRecord(review_id="R4", response="Rejected reply", status="Success", approval_status="Rejected", processed_at="4"))

    publisher = MockPublisher()
    touched = publish_approved(history, publisher)
    assert [r.review_id for r in touched] == ["R1", "R2"] and publisher.published == ["R1"]
    assert history.get("R1").publishing_status == "Published" and history.get("R1").published_at
    assert history.get("R2").publishing_status == "Failed" and "empty" in history.get("R2").error
    assert history.get("R3").publishing_status == "Pending" and history.get("R4").publishing_status == "Pending"
    assert publish_approved(history, publisher) == []  # idempotent: nothing left to publish


def test_gbp_publisher_validates_configuration() -> None:
    with pytest.raises(ValueError):
        GBPPublisher("")
    publisher = GBPPublisher("token")
    with pytest.raises(PublishError, match="accounts/"):
        publisher.publish(ResponseRecord(review_id="R1", location_id="loc-1", response="x"))
