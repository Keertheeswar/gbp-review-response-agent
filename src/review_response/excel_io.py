"""Excel input parsing, report writing, and reading human approval decisions back from Excel."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import pandas as pd

from .generator import ReviewRow
from .history import ResponseRecord

INPUT_COLUMNS = {
    "review id": "review_id",
    "review text": "review_text",
    "gbp location id": "location_id",
    "business name": "business_name",
    "brand name": "brand_name",
    "business category": "business_category",
    "star rating": "star_rating",
    "reviewer name": "reviewer_name",
    "review date": "review_date",
    "language": "language",
    "review sentiment": "sentiment",
}
REQUIRED_COLUMNS = ("review id", "review text")

OUTPUT_COLUMNS = [
    "Review ID", "GBP Location ID", "Brand Name", "Business Name", "Review Text", "Star Rating",
    "Review Sentiment", "Rating Consistency", "Generated Response", "Response Uniqueness Score", "Contextual Relevance", "Language",
    "Guardrail Status", "Guardrail Notes", "Approval Required", "Approval Reason", "Approval Status",
    "Publishing Status", "Published Date", "Attempts", "Processing Date", "Status", "Error Details",
]


def read_reviews(source: str | Path | IO[bytes]) -> list[ReviewRow]:
    """Read the first sheet into ReviewRow objects. Header names are case-insensitive."""
    frame = _load_sheet(source)
    return [_to_row(raw) for raw in frame.to_dict(orient="records")]


def _to_row(raw: dict[str, object]) -> ReviewRow:
    def get(key: str) -> str:
        return str(raw.get(key, "")).strip()

    return ReviewRow(
        review_id=get("review_id"), review_text=get("review_text"), location_id=get("location_id"),
        business_name=get("business_name"), brand_name=get("brand_name"), business_category=get("business_category"),
        star_rating=_to_rating(get("star_rating")), reviewer_name=get("reviewer_name"), review_date=get("review_date"),
        language=get("language"), sentiment=get("sentiment"),
    )


def _load_sheet(source: str | Path | IO[bytes]) -> pd.DataFrame:
    """Read the first sheet, normalise headers, drop blank rows and validate the Review ID column."""
    raw = pd.read_excel(source, dtype=str, keep_default_na=False, header=None)
    headers = [str(c).strip().lower() for c in raw.iloc[0]] if len(raw) else []
    duplicate_headers = sorted(c for c, n in Counter(headers).items() if n > 1 and c)  # pandas would silently rename the second one
    if duplicate_headers:
        raise ValueError(f"duplicate column header(s): {', '.join(duplicate_headers)}")
    frame = raw.iloc[1:].set_axis(headers, axis=1).replace("", pd.NA).dropna(how="all")  # blank rows left by hand-editing are ignored
    missing = [c for c in REQUIRED_COLUMNS if c not in frame.columns]
    if missing:
        raise ValueError(f"input file is missing required column(s): {', '.join(missing)}")
    frame = frame.rename(columns=INPUT_COLUMNS).fillna("")
    ids = [str(v).strip() for v in frame["review_id"]]
    for position, review_id in enumerate(ids):
        if not review_id:
            raise ValueError(f"row {int(frame.index[position]) + 1} has an empty Review ID")  # index 1 is the first data row: Excel row 2
    duplicate_ids = sorted(i for i, n in Counter(ids).items() if n > 1)
    if duplicate_ids:
        raise ValueError(f"duplicate Review ID(s): {', '.join(duplicate_ids)}")
    return frame


def _to_rating(value: str) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def results_frame(records: list[ResponseRecord]) -> pd.DataFrame:
    rows = [
        {
            "Review ID": r.review_id, "GBP Location ID": r.location_id, "Brand Name": r.brand_name,
            "Business Name": r.business_name, "Review Text": r.review_text, "Star Rating": r.star_rating,
            "Review Sentiment": r.sentiment, "Rating Consistency": r.rating_check, "Generated Response": r.response,
            "Response Uniqueness Score": r.uniqueness_score, "Contextual Relevance": r.contextual_relevance,
            "Language": r.language, "Guardrail Status": r.guardrail_status, "Guardrail Notes": r.guardrail_notes,
            "Approval Required": "Yes" if r.approval_required else "No", "Approval Reason": r.approval_reason,
            "Approval Status": r.approval_status, "Publishing Status": r.publishing_status,
            "Published Date": r.published_at, "Attempts": r.attempts, "Processing Date": r.processed_at,
            "Status": r.status, "Error Details": r.error,
        }
        for r in records
    ]
    return pd.DataFrame(rows, columns=OUTPUT_COLUMNS)


def write_results(records: list[ResponseRecord], target: str | Path | IO[bytes]) -> None:
    frame = results_frame(records)
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Responses", index=False)
        _autosize(writer.sheets["Responses"], frame)


@dataclass(frozen=True)
class Decision:
    """A reviewer's decision read back from an edited report."""

    review_id: str
    status: str  # Approved | Rejected
    response: str  # the (possibly edited) reply text, '' when the column is absent


def read_approvals(source: str | Path | IO[bytes]) -> list[Decision]:
    """Read Approved / Rejected decisions (and any edited reply text) from an exported report."""
    frame = pd.read_excel(source, dtype=str, keep_default_na=False)
    frame.columns = [str(c).strip().lower() for c in frame.columns]
    if "review id" not in frame.columns or "approval status" not in frame.columns:
        raise ValueError("approval file needs 'Review ID' and 'Approval Status' columns")
    responses = frame["generated response"] if "generated response" in frame.columns else [""] * len(frame)
    decisions = []
    for review_id, status, response in zip(frame["review id"], frame["approval status"], responses, strict=True):
        status = status.strip().title()
        if status in ("Approved", "Rejected") and review_id.strip():
            decisions.append(Decision(review_id.strip(), status, str(response).strip()))
    return decisions


def _autosize(sheet, frame: pd.DataFrame, max_width: int = 70) -> None:  # noqa: ANN001 - openpyxl worksheet
    """Set readable column widths and make sure no cell is interpreted as a formula."""
    from openpyxl.utils import get_column_letter

    for index, column in enumerate(frame.columns, start=1):
        longest = max([len(str(column))] + [len(str(v)) for v in frame[column].head(200)])
        sheet.column_dimensions[get_column_letter(index)].width = min(max_width, longest + 2)
    for row in sheet.iter_rows():
        for cell in row:
            if cell.data_type == "f":  # text beginning with '=' (review or reply content) must stay text, never a formula
                cell.data_type = "s"
