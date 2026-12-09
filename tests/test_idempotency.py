"""Re-running any step must not duplicate, re-publish or silently overwrite what a human decided."""

from __future__ import annotations

from conftest import make_context

from review_response.approvals import apply_decision
from review_response.excel_io import Decision
from review_response.publisher import MockPublisher, publish_approved

GOOD = "Priya, lovely to hear the staff looked after you. See you again at Anna Nagar soon!"
GOOD_2 = "Thanks Priya, the Anna Nagar team will be glad the staff stood out for you."


def test_generating_the_same_review_twice_keeps_one_row(make_generator, history, review) -> None:
    generator, _ = make_generator(make_context("Positive"), [GOOD, GOOD_2])
    generator.generate(review)
    generator.generate(review)
    assert history.count() == 1


def test_publishing_twice_publishes_once(make_generator, history, review) -> None:
    generator, _ = make_generator(make_context("Positive"), [GOOD])
    generator.generate(review)  # positive, auto-approved
    publisher = MockPublisher()
    first = publish_approved(history, publisher)
    second = publish_approved(history, publisher)
    assert [r.review_id for r in first] == ["RV1"] and second == []
    assert history.get("RV1").publishing_status == "Published"


def test_approving_twice_is_harmless_and_a_published_reply_survives_a_re_run(make_generator, history, review, brands, config) -> None:
    generator, _ = make_generator(make_context("Negative"), [GOOD, GOOD_2])
    generator.generate(review)  # negative: pending approval
    assert apply_decision(history, Decision("RV1", "Approved", ""), brands, config).applied
    assert apply_decision(history, Decision("RV1", "Approved", ""), brands, config).applied
    publish_approved(history, MockPublisher())
    again = generator.generate(review)
    assert again.reused and again.response == GOOD and history.get("RV1").publishing_status == "Published"
