"""Invalid and inconsistent answers go through the existing correction retry, with the validator's
own messages; stored review/1 artefacts stay readable next to review/2 ones."""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.integrations.llm.types import LLMRole
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.review import ReviewFailureCategory, ReviewGenerationFailedError
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.schemas.fixtures import load_fixture
from gtaf_factory.schemas.review import ReviewArtefact, ReviewArtefactV1
from tests.review.support import (
    ReviewWorld,
    changes_required_findings,
    concern,
    dumps,
    findings,
    gap,
    issue,
    met,
    not_met,
)

# (what is wrong, the answer, text the correction message must contain)
BAD_ANSWERS: dict[str, tuple[dict[str, Any], str]] = {
    "criterion missing": (findings(criteria_results=[met(1), met(2)]), "AC3 has no entry"),
    "criterion duplicate": (
        findings(criteria_results=[met(1), met(2), met(2), met(3)]),
        "AC2 has 2 entries",
    ),
    "criterion unknown": (
        findings(criteria_results=[met(1), met(2), met(3), met(4)]),
        "'AC4' is not an acceptance criterion",
    ),
    "passed with unmet criterion": (
        findings("passed", criteria_results=[met(1), met(2), not_met(3)]),
        "'not_met' verdict (AC3)",
    ),
    "passed with blocking security": (
        findings("passed", security_concerns=[concern("S1")]),
        "blocking security concern",
    ),
    "nothing actionable": (
        findings("changes_required", non_blocking_issues=[issue("N1", severity="low")]),
        "nothing for the Engineering Agent to act on",
    ),
    # A wrong reference that decides nothing is repaired away (``repair_references``); a "met"
    # verdict left with no real evidence still goes back to the model.
    "unknown file": (
        findings(criteria_results=[{**met(1), "evidence_refs": ["ghost.py:3"]}, met(2), met(3)]),
        "'ghost.py:3' is neither a changed file nor a CI check",
    ),
    "unknown check": (
        findings(criteria_results=[{**met(1), "evidence_refs": ["build"]}, met(2), met(3)]),
        "'build' is neither a changed file nor a CI check",
    ),
    "met without evidence": (
        findings(criteria_results=[{**met(1), "evidence_refs": []}, met(2), met(3)]),
        "AC1 is 'met' but cites no evidence",
    ),
    "duplicate ids": (
        changes_required_findings(test_gaps=[gap("B1")]),
        "id 'B1' is used 2 times",
    ),
    "unknown test gap criterion": (
        findings(test_gaps=[gap("T1", criterion_id="AC9", blocking=False)]),
        "'AC9' is not an acceptance criterion",
    ),
    "volunteered artefact id": (
        {**findings(), "source_story_id": str(uuid.uuid4())},
        "is not an artefact of this review",
    ),
}


def test_a_bad_answer_is_corrected_on_retry_using_the_validators_message(db):
    for name in sorted(BAD_ANSWERS):
        bad, expected = BAD_ANSWERS[name]
        world = ReviewWorld(db)
        service, fake, _ = world.service([dumps(bad), dumps(changes_required_findings())])

        result = service.run(world.workflow_id)

        assert result.attempts == 2
        second = fake.calls[1]
        assert [m.role for m in second] == [
            LLMRole.SYSTEM,
            LLMRole.USER,
            LLMRole.ASSISTANT,
            LLMRole.USER,
        ]
        assert second[2].content == dumps(bad)  # the model sees its own rejected answer
        assert expected in second[3].content  # ... and the validator's precise message
        (retry,) = [
            e
            for e in AuditService(db).list_for_workflow(world.workflow_id)
            if e.event_type is AuditEventType.RETRY
        ]
        meta = retry.event_metadata or {}
        assert expected in meta["reason"]
        assert all({"path", "code", "message"} <= set(d) for d in meta["details"])


def test_a_bad_answer_that_never_improves_fails_with_the_errors_stored(db):
    for name in sorted(BAD_ANSWERS):
        bad, expected = BAD_ANSWERS[name]
        world = ReviewWorld(db)
        service, fake, _ = world.service([dumps(bad)] * 3)

        with pytest.raises(ReviewGenerationFailedError) as raised:
            service.run(world.workflow_id)

        error = raised.value
        assert error.category is ReviewFailureCategory.GUARDRAIL_VIOLATION
        assert error.attempts == 3 and len(fake.calls) == 3
        assert any(expected in e["message"] for e in error.errors)
        (execution,) = [e for e in world.workflow.agent_executions if e.agent_type == "reviewer"]
        assert expected in (execution.error_message or "")  # stored on the execution
        (failed,) = [
            e
            for e in AuditService(db).list_for_workflow(world.workflow_id)
            if e.event_type is AuditEventType.REVIEW_FAILED
        ]
        assert any(expected in d["message"] for d in (failed.event_metadata or {})["errors"])
        assert not [
            a
            for a in ArtefactService(db).get_for_workflow(world.workflow_id)
            if a.type is ArtefactType.REVIEW_REPORT
        ]


def test_everything_wrong_is_reported_in_one_correction_message(db: Session) -> None:
    messy = findings(
        "passed",
        criteria_results=[met(1), met(1), not_met(2)],
        blocking_issues=[issue("B1", location="app.py")],
    )
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(messy), dumps(changes_required_findings())])

    service.run(world.workflow_id)

    feedback = fake.calls[1][3].content
    for expected in (
        "AC1 has 2 entries",
        "AC3 has no entry",
        "'not_met' verdict",
        "blocking_issues has 1 entry",
    ):
        assert expected in feedback


def test_schema_errors_win_over_cross_field_errors_and_use_the_same_retry(db: Session) -> None:
    broken = findings(criteria_results=[{"criterion_id": "AC1"}])  # also misses AC2/AC3
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(broken), dumps(changes_required_findings())])

    service.run(world.workflow_id)

    feedback = fake.calls[1][3].content
    assert "criteria_results[0].verdict [required]" in feedback
    assert "criteria_results[0].evidence [required]" in feedback


def test_a_review_id_or_iteration_the_model_volunteers_is_ignored_not_trusted(
    db: Session,
) -> None:
    answer = {**findings(), "review_id": "REV-777", "iteration": 9, "workflow_id": "nope"}
    world = ReviewWorld(db)
    service, _fake, _ = world.service([dumps(answer)])

    result = service.run(world.workflow_id)

    assert result.content["review_id"] == "REV-001"
    assert result.content["iteration"] == 1
    assert result.content["workflow_id"] == str(world.workflow_id)


def test_the_stored_review_carries_every_source_it_judged_with_its_version(db: Session) -> None:
    world = ReviewWorld(db)
    service, _fake, _ = world.service([dumps(findings())])

    content = service.run(world.workflow_id).content

    assert content["schema_version"] == "review/2"
    assert content["source_story_id"] == str(world.story.artefact_id)
    assert content["source_story_version"] == world.story.version
    assert content["source_design_id"] == str(world.design.artefact_id)
    assert content["source_engineering_run_id"] == str(world.run.artefact_id)
    assert content["source_engineering_run_version"] == world.run.version
    assert content["source_ci_result_id"] == str(world.ci.artefact_id)
    assert content["source_ci_result_version"] == world.ci.version
    assert ReviewArtefact.model_validate(content)
    assert ArtefactValidator().validate(ArtefactType.REVIEW_REPORT, content).valid


# ----- review/1 artefacts stay readable ------------------------------------------------------------


def day_1_review(run_id: uuid.UUID) -> dict[str, Any]:
    content = copy.deepcopy(load_fixture("review")["valid"])
    content["source_engineering_run_id"] = str(run_id)
    return content


def test_a_stored_day_1_review_loads_and_validates_under_its_original_version(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    artefacts = ArtefactService(db)
    stored = artefacts.create(
        world.workflow_id,
        ArtefactType.REVIEW_REPORT,
        day_1_review(world.run.artefact_id),
        produced_by="reviewer",
        status=ArtefactStatus.DRAFT,
        parent_ids=[world.run.artefact_id],
        prompt_version="reviewer-v1",
    )
    db.flush()

    loaded = artefacts.get_latest_version(stored.artefact_id)

    assert "schema_version" not in loaded.content
    assert ReviewArtefactV1.model_validate(loaded.content).decision.value == "changes_required"
    result = ArtefactValidator().validate(ArtefactType.REVIEW_REPORT, loaded.content)
    assert result.valid  # including the existence check of source_engineering_run_id
    assert loaded.prompt_version == "reviewer-v1"


def test_a_review_with_a_dangling_reference_still_fails_its_reference_check(db: Session) -> None:
    ReviewWorld(db)  # a workflow exists; the cited run does not
    ghost = day_1_review(uuid.uuid4())

    result = ArtefactValidator().validate(
        ArtefactType.REVIEW_REPORT,
        ghost,
        ValidationContext(artefact_repository=ArtefactService(db)),
    )

    assert not result.valid and result.errors[0].path == "source_engineering_run_id"


def test_a_review_2_becomes_the_next_version_of_a_lineage_holding_a_day_1_review(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    artefacts = ArtefactService(db)
    v1 = artefacts.create(
        world.workflow_id,
        ArtefactType.REVIEW_REPORT,
        day_1_review(world.run.artefact_id),
        produced_by="reviewer",
        parent_ids=[world.run.artefact_id],
        prompt_version="reviewer-v1",
    )
    original = copy.deepcopy(v1.content)
    service, _fake, _ = world.service([dumps(findings())])

    result = service.run(world.workflow_id)

    assert result.review_artefact.artefact_id == v1.artefact_id
    assert result.review_artefact.version == 2
    assert result.content["review_id"] == "REV-002"  # numbering counts the review/1 artefact
    history = artefacts.get_history(v1.artefact_id)
    assert [h.version for h in history] == [1, 2]
    # the stored review/1 artefact was not rewritten ...
    assert history[0].content == original
    assert history[0].prompt_version == "reviewer-v1"
    # ... and each version validates under the schema it was written with
    validator = ArtefactValidator()
    assert all(validator.validate(ArtefactType.REVIEW_REPORT, h.content).valid for h in history)
    assert "schema_version" not in history[0].content
    assert history[1].content["schema_version"] == "review/2"
    assert history[1].prompt_version == "reviewer-v11"
