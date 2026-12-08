import pytest
from conftest import FakeEmbedder

from review_response.history import ResponseHistory, ResponseRecord, cosine_similarity


def _record(review_id: str, response: str, location_id: str = "loc-1", brand: str = "Spice Garden", **extra) -> ResponseRecord:
    return ResponseRecord(review_id=review_id, location_id=location_id, brand_name=brand, response=response,
                          embedding=FakeEmbedder().embed(response), processed_at=f"2026-12-08 10:00:0{review_id[-1]}", **extra)


def test_save_get_roundtrip_preserves_types(history: ResponseHistory) -> None:
    history.save(_record("R1", "Lovely to have you", approval_required=False, approval_status="Approved", attempts=2, star_rating=4.0))
    loaded = history.get("R1")
    assert loaded.approval_required is False and loaded.attempts == 2 and loaded.star_rating == 4.0
    assert loaded.embedding and len(loaded.embedding) == 64
    assert history.get("missing") is None and history.count() == 1


def test_save_replaces_existing_review(history: ResponseHistory) -> None:
    history.save(_record("R1", "first"))
    history.save(_record("R1", "second"))
    assert history.count() == 1 and history.get("R1").response == "second"


def test_update_lifecycle_fields_only(history: ResponseHistory) -> None:
    history.save(_record("R1", "x"))
    assert history.update("R1", approval_status="Approved", publishing_status="Published", published_at="2026-12-08 11:00:00")
    assert history.get("R1").publishing_status == "Published"
    assert not history.update("R9", approval_status="Approved")
    with pytest.raises(ValueError, match="cannot update"):
        history.update("R1", brand_name="hacked")


def test_list_filters(history: ResponseHistory) -> None:
    history.save(_record("R1", "a", approval_status="Pending"))
    history.save(_record("R2", "b", approval_status="Approved", publishing_status="Pending"))
    history.save(_record("R3", "c", approval_status="Approved", publishing_status="Published"))
    assert [r.review_id for r in history.list()] == ["R1", "R2", "R3"]
    assert [r.review_id for r in history.list(approval_status="Approved", publishing_status="Pending")] == ["R2"]


def test_recent_responses_split_store_and_brand(history: ResponseHistory) -> None:
    history.save(_record("R1", "store one reply", location_id="loc-1"))
    history.save(_record("R2", "store two reply", location_id="loc-2"))
    history.save(_record("R3", "other brand reply", location_id="loc-9", brand="Domino's"))
    store, brand = history.recent_responses("spice garden", "loc-1", limit=5)
    assert store == ["store one reply"] and brand == ["store two reply"]


def test_most_similar_scopes_and_exclusion(history: ResponseHistory) -> None:
    history.save(_record("R1", "we loved having you here", location_id="loc-1"))
    history.save(_record("R2", "we loved having you here", location_id="loc-2"))
    history.save(_record("R3", "we loved having you here", location_id="loc-9", brand="Domino's"))
    embedding = FakeEmbedder().embed("we loved having you here")

    text = "we loved having you here"
    match = history.most_similar(embedding, text, "Spice Garden", "loc-1")
    assert match.similarity == 1.0 and match.cosine == 1.0 and match.lexical == 1.0 and match.scope == "store" and match.review_id == "R1"
    match = history.most_similar(embedding, text, "Spice Garden", "loc-1", exclude_review_id="R1")
    assert match.review_id == "R2" and match.scope == "brand"
    assert history.most_similar(embedding, text, "Unknown Brand", "loc-0") is None
    other = "completely different words entirely"
    assert history.most_similar(FakeEmbedder().embed(other), other, "Spice Garden", "loc-1").similarity < 0.3
    # same meaning, different phrasing: wording share is 0 so the combined score is half the cosine
    paraphrase = "you here loved we having"  # same bag of words → cosine 1.0; no shared trigram
    match = history.most_similar(FakeEmbedder().embed(paraphrase), paraphrase, "Spice Garden", "loc-1")
    assert match.cosine == 1.0 and match.lexical == 0.0 and match.similarity == 0.5
    # mandated phrases are ignored in the wording comparison
    history.save(_record("R4", "Glad you came. Spice Garden family", location_id="loc-1"))
    signed = "Lovely to see you. Spice Garden family"
    assert history.most_similar(FakeEmbedder().embed(signed), signed, "Spice Garden", "loc-1", ignore_phrases=("Spice Garden family",)).lexical == 0.0


def test_cosine_similarity_handles_zero_vectors() -> None:
    import numpy as np

    assert cosine_similarity(np.zeros(3), np.ones(3)) == 0.0
    assert cosine_similarity(np.ones(3), np.ones(3)) == pytest.approx(1.0)


def test_brand_book_merges_defaults_and_is_case_insensitive(brands) -> None:
    dominos = brands.get("domino's")
    assert dominos.brand_name == "domino's" and "upbeat" in dominos.tone and dominos.sign_off == "Team Domino's"
    assert "thank you for your valuable feedback" in dominos.banned_phrases  # inherited from default
    assert dominos.template_for("Negative").startswith("Acknowledge")  # inherited template
    assert dominos.require_approval_for == ("Negative", "Mixed")

    icici = brands.get("ICICI Bank")
    assert icici.require_approval_for == ("Negative", "Mixed", "Neutral")  # brand override

    unknown = brands.get("New Brand")
    assert unknown.brand_name == "New Brand" and unknown.tone == brands.default.tone
    assert brands.get("").brand_name == "the business"
