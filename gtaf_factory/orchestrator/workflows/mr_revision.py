"""A person asks the factory to answer the review comments on its open Draft MR.

``request_mr_revision`` takes a workflow from ``AWAITING_HUMAN_REVIEW`` back to
``CHANGES_REQUIRED``, from where the normal engineering -> CI -> review -> MR loop runs again on the
same branch. Only a person can ask (the state machine accepts the move only with that person's
unused ``MR_REVISION_REQUEST`` approval), and only for comments the sync stored: unresolved review
threads of people with at least Developer access, scrubbed and capped.

What a round does, in one unit of work (the caller commits):

1. refuses when the MR is not waiting, was never synced, the round limit is reached, the branch was
   rewritten, there is nothing to answer, or people pushed commits that nobody approved adopting;
2. stores the chosen threads as one ``MR_REVIEW_FEEDBACK`` artefact (the engineer's input);
3. records the ``MR_REVISION_REQUEST`` approval (and the ``MR_COMMIT_ADOPTION`` one with an
   ``MR_EXTERNAL_COMMIT_ADOPTED`` audit event naming the adopted head, when commits are adopted);
4. gives the round a fresh engineering budget (``review_loop.max_engineering_iterations`` runs on
   top of what was already used) through ``Workflow.granted_iterations``;
5. moves the workflow, audits ``MR_REVISION_REQUESTED`` and writes a checkpoint.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.mr_sync import THREAD_SEEN, MrFeedbackThread, MrSyncState
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.intervention import allowed_iterations
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.orchestrator.workflows.exceptions import (
    InvalidWorkflowOperationError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.workflows.intervention import (
    HUMAN_ACTOR_TYPE,
    InterventionNotAllowedError,
    is_human_actor_id,
)
from gtaf_factory.schemas.mr_review_feedback import MAX_THREADS, MR_REVIEW_FEEDBACK_SCHEMA

Trigger = Literal["cli", "api", "mr_note"]
PRODUCED_BY = "orchestrator:mr-revision"


@dataclass(frozen=True)
class MrRevisionResult:
    workflow: Workflow
    approval: Approval
    revision_round: int
    thread_ids: tuple[str, ...]
    artefact_id: uuid.UUID
    granted: int
    adopted_head_sha: str | None


def max_revision_rounds() -> int:
    return max(1, int(settings.mr_revision_max_rounds))


def adopted_head_sha(db: Session, workflow_id: uuid.UUID) -> str | None:
    """The branch head a person approved building on (latest ``MR_EXTERNAL_COMMIT_ADOPTED``)."""
    events = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type == AuditEventType.MR_EXTERNAL_COMMIT_ADOPTED,
        )
        .order_by(AuditEvent.sequence.desc())
    ).first()
    if events is None:
        return None
    sha = (events.event_metadata or {}).get("adopted_head_sha")
    return str(sha) if sha else None


def request_mr_revision(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    requested_by: str,
    trigger: Trigger = "cli",
    thread_ids: Sequence[str] | None = None,
    adopt_commits: bool = False,
    comment: str | None = None,
    actor_type: str = HUMAN_ACTOR_TYPE,
) -> MrRevisionResult:
    """Start a revision round (see the module docstring). Does not commit.

    ``thread_ids`` (discussion ids) limits the round to some of the open threads; ``None`` takes
    all of them. ``adopt_commits`` approves building on the commits people pushed to the branch.
    Raises ``InterventionNotAllowedError`` for a non-human requester,
    ``InvalidWorkflowOperationError`` (with the next step in the text) for everything else.
    """
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise WorkflowNotFoundError(workflow_id)
    sync = _checked_sync(db, workflow, requested_by=requested_by, actor_type=actor_type)
    pending = list(sync.pending_adoption or [])
    if pending and not adopt_commits:
        authors = ", ".join(sorted({str(c.get("author") or "?") for c in pending}))
        raise InvalidWorkflowOperationError(
            f"{len(pending)} commit(s) by {authors} were pushed to the factory's branch after its "
            "last commit. Approve building on them (adopt_commits) or remove them in GitLab, then "
            "ask again.",
            workflow_id=workflow_id,
        )
    if adopt_commits and not pending:
        adopt_commits = False  # nothing to adopt; the flag must not leave a stray approval

    chosen = _chosen_threads(db, workflow_id, thread_ids)

    artefacts = ArtefactService(db)
    mr_rows = [
        a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.MERGE_REQUEST
    ]
    mr_artefact = artefacts.get_latest_version(mr_rows[0].artefact_id) if mr_rows else None
    revision_round = int(sync.revision_rounds or 0) + 1
    content = _feedback_content(
        workflow_id, sync, revision_round, requested_by, trigger, chosen, mr_artefact
    )
    result = ArtefactValidator().validate(
        ArtefactType.MR_REVIEW_FEEDBACK, content, ValidationContext(artefact_repository=artefacts)
    )
    if not result.valid:
        raise InvalidWorkflowOperationError(
            "The review comments cannot be stored: "
            + "; ".join(f"{e.path}: {e.message}" for e in result.errors[:3]),
            workflow_id=workflow_id,
        )
    feedback = _store_feedback(artefacts, workflow_id, content, mr_artefact)

    audit = AuditService(db)
    approval = Approval(
        workflow_id=workflow_id,
        approval_type=ApprovalType.MR_REVISION_REQUEST,
        decision=ApprovalDecision.APPROVED,
        approved_by=requested_by.strip(),
        comment=comment,
        timestamp=datetime.now(UTC),
    )
    db.add(approval)
    db.flush()

    adopted_sha = (
        _record_adoption(db, audit, workflow_id, requested_by, comment, sync, pending)
        if adopt_commits
        else None
    )
    base, granted = _grant_round_budget(db, workflow)

    from_state = workflow.current_state
    machine = WorkflowStateMachine(
        [make_audit_listener(db, actor_id=requested_by.strip())], max_engineering_iterations=base
    )
    try:
        machine.transition(
            db,
            workflow,
            WorkflowState.CHANGES_REQUIRED,
            resolution_approval_id=approval.approval_id,
        )
    except InvalidWorkflowTransitionError as exc:
        db.rollback()
        raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow_id) from exc

    for thread in chosen:
        thread.round = revision_round
    sync.revision_rounds = revision_round
    if trigger == "mr_note" and sync.pending_revise:
        consumed = list(sync.consumed_trigger_note_ids or [])
        consumed.append(int(sync.pending_revise.get("note_id", 0)))
        sync.consumed_trigger_note_ids = consumed
    sync.pending_revise = None
    sync.pending_adoption = []

    metadata = {
        "event": "mr_revision_requested",
        "approval_id": str(approval.approval_id),
        "revision_round": revision_round,
        "trigger": trigger,
        "threads": [t.discussion_id for t in chosen],
        "granted": granted,
        "adopted_head_sha": adopted_sha,
        "from_state": str(from_state),
        "to_state": str(workflow.current_state),
        "feedback_artefact_id": str(feedback.artefact_id),
        "comment": comment,
    }
    audit.record(
        workflow_id=workflow_id,
        event_type=AuditEventType.MR_REVISION_REQUESTED,
        actor_type=AuditActorType.HUMAN,
        actor_id=requested_by.strip(),
        metadata=metadata,
    )
    if granted:
        audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.ITERATIONS_GRANTED,
            actor_type=AuditActorType.SYSTEM,
            actor_id=PRODUCED_BY,
            metadata={
                "event": "iterations_granted",
                "reason": "mr_revision_round",
                **metadata,
                "granted_iterations_total": workflow.granted_iterations,
                "allowed_iterations": allowed_iterations(workflow, base),
            },
        )
    CheckpointService(db).create(
        workflow_id=workflow_id,
        state=workflow.current_state,
        status=CheckpointStatus.VALID,
        artefact_refs=[a.id for a in artefacts.get_for_workflow(workflow_id)],
        iteration_count=workflow.iteration_count,
        orchestrator_context={
            "step": "mr_revision_request",
            "approval_id": str(approval.approval_id),
            "revision_round": revision_round,
        },
        actor_type=AuditActorType.SYSTEM,
        record_audit_event=False,
    )
    return MrRevisionResult(
        workflow=workflow,
        approval=approval,
        revision_round=revision_round,
        thread_ids=tuple(t.discussion_id for t in chosen),
        artefact_id=feedback.artefact_id,
        granted=granted,
        adopted_head_sha=adopted_sha,
    )


def _store_feedback(
    artefacts: ArtefactService,
    workflow_id: uuid.UUID,
    content: dict[str, Any],
    mr_artefact: Artefact | None,
) -> Artefact:
    existing = [
        a
        for a in artefacts.get_for_workflow(workflow_id)
        if a.type is ArtefactType.MR_REVIEW_FEEDBACK
    ]
    parents = [mr_artefact.artefact_id] if mr_artefact is not None else []
    if existing:  # one lineage per workflow; each round is a new version of it
        return artefacts.create_version(
            existing[0].artefact_id,
            content,
            produced_by=PRODUCED_BY,
            status=ArtefactStatus.APPROVED,
            parent_ids=parents,
            actor_type=AuditActorType.HUMAN,
        )
    return artefacts.create(
        workflow_id=workflow_id,
        type=ArtefactType.MR_REVIEW_FEEDBACK,
        content=content,
        produced_by=PRODUCED_BY,
        status=ArtefactStatus.APPROVED,
        parent_ids=parents,
        actor_type=AuditActorType.HUMAN,
    )


__all__ = [
    "MrRevisionResult",
    "adopted_head_sha",
    "max_revision_rounds",
    "request_mr_revision",
]


def _checked_sync(
    db: Session, workflow: Workflow, *, requested_by: str, actor_type: str
) -> MrSyncState:
    """The merge request's sync state, once the request is allowed; raises with the next step."""
    workflow_id = workflow.workflow_id
    if actor_type.strip().lower() != HUMAN_ACTOR_TYPE or not is_human_actor_id(requested_by):
        raise InterventionNotAllowedError(
            "Only an authenticated human may ask for a merge request revision: "
            f"{requested_by!r} (actor type {actor_type!r}) is not one.",
            workflow_id=workflow_id,
        )
    if workflow.current_state is not WorkflowState.AWAITING_HUMAN_REVIEW:
        raise InvalidWorkflowOperationError(
            f"Cannot address merge request comments: the workflow is in {workflow.current_state}, "
            "not AWAITING_HUMAN_REVIEW.",
            workflow_id=workflow_id,
        )
    sync = db.get(MrSyncState, workflow_id)
    if sync is None:
        raise InvalidWorkflowOperationError(
            "The merge request was not read from GitLab yet. Sync it first "
            "(factory mr sync, or POST /workflows/{id}/sync-mr), then ask again.",
            workflow_id=workflow_id,
        )
    limit = max_revision_rounds()
    if int(sync.revision_rounds or 0) >= limit:
        raise InvalidWorkflowOperationError(
            f"This merge request already had {sync.revision_rounds} revision rounds (the limit is "
            f"{limit}, MR_REVISION_MAX_ROUNDS). Make the remaining changes in GitLab, or raise "
            "the limit and ask again.",
            workflow_id=workflow_id,
        )
    if sync.diverged:
        raise InvalidWorkflowOperationError(
            "The factory's branch was rewritten (a force-push or rebase), so the factory cannot "
            "tell what its last commit became. Handle the branch in GitLab; the factory will not "
            "build on it.",
            workflow_id=workflow_id,
        )
    return sync


def _chosen_threads(
    db: Session, workflow_id: uuid.UUID, thread_ids: Sequence[str] | None
) -> list[MrFeedbackThread]:
    """The unresolved threads this round addresses (all, or the ones named), at most a few."""
    open_threads = list(
        db.scalars(
            select(MrFeedbackThread)
            .where(
                MrFeedbackThread.workflow_id == workflow_id,
                MrFeedbackThread.status == THREAD_SEEN,
                MrFeedbackThread.resolved.is_(False),
            )
            .order_by(MrFeedbackThread.first_note_id)
        )
    )
    if thread_ids is not None:
        wanted = set(thread_ids)
        unknown = wanted - {t.discussion_id for t in open_threads}
        if unknown:
            raise InvalidWorkflowOperationError(
                f"Not open review threads of this merge request: {', '.join(sorted(unknown))}.",
                workflow_id=workflow_id,
            )
        open_threads = [t for t in open_threads if t.discussion_id in wanted]
    if not open_threads:
        raise InvalidWorkflowOperationError(
            "There are no unresolved review comments to address. Reviewers (Developer access or "
            "higher) leave them as threads on the merge request in GitLab; sync, then ask again.",
            workflow_id=workflow_id,
        )
    return open_threads[:MAX_THREADS]


def _feedback_content(
    workflow_id: uuid.UUID,
    sync: MrSyncState,
    revision_round: int,
    requested_by: str,
    trigger: Trigger,
    chosen: Sequence[MrFeedbackThread],
    mr_artefact: Artefact | None,
) -> dict[str, Any]:
    """The MR_REVIEW_FEEDBACK artefact content for this round."""
    return {
        "schema_version": MR_REVIEW_FEEDBACK_SCHEMA,
        "workflow_id": str(workflow_id),
        "mr_iid": sync.mr_iid,
        "revision_round": revision_round,
        "requested_by": requested_by.strip(),
        "trigger": trigger,
        "threads": [
            {
                "discussion_id": t.discussion_id,
                "author": t.author,
                "file_path": t.file_path,
                "line": t.line,
                "body": t.body,
            }
            for t in chosen
        ],
        "source_merge_request_id": (
            str(mr_artefact.artefact_id) if mr_artefact is not None else None
        ),
    }


def _record_adoption(
    db: Session,
    audit: AuditService,
    workflow_id: uuid.UUID,
    requested_by: str,
    comment: str | None,
    sync: MrSyncState,
    pending: list[Any],
) -> str | None:
    """Record the approval to build on commits people pushed; returns the adopted head."""
    adopted_sha = sync.remote_head_sha
    adoption = Approval(
        workflow_id=workflow_id,
        approval_type=ApprovalType.MR_COMMIT_ADOPTION,
        decision=ApprovalDecision.APPROVED,
        approved_by=requested_by.strip(),
        comment=comment,
        timestamp=datetime.now(UTC),
    )
    db.add(adoption)
    db.flush()
    audit.record(
        workflow_id=workflow_id,
        event_type=AuditEventType.MR_EXTERNAL_COMMIT_ADOPTED,
        actor_type=AuditActorType.HUMAN,
        actor_id=requested_by.strip(),
        metadata={
            "event": "mr_external_commit_adopted",
            "approval_id": str(adoption.approval_id),
            "adopted_head_sha": adopted_sha,
            "factory_head_sha": sync.factory_head_sha,
            "commits": pending,
        },
    )
    return adopted_sha


def _grant_round_budget(db: Session, workflow: Workflow) -> tuple[int, int]:
    """A fresh budget for the round: the policy's engineering runs on top of those already used.

    Returns the policy's limit and the runs granted now.
    """
    base = default_policy().review_loop().max_engineering_iterations
    remaining = allowed_iterations(workflow, base) - int(workflow.iteration_count or 0)
    granted = max(0, base - remaining)
    if granted:
        workflow.granted_iterations = int(workflow.granted_iterations or 0) + granted
        db.add(workflow)
        db.flush()
    return base, granted
