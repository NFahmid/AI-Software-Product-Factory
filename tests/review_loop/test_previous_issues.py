"""The Reviewer's context on iteration 2+: the previous review's blocking issues, from the store.

Only the Reviewer's own structured findings of an earlier iteration, shortened, with status
unknown. Reviews of both schema versions are read. The Engineering Agent's account of what it
changed is never part of it (that is covered by the isolation test in tests/review).
"""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.schemas.fixtures import load_fixture
from tests.fakes.diff_source import FakeDiffSource
from tests.review.support import (
    ReviewWorld,
    changes_required_findings,
    dumps,
    findings,
    issue,
)
from tests.validation_engine.support import record_ci


def next_iteration(world: ReviewWorld, n: int) -> None:
    """Engineering run ``n`` and its passed CI result, as the loop would have left them."""
    run = world.add_engineering_run(n)
    run.created_at = world.run.created_at + timedelta(minutes=n)
    world.db.flush()
    record_ci(world.db, world.workflow, run, n)


def user_message(fake: Any, call: int = -1) -> str:
    return str(fake.calls[call][1].content)


def test_iteration_two_gets_the_previous_reviews_blocking_issues(db: Session) -> None:
    world = ReviewWorld(db)
    first_answer = changes_required_findings(
        blocking_issues=[
            issue("B1", description="AC3: no confirmation is shown after rescheduling."),
            issue("B2", description="The reschedule date is not validated at all."),
        ]
    )
    service, fake, _ = world.service(
        [dumps(first_answer), dumps(findings("passed"))], diff_source=FakeDiffSource()
    )
    service.run(world.workflow_id)
    next_iteration(world, 2)

    result = service.run(world.workflow_id)

    text = user_message(fake)
    assert "## 6. Blocking issues of the previous review" in text
    # Where it was and how to fix it travel with the issue, so it is judged, not re-raised.
    assert (
        "- B1: app.py:3: AC3: no confirmation is shown after rescheduling. Suggested fix: "
        "Return a confirmation message from reschedule() and show it in the UI. "
        "(status: unknown)"
    ) in text
    assert "- B2: app.py:3: The reschedule date is not validated at all." in text
    assert "REV-001 found these blocking issues" in text
    # the first review had nothing before it
    assert "## 6." not in str(fake.calls[0][1].content)
    # the manifest names the review that was used
    roles = {a["role"]: a for a in result.manifest["artefacts"]}
    first = ArtefactService(db).get_version(result.review_artefact.artefact_id, 1)
    assert roles["previous_review"]["artefact_id"] == str(first.artefact_id)
    assert roles["previous_review"]["version"] == 1


def test_a_review_1_from_before_day_2_is_read_too(db: Session) -> None:
    world = ReviewWorld(db)
    content = copy.deepcopy(load_fixture("review")["valid"])
    content["source_engineering_run_id"] = str(world.run.artefact_id)
    ArtefactService(db).create(
        world.workflow_id,
        ArtefactType.REVIEW_REPORT,
        content,
        produced_by="reviewer",
        parent_ids=[world.run.artefact_id],
    )
    next_iteration(world, 2)
    service, fake, _ = world.service([dumps(findings("passed"))], diff_source=FakeDiffSource())

    service.run(world.workflow_id)

    text = user_message(fake)
    assert "- V1-1: Missing null check on the reschedule date input. (status: unknown)" in text
    assert "REV-001" in text


def test_a_review_of_the_same_iteration_is_not_a_previous_review(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service(
        [dumps(changes_required_findings()), dumps(findings("passed"))],
        diff_source=FakeDiffSource(),
    )
    service.run(world.workflow_id)
    # another engineering run of the *same* iteration (a replaced run): its review compares
    # nothing with the first one, which judged iteration 1 too
    next_iteration(world, 1)

    service.run(world.workflow_id)

    assert len(fake.calls) == 2
    assert "## 6." not in user_message(fake, 1)


def test_only_the_latest_earlier_iteration_is_used(db: Session) -> None:
    world = ReviewWorld(db)
    one = changes_required_findings(
        blocking_issues=[issue("B1", description="First iteration's own problem.")]
    )
    two = changes_required_findings(
        blocking_issues=[issue("B1", description="Second iteration's own problem.")]
    )
    service, fake, _ = world.service(
        [dumps(one), dumps(two), dumps(findings("passed"))], diff_source=FakeDiffSource()
    )
    service.run(world.workflow_id)
    next_iteration(world, 2)
    service.run(world.workflow_id)
    next_iteration(world, 3)

    service.run(world.workflow_id)

    text = user_message(fake)
    assert "Second iteration's own problem." in text
    assert "First iteration's own problem." not in text
    assert "REV-002" in text


def test_a_previous_review_without_blocking_issues_adds_nothing(db: Session) -> None:
    world = ReviewWorld(db)
    # a `failed`-free, issue-free earlier review cannot exist for changes_required, but a passed
    # one can: nothing to verify, so no section
    service, fake, _ = world.service(
        [dumps(findings("passed")), dumps(findings("passed"))], diff_source=FakeDiffSource()
    )
    service.run(world.workflow_id)
    next_iteration(world, 2)

    service.run(world.workflow_id)

    assert "## 6." not in user_message(fake)


def test_long_previous_issues_are_shortened(db: Session) -> None:
    world = ReviewWorld(db)
    long_issue = issue("B1", description="The handler mishandles the date. " * 18)
    service, fake, _ = world.service(
        [dumps(changes_required_findings(blocking_issues=[long_issue])), dumps(findings("passed"))],
        diff_source=FakeDiffSource(),
    )
    service.run(world.workflow_id)
    next_iteration(world, 2)

    service.run(world.workflow_id)

    line = next(ln for ln in user_message(fake).splitlines() if ln.startswith("- B1:"))
    assert len(line) < 700 and line.count("The handler mishandles the date.") < 18
    assert "…" in line
