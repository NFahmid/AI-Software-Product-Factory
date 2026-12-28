"""run_and_record_validation against the real database: artefact, versions, links, audit trail."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.orchestrator.artefacts import ArtefactService, calculate_content_hash
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.sandbox.errors import docker_failure
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.schemas.ci_result import CiLogsArtefact, CiResultArtefact
from gtaf_factory.validation_engine.recording import (
    CiResultInvalidError,
    InvalidEngineeringRunError,
    run_and_record_validation,
)
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result

FOUR_CHECKS = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")
FAILED = sandbox_result(SandboxStatus.FAILED, exit_code=1, stdout="out", stderr="3 failing")


def record(
    db: Session,
    workflow: Workflow,
    parent: Artefact,
    *,
    iteration: int = 1,
    outcomes: dict | None = None,
    checks: tuple[str, ...] = FOUR_CHECKS,
    **kwargs: Any,
):
    return run_and_record_validation(
        db,
        workflow.workflow_id,
        Path("."),
        make_config(*checks),
        iteration,
        parent.artefact_id,
        FakeSandbox(outcomes or {}),
        **kwargs,
    )


def events(db: Session, workflow: Workflow) -> list[AuditEvent]:
    return AuditService(db).list_for_workflow(workflow.workflow_id)


def validation_events(db: Session, workflow: Workflow) -> list[AuditEvent]:
    kinds = {
        AuditEventType.VALIDATION_STARTED,
        AuditEventType.VALIDATION_CHECK_COMPLETED,
        AuditEventType.VALIDATION_COMPLETED,
    }
    return [
        e
        for e in events(db, workflow)
        if e.event_type in kinds
        or (e.event_type is AuditEventType.FAILURE and (e.event_metadata or {}).get("run_id"))
    ]


# ----- the stored artefact ------------------------------------------------------------------


def test_a_run_is_stored_as_a_schema_valid_ci_result_linked_to_the_engineering_run(
    db, workflow, engineering_run
):
    recorded = record(db, workflow, engineering_run, iteration=2)

    ci = recorded.ci_result
    assert ci.type is ArtefactType.CI_RESULT
    assert ci.version == 1
    assert ci.workflow_id == workflow.workflow_id
    assert ci.status is ArtefactStatus.DRAFT
    assert ci.parent_ids == [str(engineering_run.artefact_id)]
    assert ci.produced_by == "validation_engine"
    assert ci.model_provider is None and ci.prompt_version is None and ci.execution_id is None
    assert ci.content_hash == calculate_content_hash(ci.content)
    assert ci.created_at is not None and ci.artefact_id and ci.id

    content = CiResultArtefact.model_validate(ci.content)  # stored content passes its schema
    assert content.status.value == "passed" and content.iteration == 2
    assert content.source_engineering_run_id == str(engineering_run.artefact_id)
    assert content.source_engineering_run_version == engineering_run.version
    assert content.run_id == recorded.run_id
    assert content.full_logs_artefact_id == str(recorded.logs.artefact_id)
    assert recorded.ci_result_artefact_id == ci.artefact_id


def test_the_traceability_chain_can_be_walked_from_the_ci_result(db, workflow):
    artefacts = ArtefactService(db)
    story = artefacts.create(
        workflow.workflow_id, ArtefactType.USER_STORY, {"x": 1}, produced_by="pm"
    )
    design = artefacts.create(
        workflow.workflow_id,
        ArtefactType.DESIGN,
        {"x": 1},
        produced_by="design",
        parent_ids=[story.artefact_id],
    )
    run = artefacts.create(
        workflow.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {"x": 1},
        produced_by="engineering_run",
        parent_ids=[story.artefact_id, design.artefact_id],
    )
    ci = record(db, workflow, run).ci_result

    assert [p.artefact_id for p in artefacts.get_parents(ci.artefact_id)] == [run.artefact_id]
    assert {p.artefact_id for p in artefacts.get_parents(run.artefact_id)} == {
        story.artefact_id,
        design.artefact_id,
    }
    assert ci.artefact_id in {c.artefact_id for c in artefacts.get_children(run.artefact_id)}


def test_full_logs_are_stored_separately_and_linked(db, workflow, engineering_run):
    big = "line\n" * 40_000
    recorded = record(
        db,
        workflow,
        engineering_run,
        checks=("test: npm test",),
        outcomes={"npm test": sandbox_result(SandboxStatus.FAILED, 1, stderr=big)},
    )

    logs = recorded.logs
    assert logs.type is ArtefactType.CODE_EXECUTION_RESULT
    assert logs.parent_ids == [str(engineering_run.artefact_id)]
    assert CiLogsArtefact.model_validate(logs.content).checks[0].stderr == big  # whole log

    excerpt = recorded.ci_result.content["checks"][0]["stderr"]  # capped copy in the CI result
    assert excerpt["truncated"] is True and excerpt["original_chars"] == len(big)
    assert len(json.dumps(recorded.ci_result.content)) < 40_000
    assert recorded.ci_result.content["full_logs_artefact_id"] == str(logs.artefact_id)


def test_stored_artefacts_contain_no_secret(db, workflow, engineering_run):
    token = "glpat" + "-abcdefghij1234567890"
    explicit = "plain-secret-value-987654"
    leaky = sandbox_result(
        SandboxStatus.FAILED,
        1,
        stdout=f"OPENROUTER_API_KEY={'sk-or-v1-' + 'a' * 30}\nusing {explicit}",
        stderr=f"cloning https://oauth2:{token}@gitlab.example.com/x.git",
    )
    recorded = record(
        db,
        workflow,
        engineering_run,
        checks=("test: npm test",),
        outcomes={"npm test": leaky},
        known_secrets=[explicit],
    )
    db.expire_all()

    stored = json.dumps(recorded.ci_result.content) + json.dumps(recorded.logs.content)
    audit = json.dumps([e.event_metadata for e in events(db, workflow)], default=str)
    for secret in (token, explicit, "sk-or-v1-" + "a" * 30):
        assert secret not in stored and secret not in audit


# ----- versions -----------------------------------------------------------------------------


def test_a_rerun_creates_version_2_and_keeps_version_1(db, workflow, engineering_run):
    artefacts = ArtefactService(db)
    first = record(db, workflow, engineering_run, iteration=1, outcomes={"npm test": FAILED})
    second = record(db, workflow, engineering_run, iteration=2)

    assert first.ci_result.artefact_id == second.ci_result.artefact_id  # one lineage
    assert (first.ci_result.version, second.ci_result.version) == (1, 2)
    history = artefacts.get_history(first.ci_result.artefact_id)
    assert [a.version for a in history] == [1, 2]
    v1, v2 = history
    assert v1.content["status"] == "failed" and v1.content["iteration"] == 1  # untouched
    assert v2.content["status"] == "passed" and v2.content["iteration"] == 2
    assert v1.content_hash != v2.content_hash
    assert artefacts.get_version(first.ci_result.artefact_id, 1).content == v1.content


def test_each_iteration_links_to_its_own_engineering_run(
    db, workflow, engineering_run, make_engineering_run
):
    artefacts = ArtefactService(db)
    run_two = make_engineering_run(iteration=2)  # a later iteration is a new lineage
    first = record(db, workflow, engineering_run, iteration=1)
    second = record(db, workflow, run_two, iteration=2)

    history = artefacts.get_history(first.ci_result.artefact_id)
    assert history[0].parent_ids == [str(engineering_run.artefact_id)]
    assert history[1].parent_ids == [str(run_two.artefact_id)]
    assert second.ci_result.content["source_engineering_run_id"] == str(run_two.artefact_id)


def test_a_resumed_engineering_run_is_recorded_with_its_new_version(db, workflow, engineering_run):
    artefacts = ArtefactService(db)
    resumed = artefacts.create_version(
        engineering_run.artefact_id, {"x": 2}, produced_by="engineering_run"
    )
    recorded = record(db, workflow, engineering_run)
    assert recorded.ci_result.content["source_engineering_run_version"] == resumed.version == 2


def test_each_workflow_has_its_own_ci_lineage(db, workflow, engineering_run):
    other = Workflow(name="other", created_by="tests@example.com")
    db.add(other)
    db.flush()
    other_run = ArtefactService(db).create(
        other.workflow_id, ArtefactType.ENGINEERING_RUN, {"x": 1}, produced_by="engineering_run"
    )
    a = record(db, workflow, engineering_run)
    b = record(db, other, other_run)
    assert a.ci_result.artefact_id != b.ci_result.artefact_id
    assert a.ci_result.version == b.ci_result.version == 1


# ----- audit trail --------------------------------------------------------------------------


def test_audit_events_are_written_in_order_with_workflow_and_iteration(
    db, workflow, engineering_run
):
    recorded = record(db, workflow, engineering_run, iteration=3)

    trail = validation_events(db, workflow)
    assert [e.event_type for e in trail] == [
        AuditEventType.VALIDATION_STARTED,
        *[AuditEventType.VALIDATION_CHECK_COMPLETED] * 4,
        AuditEventType.VALIDATION_COMPLETED,
    ]
    assert [e.event_metadata["event"] for e in trail][:2] == [
        "validation_started",
        "validation_check_completed",
    ]
    assert [e.event_metadata["check"] for e in trail[1:5]] == ["install", "lint", "test", "build"]
    for event in trail:
        meta = event.event_metadata
        assert meta["workflow_id"] == str(workflow.workflow_id)
        assert meta["iteration"] == 3 and meta["run_id"] == recorded.run_id
        assert event.workflow_id == workflow.workflow_id
        assert event.actor_type is AuditActorType.SYSTEM and event.actor_id == "validation_engine"
    assert [e.sequence for e in trail] == sorted(e.sequence for e in trail)

    completed = trail[-1].event_metadata
    assert completed["status"] == "passed"
    assert completed["ci_result_artefact_id"] == str(recorded.ci_result.artefact_id)
    assert completed["logs_artefact_id"] == str(recorded.logs.artefact_id)
    assert completed["counts"]["passed"] == 4 and completed["content_hash"]


def test_the_artefact_events_sit_between_the_last_check_and_completion(
    db, workflow, engineering_run
):
    record(db, workflow, engineering_run)
    kinds = [e.event_type for e in events(db, workflow)]
    last_check = max(
        i for i, k in enumerate(kinds) if k is AuditEventType.VALIDATION_CHECK_COMPLETED
    )
    completed = kinds.index(AuditEventType.VALIDATION_COMPLETED)
    between = kinds[last_check + 1 : completed]
    assert between.count(AuditEventType.ARTEFACT_CREATED) == 2  # logs + first CI version
    assert kinds[-1] is AuditEventType.VALIDATION_COMPLETED


def test_a_second_run_records_a_version_event_and_a_fresh_trail(db, workflow, engineering_run):
    record(db, workflow, engineering_run, iteration=1)
    record(db, workflow, engineering_run, iteration=2)

    all_events = events(db, workflow)
    assert AuditEventType.ARTEFACT_VERSION_CREATED in [e.event_type for e in all_events]
    started = [e for e in all_events if e.event_type is AuditEventType.VALIDATION_STARTED]
    assert [e.event_metadata["iteration"] for e in started] == [1, 2]
    assert started[0].event_metadata["run_id"] != started[1].event_metadata["run_id"]


def test_a_failed_run_records_a_failure_event_with_the_reasons(db, workflow, engineering_run):
    recorded = record(db, workflow, engineering_run, outcomes={"npm test": FAILED})

    trail = validation_events(db, workflow)
    assert [e.event_type for e in trail][-2:] == [
        AuditEventType.FAILURE,
        AuditEventType.VALIDATION_COMPLETED,
    ]
    failure = trail[-2].event_metadata
    assert failure["event"] == "validation_failed" and failure["status"] == "failed"
    assert failure["failed_required_checks"] == [
        {
            "check": "test",
            "status": "failed",
            "failure_category": "TEST_FAILURE",
            "failure_reason": "'test' failed with exit code 1",
        }
    ]
    assert trail[-1].event_metadata["status"] == "failed"
    assert recorded.run.status.value == "failed"
    check_event = next(e.event_metadata for e in trail if e.event_metadata.get("check") == "test")
    assert check_event["status"] == "failed" and check_event["exit_code"] == 1


def test_a_passing_run_records_no_failure_event(db, workflow, engineering_run):
    record(db, workflow, engineering_run)
    assert AuditEventType.FAILURE not in [e.event_type for e in events(db, workflow)]


def test_a_sandbox_error_is_stored_as_status_error(db, workflow, engineering_run):
    recorded = record(
        db,
        workflow,
        engineering_run,
        checks=("test: npm test",),
        outcomes={"npm test": docker_failure("daemon is not running")},
    )
    assert recorded.ci_result.content["status"] == "error"
    failure = [e for e in validation_events(db, workflow) if e.event_type is AuditEventType.FAILURE]
    assert failure[0].event_metadata["status"] == "error"


# ----- refusals and failures ----------------------------------------------------------------


def test_the_parent_must_be_an_engineering_run_of_the_same_workflow(db, workflow, engineering_run):
    artefacts = ArtefactService(db)
    story = artefacts.create(workflow.workflow_id, ArtefactType.USER_STORY, {"x": 1}, "pm")
    other = Workflow(name="other", created_by="tests@example.com")
    db.add(other)
    db.flush()
    foreign = artefacts.create(other.workflow_id, ArtefactType.ENGINEERING_RUN, {"x": 1}, "e")

    for bad in (story, foreign):
        with pytest.raises(InvalidEngineeringRunError):
            record(db, workflow, bad)
    with pytest.raises(InvalidEngineeringRunError, match="not found"):
        run_and_record_validation(
            db,
            workflow.workflow_id,
            Path("."),
            make_config("t: npm test"),
            1,
            uuid.uuid4(),
            FakeSandbox(),
        )
    assert validation_events(db, workflow) == []  # refused before anything was recorded
    assert not [
        a
        for a in artefacts.get_for_workflow(workflow.workflow_id)
        if a.type is ArtefactType.CI_RESULT
    ]


def test_a_result_that_fails_the_schema_is_not_stored_and_the_errors_are_audited(
    db, workflow, engineering_run, monkeypatch
):
    import gtaf_factory.validation_engine.recording as recording

    real = recording.build_ci_result_content

    def broken(*args: Any, **kwargs: Any) -> dict[str, Any]:
        content = real(*args, **kwargs)
        content["status"] = "great"  # not a valid RunStatus
        del content["counts"]
        return content

    monkeypatch.setattr(recording, "build_ci_result_content", broken)
    with pytest.raises(CiResultInvalidError) as exc:
        record(db, workflow, engineering_run)

    assert {e["path"] for e in exc.value.errors} >= {"status", "counts"}
    assert exc.value.run.checks  # the caller keeps what the engine learned
    artefacts = ArtefactService(db).get_for_workflow(workflow.workflow_id)
    assert [a.type for a in artefacts] == [ArtefactType.ENGINEERING_RUN]  # logs rolled back too
    failure = [e for e in validation_events(db, workflow) if e.event_type is AuditEventType.FAILURE]
    assert failure[0].event_metadata["event"] == "ci_result_invalid"
    assert failure[0].event_metadata["validation_errors"]


def test_an_engine_crash_is_audited_and_re_raised(db, workflow, engineering_run):
    class Crashing(FakeSandbox):
        def run(self, spec, *, context="validation"):  # type: ignore[no-untyped-def]
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_and_record_validation(
            db,
            workflow.workflow_id,
            Path("."),
            make_config("t: npm test"),
            1,
            engineering_run.artefact_id,
            Crashing(),
        )
    kinds = [e.event_type for e in validation_events(db, workflow)]
    assert kinds == [AuditEventType.VALIDATION_STARTED, AuditEventType.FAILURE]
    failure = validation_events(db, workflow)[-1].event_metadata
    assert failure["event"] == "validation_crashed" and "RuntimeError" in failure["message"]


def test_a_storage_failure_is_audited_and_re_raised(db, workflow, engineering_run, monkeypatch):
    def boom(self: ArtefactService, *args: Any, **kwargs: Any) -> Artefact:
        raise RuntimeError("database exploded")

    monkeypatch.setattr(ArtefactService, "create", boom)
    with pytest.raises(RuntimeError, match="database exploded"):
        record(db, workflow, engineering_run)
    failure = validation_events(db, workflow)[-1]
    assert failure.event_type is AuditEventType.FAILURE
    assert failure.event_metadata["event"] == "validation_recording_failed"


def test_the_validation_layer_checks_the_engineering_run_reference(db, workflow, engineering_run):
    from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext

    content = dict(record(db, workflow, engineering_run).ci_result.content)
    context = ValidationContext(artefact_repository=ArtefactService(db))
    assert ArtefactValidator().validate(ArtefactType.CI_RESULT, content, context).valid

    content["source_engineering_run_id"] = str(uuid.uuid4())  # no such artefact
    result = ArtefactValidator().validate(ArtefactType.CI_RESULT, content, context)
    assert not result.valid and result.errors[0].code.value == "invalid_reference"
