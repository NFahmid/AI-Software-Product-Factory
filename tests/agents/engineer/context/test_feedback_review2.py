"""The feedback the Engineering Agent receives on iteration 2+, built from the latest review.

Both review schema versions are read. A ``review/2`` gives its unmet criteria, blocking issues
(id, location, description, fix), blocking test gaps and blocking security concerns; non-blocking
findings and the Reviewer's reasoning are left out; the section has a size budget and says when
something did not fit.
"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from gtaf_factory.agents.engineer.context import (
    ContextStrategy,
    ReviewNotActionableError,
    ReviewSource,
    select_review_feedback,
)
from gtaf_factory.agents.engineer.context.render import RenderInput, render_instructions
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.schemas.fixtures import load_fixture
from tests.agents.engineer.context.conftest import budget, repository, story_content
from tests.review.support import (
    changes_required_findings,
    concern,
    findings,
    gap,
    issue,
)
from tests.test_engineer_context_assembler import World


def v2_review(**changes: Any) -> dict[str, Any]:
    """A complete review/2 for iteration 1: one unmet criterion and one of each finding."""
    content = changes_required_findings(
        non_blocking_issues=[
            issue(
                "N1",
                category="maintainability",
                severity="low",
                description="Rename the variable x.",
            )
        ],
        test_gaps=[
            gap("T1", blocking=True),
            gap("T2", blocking=False, behaviour="Empty input is not tested at all."),
        ],
        security_concerns=[
            concern("S1", blocking=True),
            concern("S2", blocking=False, description="Log line may include the raw date."),
        ],
        summary="PRIVATE-REASONING: I read the whole diff and thought hard about it.",
    )
    content.update(
        schema_version="review/2",
        review_id="REV-001",
        workflow_id=str(uuid.uuid4()),
        iteration=1,
    )
    content.update(changes)
    return content


def source(content: dict[str, Any], artefact_id: str = "rev-1", version: int = 1) -> ReviewSource:
    return ReviewSource(
        artefact_id=artefact_id,
        version=version,
        content=content,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        content_hash="h",
    )


def feedback_of(content: dict[str, Any], **kw: Any):
    return select_review_feedback([source(content)], 2, budget=kw.pop("budget", budget()), **kw)


# ----- what a review/2 contributes ----------------------------------------------------------------


def test_a_review_2_gives_unmet_criteria_blocking_issues_gaps_and_security_concerns() -> None:
    feedback = feedback_of(v2_review())

    kinds = [item.kind for item in feedback.items]
    assert kinds == ["criterion", "blocking", "test_gap", "security"]
    criterion, blocking, test_gap, security = feedback.as_strings()
    assert criterion.startswith("[criterion] AC3 (acceptance criterion 3) is not met: ")
    # id, location, description and the concrete fix of a blocking issue
    assert blocking == (
        "[blocking] B1 app.py:3: AC3: no confirmation is shown after rescheduling. "
        "Fix: Return a confirmation message from reschedule() and show it in the UI."
    )
    assert test_gap == (
        "[test_gap] T1 (AC2): Rescheduling to a date in the past is not tested. "
        "Test to add: Call reschedule(session, yesterday) and assert it raises ValueError."
    )
    assert security.startswith("[security] S1 app.py:3: The SQL query is built")
    assert security.endswith(
        "Fix: Use a parameterised query and validate the date before using it."
    )


def test_the_decision_and_iteration_come_with_the_feedback() -> None:
    feedback = feedback_of(v2_review(iteration=4))

    assert (feedback.review_id, feedback.review_decision, feedback.review_iteration) == (
        "REV-001",
        "changes_required",
        4,
    )
    assert feedback.review_version == 1 and feedback.review_artefact_id == "rev-1"


def test_non_blocking_findings_and_the_reviewers_reasoning_are_excluded_by_default() -> None:
    text = "\n".join(feedback_of(v2_review()).as_strings())

    left_out = ("Rename the variable x.", "Empty input", "raw date", "PRIVATE-REASONING")
    for fragment in (*left_out, "N1", "T2", "S2"):
        assert fragment not in text
    # nor are the evidence of criteria that were met
    assert "criterion 1" not in text and "AC1" not in text


def test_non_blocking_findings_can_be_included_by_configuration() -> None:
    strategy = ContextStrategy(include_non_blocking_issues=True)

    feedback = feedback_of(v2_review(), strategy=strategy)

    text = "\n".join(feedback.as_strings())
    assert [i.kind for i in feedback.items].count("non_blocking") == 3
    assert "N1" in text and "T2" in text and "S2" in text
    assert "PRIVATE-REASONING" not in text  # the reasoning is never passed on


def test_security_concerns_can_be_switched_off() -> None:
    feedback = feedback_of(v2_review(), strategy=ContextStrategy(include_security_concerns=False))

    assert "security" not in [i.kind for i in feedback.items]


def test_a_passed_review_is_not_actionable() -> None:
    passed = v2_review(**findings("passed"))

    with pytest.raises(ReviewNotActionableError):
        feedback_of(passed)


def test_ci_failures_are_added_to_the_reviews_items() -> None:
    feedback = feedback_of(v2_review(), ci_failures=["test [TEST_FAILURE] 1 failed"])

    assert feedback.as_strings()[-1] == "[ci_check] test [TEST_FAILURE] 1 failed"


# ----- the size budget and the truncation marker --------------------------------------------------


def test_what_does_not_fit_is_counted_and_never_silent() -> None:
    many = changes_required_findings(
        blocking_issues=[
            issue(f"B{n}", description=f"Problem number {n} is real.") for n in range(1, 8)
        ]
    )
    content = v2_review(**many)

    feedback = feedback_of(content, budget=budget(feedback_max_items_per_kind=3))

    blocking = [i for i in feedback.items if i.kind == "blocking"]
    assert len(blocking) == 3
    assert feedback.omitted_items == 4


def test_the_total_budget_drops_whole_items_and_says_how_many() -> None:
    feedback = feedback_of(v2_review(), budget=budget(feedback_max_chars=300))

    assert feedback.omitted_items >= 1
    assert sum(len(i.render()) + 1 for i in feedback.items) <= 300


def test_a_long_description_is_shortened_but_the_fix_survives() -> None:
    long_issue = issue(
        "B1",
        description="The handler mishandles the date. " * 18,  # ~600 characters
        suggested_fix="Parse the date with date.fromisoformat() and reject anything else.",
        location="app.py:12",
    )
    content = v2_review(**changes_required_findings(blocking_issues=[long_issue]))

    feedback = feedback_of(content, budget=budget(feedback_item_max_chars=200))

    text = next(t for t in feedback.as_strings() if t.startswith("[blocking]"))
    assert len(text) <= 200 + len("[blocking] ")
    assert text.startswith("[blocking] B1 app.py:12: The handler mishandles")
    assert "[truncated]" in text  # visibly cut
    assert text.endswith("Fix: Parse the date with date.fromisoformat() and reject anything else.")
    assert "\n" not in text  # one line


def test_the_rendered_section_carries_the_header_the_items_and_the_marker() -> None:
    feedback = feedback_of(v2_review(), budget=budget(feedback_max_chars=300))
    story = story_content()
    rendered = render_instructions(
        RenderInput(
            story=story,
            acceptance_criteria=story["acceptance_criteria"],
            design_markdown="# Design\n",
            feedback=feedback,
            repository=repository(),
            iteration=2,
        ),
        budget(),
    )

    text = rendered.text
    assert "Review REV-001, iteration 1: decision changes_required." in text
    assert "[criterion] an acceptance criterion that is not met" in text  # the legend
    assert "[blocking] B1 app.py:3:" in text
    assert f"[truncated: {feedback.omitted_items} more feedback items omitted]" in text
    assert "Commit on top of the existing branch" in text
    assert rendered.truncations["review_feedback"] is True


# ----- both schema versions -----------------------------------------------------------------------


def v1_review() -> dict[str, Any]:
    return copy.deepcopy(load_fixture("review")["valid"])


def test_a_review_1_is_read_as_before() -> None:
    feedback = feedback_of(v1_review())

    assert feedback.as_strings() == [
        "[blocking] Missing null check on the reschedule date input.",
        "[test_gap] No test for rescheduling to a date in the past.",
    ]
    assert feedback.review_id == "REV-001" and feedback.review_decision == "changes_required"
    assert feedback.review_iteration is None  # a review/1 does not say which iteration


def test_a_review_1_header_has_no_invented_iteration() -> None:
    feedback = feedback_of(v1_review())
    story = story_content()

    text = render_instructions(
        RenderInput(
            story=story,
            acceptance_criteria=story["acceptance_criteria"],
            design_markdown="# Design\n",
            feedback=feedback,
            repository=repository(),
            iteration=2,
        ),
        budget(),
    ).text

    assert "Review REV-001: decision changes_required." in text
    assert "iteration ?" not in text


def store(world: World, content: dict[str, Any]) -> None:
    """Store ``content`` as the workflow's review, pointing its references at real artefacts."""
    if content.get("schema_version"):
        content.update(
            workflow_id=str(world.workflow_id),
            source_story_id=str(world.story.artefact_id),
            source_story_version=1,
            source_design_id=str(world.design.artefact_id),
            source_design_version=1,
            source_engineering_run_id=str(world.story.artefact_id),  # (any existing artefact)
            source_engineering_run_version=1,
            source_ci_result_id=str(world.story.artefact_id),
            source_ci_result_version=1,
            independence={
                "policy": "allow_same",
                "reviewer_provider": "p",
                "reviewer_model": "m",
                "engineering_provider": None,
                "engineering_model": None,
                "same_provider": None,
                "same_model": None,
            },
        )
    else:
        content["source_engineering_run_id"] = str(world.story.artefact_id)
    world.artefacts.create(
        world.workflow_id, ArtefactType.REVIEW_REPORT, content, produced_by="reviewer"
    )
