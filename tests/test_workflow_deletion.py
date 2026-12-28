"""Deleting a workflow: what it owns goes, what is shared stays, and a live run is protected.

Real database (one rolled-back transaction per test). Everything a test deletes it created itself,
and the service deletes by workflow id only, so other workflows in the database are never touched.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint
from gtaf_factory.database.models.local_copy import LocalCopy, LocalCopyVersion
from gtaf_factory.database.models.mr_sync import MrFeedbackThread, MrSyncState
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.self_improve_job import SelfImproveJob, SelfImproveVerdict
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.models.workflow_attachment import WorkflowAttachment
from gtaf_factory.database.session import Base
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings
from gtaf_factory.orchestrator.self_improve.diagnose import findings_settled_by
from gtaf_factory.orchestrator.workflows.deletion import (
    OWNED,
    OWNED_MODELS,
    RECENT_ACTIVITY_SECONDS,
    WorkflowMayStillBeRunningError,
    WorkflowNotFoundError,
    delete_workflow,
    plan_deletion,
)
from tests.failure_paths.conftest import db as db  # noqa: F401


def make_finding(
    workflow_id: uuid.UUID, proposal_id: uuid.UUID | None = None
) -> SelfImproveFinding:
    return SelfImproveFinding(
        workflow_id=workflow_id,
        evaluation_artefact_id=uuid.uuid4(),
        repository="demo/app",
        root_cause_category="missing-check",
        blamed_stage="pm",
        fix_tier="prompt",
        severity="major",
        headline="A finding",
        proposal_artefact_id=proposal_id,
    )


def make_workflow(
    db: Session,
    name: str = "A story to delete",
    state: WorkflowState = WorkflowState.FAILED,
    *,
    with_mr: bool = False,
) -> Workflow:
    """A workflow with one of everything it can own."""
    workflow = Workflow(name=name, created_by="tester@example.com", current_state=state)
    db.add(workflow)
    db.flush()
    run = AgentExecution(
        workflow_id=workflow.workflow_id,
        agent_type="pm",
        model="m",
        provider="p",
        estimated_cost=Decimal("0.012500"),
    )
    db.add(run)
    db.flush()
    db.add(
        Artefact(
            workflow_id=workflow.workflow_id,
            type=ArtefactType.RESEARCH,
            content={"title": name},
            produced_by="human",
            execution_id=run.execution_id,  # an artefact points at the run that made it
        )
    )
    db.add(
        Approval(
            workflow_id=workflow.workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.APPROVED,
            approved_by="tester@example.com",
        )
    )
    db.add(Checkpoint(workflow_id=workflow.workflow_id, state=state.value))
    db.add(
        WorkflowAttachment(
            workflow_id=workflow.workflow_id,
            position=1,
            filename="spec.md",
            kind="text",
            purpose="reference",
            media_type="text/markdown",
            size_bytes=4,
            sha256="c" * 64,
            content=b"spec",
        )
    )
    copy = LocalCopy(
        host="test",
        gitlab_url="https://gitlab.example",
        project_path=f"demo/{workflow.workflow_id}",
        base_branch="main",
        folder=f"demo-{workflow.workflow_id}",
    )
    db.add(copy)
    db.flush()
    db.add(
        LocalCopyVersion(
            copy_id=copy.copy_id,
            workflow_id=workflow.workflow_id,
            story_id="US-001",
            story_title=name,
            branch="ai-factory/US-001-demo",
        )
    )
    db.add(SelfImproveJob(workflow_id=workflow.workflow_id, kind="evaluate", status="DONE"))
    db.add(
        SelfImproveVerdict(
            workflow_id=workflow.workflow_id,
            evaluation_artefact_id=uuid.uuid4(),
            actor="tester@example.com",
            verdict="agree",
        )
    )
    db.add(make_finding(workflow.workflow_id))
    db.add(MrSyncState(workflow_id=workflow.workflow_id, mr_iid=7))
    db.add(
        MrFeedbackThread(
            workflow_id=workflow.workflow_id,
            discussion_id="aaaaaaaa",
            first_note_id=1,
            last_human_note_id=1,
            author="dana",
            body="Rename this",
        )
    )
    audit = AuditService(db)
    audit.record(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.BRANCH_CREATED,
        actor_type=AuditActorType.SYSTEM,
        actor_id="engineer",
        metadata={"branch": "ai-factory/US-001-demo"},
    )
    if with_mr:
        audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.MR_CREATED,
            actor_type=AuditActorType.SYSTEM,
            actor_id="merge_request",
            metadata={
                "mr_iid": 62,
                "mr_url": "https://gitlab.example/x/-/merge_requests/62",
                "source_branch": "ai-factory/US-001-demo",
            },
        )
    db.flush()
    return workflow


def rows_of(db: Session, workflow_id: uuid.UUID) -> dict[str, int]:
    def count(model: type) -> int:
        return int(
            db.scalar(
                select(func.count()).select_from(model).where(model.workflow_id == workflow_id)  # type: ignore[attr-defined]
            )
            or 0
        )

    workflows = db.scalar(
        select(func.count()).select_from(Workflow).where(Workflow.workflow_id == workflow_id)
    )
    return {
        "workflow": int(workflows or 0),
        **{model.__tablename__: count(model) for model in OWNED_MODELS},
    }


def test_the_plan_counts_what_the_workflow_owns_and_names_its_branch_and_merge_request(
    db: Session,  # noqa: F811
) -> None:
    workflow = make_workflow(db, with_mr=True)

    plan = plan_deletion(db, workflow.workflow_id)

    assert plan.name == "A story to delete" and plan.state is WorkflowState.FAILED
    assert plan.counts["artefacts"] == 1 and plan.counts["agent_executions"] == 1
    assert plan.counts["approvals"] == 1 and plan.counts["checkpoints"] == 1
    assert plan.counts["audit_events"] == 2 and plan.counts["attachments"] == 1
    assert plan.spend_usd == Decimal("0.012500")
    assert plan.branch == "ai-factory/US-001-demo"
    assert plan.merge_request_iid == 62
    assert plan.merge_request_url == "https://gitlab.example/x/-/merge_requests/62"


def test_a_workflow_without_a_merge_request_has_none_in_its_plan(db: Session) -> None:  # noqa: F811
    plan = plan_deletion(db, make_workflow(db).workflow_id)

    assert plan.merge_request_iid is None and plan.merge_request_url is None
    assert plan.branch == "ai-factory/US-001-demo"


def test_deleting_removes_everything_it_owns_and_leaves_other_workflows_alone(
    db: Session,  # noqa: F811
) -> None:
    doomed, kept = make_workflow(db, "doomed"), make_workflow(db, "kept")
    kept_before = rows_of(db, kept.workflow_id)

    result = delete_workflow(db, doomed.workflow_id, actor="Test Human")

    assert result.counts["artefacts"] == 1 and result.counts["audit_events"] == 1
    assert set(rows_of(db, doomed.workflow_id).values()) == {0}
    assert rows_of(db, kept.workflow_id) == kept_before
    assert db.get(Workflow, doomed.workflow_id) is None


def test_a_repository_profile_the_workflow_made_stays(db: Session) -> None:  # noqa: F811
    workflow = make_workflow(db)
    profile = RepoProfile(
        project_path="demo/app",
        branch="main",
        commit_sha="a" * 40,
        schema_version="repo-profile/6",
        prompt_version="repo-profile-v4",
        content={"generated": True},
        content_hash="b" * 64,
        created_by_workflow_id=workflow.workflow_id,
    )
    db.add(profile)
    db.flush()
    profile_id = profile.profile_id

    delete_workflow(db, workflow.workflow_id, actor="Test Human")

    db.expire_all()
    kept = db.get(RepoProfile, profile_id)
    assert kept is not None and kept.created_by_workflow_id is None


def test_a_workflow_that_may_still_be_running_is_refused_unless_it_is_forced(
    db: Session,  # noqa: F811
) -> None:
    workflow = make_workflow(db, state=WorkflowState.ENGINEERING_RUNNING)
    plan = plan_deletion(db, workflow.workflow_id)
    assert plan.may_still_be_running

    with pytest.raises(WorkflowMayStillBeRunningError):
        delete_workflow(db, workflow.workflow_id, actor="Test Human")
    assert rows_of(db, workflow.workflow_id)["workflow"] == 1  # nothing was removed

    delete_workflow(db, workflow.workflow_id, actor="Test Human", force=True)
    assert rows_of(db, workflow.workflow_id)["workflow"] == 0


def test_a_running_state_nobody_touched_for_an_hour_is_presumed_dead(db: Session) -> None:  # noqa: F811
    workflow = make_workflow(db, state=WorkflowState.CI_RUNNING)
    later = workflow.updated_at + timedelta(seconds=RECENT_ACTIVITY_SECONDS + 60)

    assert not plan_deletion(db, workflow.workflow_id, now=later).may_still_be_running
    delete_workflow(db, workflow.workflow_id, actor="Test Human", now=later)

    assert rows_of(db, workflow.workflow_id)["workflow"] == 0


@pytest.mark.parametrize(
    "state",
    [
        WorkflowState.FAILED,
        WorkflowState.CANCELLED,
        WorkflowState.AWAITING_PRODUCT_APPROVAL,
        WorkflowState.DRAFT_MR_CREATED,
    ],
)
def test_a_workflow_that_is_not_in_a_running_state_never_needs_forcing(
    db: Session,  # noqa: F811
    state: WorkflowState,
) -> None:
    workflow = make_workflow(db, state=state)

    assert not plan_deletion(db, workflow.workflow_id).may_still_be_running
    delete_workflow(db, workflow.workflow_id, actor="Test Human")


def test_an_unknown_workflow_is_reported(db: Session) -> None:  # noqa: F811
    with pytest.raises(WorkflowNotFoundError):
        plan_deletion(db, uuid.uuid4())
    with pytest.raises(WorkflowNotFoundError):
        delete_workflow(db, uuid.uuid4(), actor="Test Human")


def test_the_deletion_is_written_to_the_log_with_who_and_how_much(
    db: Session,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    workflow = make_workflow(db, "Logged story")

    with caplog.at_level(logging.WARNING):
        delete_workflow(db, workflow.workflow_id, actor="Test Human")

    text = caplog.text
    assert "workflow deleted" in text and str(workflow.workflow_id) in text
    assert "Test Human" in text and "Logged story" in text and "1 artefacts" in text


def test_every_table_that_would_block_a_delete_is_owned() -> None:
    """A new table that points at a workflow without a database rule for the delete must be
    removed here, or deleting such a workflow fails."""
    blocking = {
        table.name
        for table in Base.metadata.tables.values()
        for key in table.foreign_keys
        if key.target_fullname == "workflows.workflow_id" and key.ondelete is None
    }

    assert blocking == {model.__tablename__ for model in OWNED_MODELS}
    assert len(OWNED) == len(OWNED_MODELS)


def test_every_owned_table_is_counted_in_the_plan(db: Session) -> None:  # noqa: F811
    plan = plan_deletion(db, make_workflow(db).workflow_id)

    assert [key for key, _ in OWNED if not plan.counts[key]] == []


def test_the_local_copy_itself_stays(db: Session) -> None:  # noqa: F811
    workflow = make_workflow(db)
    copy_id = db.scalars(
        select(LocalCopyVersion.copy_id).where(LocalCopyVersion.workflow_id == workflow.workflow_id)
    ).one()

    delete_workflow(db, workflow.workflow_id, actor="Test Human")

    assert db.get(LocalCopy, copy_id) is not None


def test_another_workflows_proposal_still_works_after_a_source_finding_is_gone(
    db: Session,  # noqa: F811
) -> None:
    source, other = make_workflow(db, "source"), make_workflow(db, "other")
    gone = db.scalars(
        select(SelfImproveFinding.finding_id).where(
            SelfImproveFinding.workflow_id == source.workflow_id
        )
    ).one()
    proposal = ArtefactService(db).create(
        workflow_id=other.workflow_id,
        type=ArtefactType.IMPROVEMENT_PROPOSAL,
        content={"blamed_stage": "pm", "source_finding_ids": [str(gone)]},
        produced_by="meta_diagnostician",
    )
    own = make_finding(other.workflow_id, proposal.artefact_id)
    db.add(own)
    db.flush()

    delete_workflow(db, source.workflow_id, actor="Test Human")

    settled = findings_settled_by(db, proposal.artefact_id)
    assert [row.finding_id for row in settled] == [own.finding_id]


def running_evaluation(db: Session, workflow: Workflow, silent_for: timedelta | None) -> None:
    """An evaluation job in progress whose last sign of life was ``silent_for`` ago."""
    db.add(
        SelfImproveJob(
            workflow_id=workflow.workflow_id,
            kind="evaluate",
            status="RUNNING",
            heartbeat_at=None if silent_for is None else datetime.now(UTC) - silent_for,
        )
    )
    db.flush()


@pytest.mark.parametrize("silent_for", [timedelta(seconds=1), None])
def test_a_workflow_being_evaluated_is_refused_unless_it_is_forced(
    db: Session,  # noqa: F811
    silent_for: timedelta | None,
) -> None:
    workflow = make_workflow(db)
    running_evaluation(db, workflow, silent_for)

    plan = plan_deletion(db, workflow.workflow_id)
    assert plan.evaluation_running and not plan.may_still_be_running

    with pytest.raises(WorkflowMayStillBeRunningError, match="evaluation"):
        delete_workflow(db, workflow.workflow_id, actor="Test Human")
    assert rows_of(db, workflow.workflow_id)["workflow"] == 1

    delete_workflow(db, workflow.workflow_id, actor="Test Human", force=True)
    assert set(rows_of(db, workflow.workflow_id).values()) == {0}


def test_an_evaluation_that_stopped_responding_does_not_block_the_delete(
    db: Session,  # noqa: F811
) -> None:
    workflow = make_workflow(db)
    limit = load_self_improve_settings().self_improve_stale_after_s
    running_evaluation(db, workflow, timedelta(seconds=limit + 60))

    assert not plan_deletion(db, workflow.workflow_id).evaluation_running
    delete_workflow(db, workflow.workflow_id, actor="Test Human")


@pytest.mark.parametrize("status", ["QUEUED", "DONE", "FAILED", "SKIPPED"])
def test_an_evaluation_that_is_not_in_progress_does_not_block_the_delete(
    db: Session,  # noqa: F811
    status: str,
) -> None:
    workflow = make_workflow(db)  # already owns one finished job
    if status != "DONE":
        db.add(SelfImproveJob(workflow_id=workflow.workflow_id, kind="evaluate", status=status))
        db.flush()

    assert not plan_deletion(db, workflow.workflow_id).evaluation_running


def test_another_workflows_running_evaluation_does_not_block_the_delete(
    db: Session,  # noqa: F811
) -> None:
    doomed, busy = make_workflow(db, "doomed"), make_workflow(db, "busy")
    running_evaluation(db, busy, timedelta(seconds=1))

    delete_workflow(db, doomed.workflow_id, actor="Test Human")
