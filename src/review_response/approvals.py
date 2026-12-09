"""Human-in-the-loop decisions: approve / reject, optionally with an edited reply that is re-checked."""

from __future__ import annotations

from dataclasses import dataclass

from .brands import BrandBook
from .config import EngineConfig
from .excel_io import Decision
from .guardrails import check_response, reply_limit
from .history import ResponseHistory


@dataclass(frozen=True)
class DecisionResult:
    review_id: str
    applied: bool
    message: str


def apply_decision(history: ResponseHistory, decision: Decision, brands: BrandBook, config: EngineConfig) -> DecisionResult:
    """Apply one reviewer decision.

    - An edited reply replaces the stored one and is re-run through the guardrails first.
    - A reply that failed guardrails (status Partial) can only be approved once an edit passes them.
    - Rejections are always applied.
    """
    record = history.get(decision.review_id)
    if record is None:
        return DecisionResult(decision.review_id, False, "not found in history")

    edited = bool(decision.response) and decision.response.strip() != record.response.strip()
    if edited:
        verdict = check_response(
            decision.response, brands.get(record.brand_name), reply_limit(config, record.review_text), record.review_text,
            record.language, (record.business_name, record.brand_name),
        )  # the same rules the generator applied, so a human edit cannot weaken them
        history.save_edited_response(record.review_id, decision.response, verdict.passed, "; ".join(verdict.issues))
        record = history.get(record.review_id)  # reload the fresh guardrail state

    if decision.status == "Approved" and record.status != "Success":  # type: ignore[union-attr]
        reason = record.guardrail_notes or record.error  # type: ignore[union-attr]
        return DecisionResult(decision.review_id, False, f"not approved: reply fails guardrails ({reason}); edit the reply first")

    changes = {"approval_status": decision.status}
    if decision.status == "Approved" and record.publishing_status == "Failed":  # type: ignore[union-attr]
        changes.update(publishing_status="Pending", error="")  # a re-approved reply gets another publish attempt
    history.update(decision.review_id, **changes)
    note = " (reply edited, guardrails re-checked)" if edited else ""
    return DecisionResult(decision.review_id, True, f"{decision.status}{note}")
