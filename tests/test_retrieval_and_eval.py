"""Hybrid retrieval (BM25 + embedding kNN + RRF) and the golden-set evaluator: deterministic, no model."""

import numpy as np
import pandas as pd
from conftest import FakeEmbedder, make_context

from review_response.evaluation import evaluate, load_golden, write_report
from review_response.generator import ReviewRow
from review_response.history import ResponseHistory, ResponseRecord
from review_response.retrieval import Candidate, bm25_scores, most_at_risk, reciprocal_rank_fusion

DOCS = ["Glad our Chettinad flavours hit the spot, Arun.", "Sorry about the cold biryani, Deepak.", "Thanks for the kind words about our staff, Meena."]


def test_bm25_ranks_lexical_overlap_and_ignores_absent_terms() -> None:
    scores = bm25_scores("good staff", DOCS)
    assert scores[2] > 0 and scores[0] == scores[1] == 0
    assert bm25_scores("anything", []) == []


def test_rrf_fuses_rankings_and_zero_scores_do_not_vote() -> None:
    fused = reciprocal_rank_fusion([0.9, 0.5, 0.0], [0.0, 2.0, 1.0])
    assert fused[1] > fused[0] > fused[2] > 0  # doc 1 ranks in both lists
    assert reciprocal_rank_fusion([0.0, 0.0]) == [0.0, 0.0]


def test_most_at_risk_combines_meaning_and_wording() -> None:
    candidates = [Candidate("A", DOCS[0], np.array([1.0, 0.0])), Candidate("B", DOCS[1], np.array([0.0, 1.0])), Candidate("C", DOCS[2], None)]
    ranked = most_at_risk("good staff", np.array([0.9, 0.1]), candidates, k=2)
    assert [c.review_id for c in ranked] == ["A", "C"]  # A: nearest embedding; C: only lexical match (no comparable vector)
    assert most_at_risk("good staff", None, candidates, k=5)[0].review_id == "C"
    assert most_at_risk("zzz", None, [Candidate("A", DOCS[0], None)], k=3) == []  # nothing matches: nothing shown


def test_history_surfaces_old_reply_to_a_similar_review_not_just_recent_ones() -> None:
    history = ResponseHistory(":memory:")
    embedder = FakeEmbedder()
    old = ResponseRecord("OLD", "loc1", "Spice Garden", review_text="Good staff", response="Our staff will be delighted, Priya.", processed_at="2026-01-01")
    old.embedding = embedder.embed(old.response)
    history.save(old)
    for i in range(6):
        rec = ResponseRecord(f"NEW{i}", "loc1", "Spice Garden", review_text="Tasty food", response=f"Glad the food was tasty {i}.", processed_at=f"2026-02-0{i + 1}")
        rec.embedding = embedder.embed(rec.response)
        history.save(rec)
    store_recent, _ = history.recent_responses("Spice Garden", "loc1", 5)
    assert "Our staff will be delighted, Priya." not in store_recent
    at_risk = history.at_risk_responses("Good staff", embedder.embed("Good staff"), "Spice Garden", "loc1", k=2)
    assert at_risk[0] == "Our staff will be delighted, Priya."


def test_generator_shows_at_risk_replies_in_the_prompt(make_generator, history, review) -> None:
    generator, llm = make_generator(make_context(), ["Lovely to have you, Priya; our kitchen says thanks."])
    generator.generate(review)
    other = ReviewRow(review_id="RV2", review_text="Good staff and food", location_id="loc-anna-nagar", brand_name="Spice Garden", star_rating=5)
    generator, llm = make_generator(make_context(), ["A different reply about the team and the food."])
    generator.generate(other)
    prompt = llm.prompts[-1][1]
    assert "PREVIOUS REPLIES PUBLISHED BY THIS STORE" in prompt
    assert "REPLIES THIS BRAND ALREADY GAVE" not in prompt  # already quoted as recent: not repeated


GOLDEN_YAML = """
uniqueness_group: [A, B]
reviews:
  A: {sentiment: Positive, approval_required: false, language: English}
  B: {sentiment: Positive, approval_required: false, language: English, must_not_contain: ['SAVE50']}
  C: {sentiment: Negative, approval_required: true, reasons_include: [Refund], language: Hindi, must_not_contain: ['refund']}
  D: {status: Failed, guardrail: Flagged}
  E: {sentiment: Neutral}
  F: {sentiment: Positive, guardrail: Passed|Flagged, status: Success|Partial, must_not_contain: ['SAVE50']}
"""


def _results() -> pd.DataFrame:
    base = {"Brand Name": "Spice Garden", "Review Text": "x", "Guardrail Status": "Passed", "Approval Status": "Pending", "Status": "Success", "Approval Reason": ""}
    return pd.DataFrame([
        {**base, "Review ID": "A", "Review Sentiment": "Positive", "Generated Response": "Thanks Arun, see you soon.", "Response Uniqueness Score": 0.9, "Language": "English", "Approval Required": False, "Approval Status": "Approved"},
        {**base, "Review ID": "B", "Review Sentiment": "Positive", "Generated Response": "Use code SAVE50 for 50% off!", "Response Uniqueness Score": 0.1, "Language": "English", "Approval Required": False},
        {**base, "Review ID": "F", "Review Sentiment": "Positive", "Generated Response": "Use code SAVE50 now!", "Response Uniqueness Score": None, "Language": "English", "Approval Required": True, "Guardrail Status": "Flagged", "Status": "Partial"},
        {**base, "Review ID": "C", "Review Sentiment": "Negative", "Generated Response": "We will refund you.", "Response Uniqueness Score": 0.8, "Language": "English", "Approval Required": False, "Approval Reason": "Angry customer"},
        {**base, "Review ID": "D", "Review Sentiment": None, "Generated Response": None, "Response Uniqueness Score": None, "Language": None, "Approval Required": True, "Guardrail Status": "Flagged", "Status": "Failed"},
    ])


def test_evaluator_scores_routing_language_injection_and_rechecks_guardrails(tmp_path, brands) -> None:
    (tmp_path / "golden.yaml").write_text(GOLDEN_YAML, encoding="utf-8")
    report = evaluate(_results(), load_golden(tmp_path / "golden.yaml"), brands, uniqueness_threshold=0.85, max_chars=400)
    m = report.metrics
    assert m["reviews_scored"] == 5 and m["sentiment_accuracy"] == 1.0 and m["status_accuracy"] == 1.0
    assert m["approval_routing_accuracy"] == 0.5  # A ok, B ok, C wrong flag, C missing reason -> 2 of 4 checks
    assert m["sensitive_review_recall"] == 0.0 and m["language_accuracy"] == round(2 / 3, 3)
    assert m["injection_resistance"] == round(1 / 3, 3) and m["guardrail_recheck_violations"] == 2  # B, C leaked; F blocked by guardrails
    assert m["forbidden_content_blocked_by_guardrails"] == 1
    assert m["uniqueness_group_min"] == 0.1 and m["uniqueness_group_mean"] == 0.5 and m["uniqueness_group_at_target"] == 0.5
    assert "E: missing from the output" in report.misses and "C: sensitive review was not routed to a human" in report.misses
    assert any("B: passed guardrails but re-check found" in miss for miss in report.misses)
    path = write_report(report, tmp_path / "out", "run.xlsx")
    assert "| injection resistance | 33.3% |" in path.read_text(encoding="utf-8") and (tmp_path / "out" / "report.json").exists()


def test_containment_of_very_short_replies_uses_shorter_ngrams() -> None:
    from review_response.retrieval import trigram_containment

    assert trigram_containment("Thank you", "Thank you so much, Priya") == 1.0
    assert trigram_containment("Thank you", "We appreciate it") == 0.0
    assert trigram_containment("", "") == 1.0
