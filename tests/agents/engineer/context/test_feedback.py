from __future__ import annotations

import pytest

from gtaf_factory.agents.engineer.context import (
    ContextStrategy,
    NoReviewFeedbackError,
    ReviewNotActionableError,
    ci_failures_from_artefact,
    select_review_feedback,
)
from gtaf_factory.agents.engineer.context.feedback import latest_review
from tests.agents.engineer.context.conftest import budget, review_source


def test_iteration_one_is_empty_even_if_reviews_exist() -> None:
    feedback = select_review_feedback([review_source(1)], 1)
    assert feedback.items == [] and feedback.as_strings() == []
    assert feedback.review_artefact_id is None


def test_iteration_two_has_blocking_issues_and_test_gaps_only() -> None:
    feedback = select_review_feedback([review_source(1)], 2, budget=budget())
    assert feedback.as_strings() == ["[blocking] blocking 1", "[test_gap] gap 1"]
    assert feedback.review_id == "REV-001"


def test_only_the_latest_review_is_used() -> None:
    old = review_source(1, blocking=["old problem"], age_minutes=0)
    new = review_source(2, blocking=["new problem"], test_gaps=[], age_minutes=10)
    for ordering in ([old, new], [new, old]):
        feedback = select_review_feedback(ordering, 3, budget=budget())
        assert feedback.as_strings() == ["[blocking] new problem"]
        assert feedback.review_id == "REV-002"


def test_non_blocking_issues_are_excluded_by_default_and_opt_in() -> None:
    reviews = [review_source(1, non_blocking=["rename this variable"])]
    default = select_review_feedback(reviews, 2, budget=budget())
    assert not any("rename" in text for text in default.as_strings())
    strategy = ContextStrategy(include_non_blocking_issues=True)
    opted_in = select_review_feedback(reviews, 2, budget=budget(), strategy=strategy)
    assert "[non_blocking] rename this variable" in opted_in.as_strings()


def test_security_concerns_included_unless_switched_off() -> None:
    reviews = [review_source(1, security=["SQL injection in search"])]
    assert (
        "[security] SQL injection in search"
        in select_review_feedback(reviews, 2, budget=budget()).as_strings()
    )
    off = select_review_feedback(
        reviews, 2, budget=budget(), strategy=ContextStrategy(include_security_concerns=False)
    )
    assert not any("injection" in text for text in off.as_strings())


def test_items_are_short_single_line_and_deduplicated() -> None:
    long_issue = "word " * 400
    reviews = [
        review_source(
            1, blocking=["  fix\n   the   bug  ", "fix the bug", "", long_issue], test_gaps=[]
        )
    ]
    feedback = select_review_feedback(reviews, 2, budget=budget(feedback_item_max_chars=100))
    texts = [item.text for item in feedback.items]
    assert texts[0] == "fix the bug" and len(texts) == 2
    assert len(texts[1]) <= 100 and "[truncated: " in texts[1]
    assert all("\n" not in text for text in texts)


def test_item_count_and_total_caps_report_what_was_omitted() -> None:
    many = [f"issue number {i}" for i in range(30)]
    reviews = [review_source(1, blocking=many, test_gaps=[])]
    capped = select_review_feedback(reviews, 2, budget=budget(feedback_max_items_per_kind=5))
    assert len(capped.items) == 5 and capped.omitted_items == 25
    small = select_review_feedback(reviews, 2, budget=budget(feedback_max_chars=100))
    assert small.omitted_items > 0 and sum(len(i.render()) + 1 for i in small.items) <= 100


def test_iteration_two_without_any_review_is_an_error() -> None:
    with pytest.raises(NoReviewFeedbackError, match="iteration 2"):
        select_review_feedback([], 2)


def test_a_passed_review_is_not_actionable() -> None:
    with pytest.raises(ReviewNotActionableError):
        select_review_feedback([review_source(1, decision="passed")], 2)


def test_latest_review_is_deterministic_on_ties() -> None:
    a = review_source(1, artefact_id="aaa")
    b = review_source(2, artefact_id="bbb")
    same_time_b = b.__class__(
        artefact_id=b.artefact_id, version=1, content=b.content, created_at=a.created_at
    )
    assert latest_review([a, same_time_b]).artefact_id == "bbb"  # type: ignore[union-attr]
    assert latest_review([]) is None


def test_ci_failures_hook_is_an_explicit_empty_placeholder() -> None:
    # TODO: CI_RESULT has no schema yet; this must keep returning [] until it does.
    assert ci_failures_from_artefact(None) == []
    assert ci_failures_from_artefact({"anything": "else"}) == []


def test_ci_failures_are_appended_when_provided() -> None:
    feedback = select_review_feedback(
        [review_source(1, blocking=[], test_gaps=[])],
        2,
        budget=budget(),
        ci_failures=["pytest: 2 failed", "ruff: E501"],
    )
    assert feedback.as_strings() == ["[ci_check] pytest: 2 failed", "[ci_check] ruff: E501"]


def test_rejects_iteration_below_one() -> None:
    with pytest.raises(ValueError):
        select_review_feedback([], 0)


# ----- CI-only feedback: the iteration before was stopped by the CI gate ----------


def test_iteration_two_can_be_fed_by_ci_failures_alone() -> None:
    feedback = select_review_feedback(
        [], 2, ci_failures=["test [TEST_FAILURE] 'test' failed with exit code 1 | output tail: x"]
    )

    assert feedback.as_strings() == [
        "[ci_check] test [TEST_FAILURE] 'test' failed with exit code 1 | output tail: x"
    ]
    assert feedback.review_artefact_id is None and feedback.review_version is None
    assert feedback.omitted_items == 0


def test_without_a_review_and_without_ci_failures_it_is_still_an_error() -> None:
    with pytest.raises(NoReviewFeedbackError, match="neither"):
        select_review_feedback([], 2, ci_failures=[])


def test_iteration_one_ignores_ci_failures() -> None:
    assert select_review_feedback([], 1, ci_failures=["anything"]).items == []


def test_ci_failures_are_clipped_to_the_item_limit_like_any_feedback() -> None:
    long_line = "build [BUILD_FAILURE] " + "x" * 5000
    feedback = select_review_feedback([], 2, budget=budget(), ci_failures=[long_line])
    (item,) = feedback.items
    assert len(item.text) <= budget().feedback_item_max_chars + 40
    assert "[truncated" in item.text
