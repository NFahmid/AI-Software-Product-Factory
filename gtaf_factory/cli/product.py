"""The product decision gate's subject: the PM agent's latest opportunity and story, read-only."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import attachment_summaries
from gtaf_factory.orchestrator.costs import CostSummaryService, RunCost
from gtaf_factory.orchestrator.workflows.exceptions import WorkflowNotFoundError


@dataclass(frozen=True)
class ProductView:
    workflow_id: uuid.UUID
    title: str
    opportunity: dict[str, Any]
    opportunity_artefact_id: uuid.UUID
    opportunity_version: int
    story: dict[str, Any]
    story_artefact_id: uuid.UUID
    story_version: int
    run: RunCost | None  # the PM run that produced this version, when it is on record
    # What the story was grounded in (the repo profile step's latest outcome), or None when the
    # step never ran for this workflow.
    grounding: str | None = None
    #: The request's files: ``(filename, purpose, what the agents get of it)``.
    attachments: list[tuple[str, str, str]] = field(default_factory=list)
    #: Orders aimed at agents found in the repository's instruction files (repo-profile v5
    #: ``flagged_instructions``): kept out of the profile's rules and shown to the person.
    repo_warnings: list[str] = field(default_factory=list)

    @property
    def revisions(self) -> int:
        """How many times a human asked for changes (each creates the next story version)."""
        return self.story_version - 1


def load_product(db: Session, workflow_id: uuid.UUID) -> ProductView:
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise WorkflowNotFoundError(workflow_id)
    artefacts = ArtefactService(db)
    refs = artefacts.get_for_workflow(workflow_id)

    def latest(kind: ArtefactType):  # type: ignore[no-untyped-def]
        ref = next((a for a in refs if a.type == kind), None)
        return None if ref is None else artefacts.get_latest_version(ref.artefact_id)

    opportunity, story = latest(ArtefactType.PRODUCT_OPPORTUNITY), latest(ArtefactType.USER_STORY)
    if opportunity is None or story is None:
        raise LookupError("The workflow has no product output yet.")

    cost = CostSummaryService(db).for_workflow(workflow_id)
    pm_runs = [a for a in cost.agents if a.agent == "product_manager"]
    run: RunCost | None = None
    if pm_runs and pm_runs[0].runs:
        # The run that created the latest story version (the execution that produced it) if it can
        # be told apart, else the newest PM run.
        by_id = {r.execution_id: r for r in pm_runs[0].runs}
        run = by_id.get(story.execution_id) if story.execution_id else None
        run = run or pm_runs[0].runs[-1]
    return ProductView(
        workflow_id=workflow_id,
        title=workflow.name,
        opportunity=opportunity.content,
        opportunity_artefact_id=opportunity.artefact_id,
        opportunity_version=opportunity.version,
        story=story.content,
        story_artefact_id=story.artefact_id,
        story_version=story.version,
        run=run,
        grounding=grounding_line(db, workflow_id),
        attachments=attachment_summaries(db, workflow_id),
        repo_warnings=repo_warnings(db, workflow_id),
    )


_PROFILE_EVENTS = (
    AuditEventType.REPO_PROFILE_GENERATED,
    AuditEventType.REPO_PROFILE_REUSED,
    AuditEventType.REPO_PROFILE_SKIPPED,
    AuditEventType.REPO_PROFILE_FAILED,
)


def _latest_profile_event(db: Session, workflow_id: uuid.UUID) -> AuditEvent | None:
    return db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == workflow_id, AuditEvent.event_type.in_(_PROFILE_EVENTS))
        .order_by(AuditEvent.sequence.desc())
        .limit(1)
    ).first()


def repo_warnings(db: Session, workflow_id: uuid.UUID) -> list[str]:
    """The profile's ``flagged_instructions``: orders to agents in the repository's files."""
    event = _latest_profile_event(db, workflow_id)
    if event is None or event.event_type not in (
        AuditEventType.REPO_PROFILE_GENERATED,
        AuditEventType.REPO_PROFILE_REUSED,
    ):
        return []
    try:
        profile = db.get(
            RepoProfile, uuid.UUID(str((event.event_metadata or {}).get("profile_id")))
        )
    except ValueError:
        return []
    if profile is None:
        return []
    flagged = (profile.content.get("analysis") or {}).get("flagged_instructions") or []
    return [str(item) for item in flagged]


def grounding_line(db: Session, workflow_id: uuid.UUID) -> str | None:
    """One line saying what the story was written against, from the latest repo profile event.

    The profile is generated and can be wrong, and the line says so; a person judging whether the
    story is feasible should read the code where it matters. ``None`` when no profile step ran.
    """
    event = _latest_profile_event(db, workflow_id)
    if event is None:
        return None
    meta = event.event_metadata or {}
    if event.event_type == AuditEventType.REPO_PROFILE_FAILED:
        return f"no repo profile ({meta.get('category', 'failed')}); written without repo context"
    if event.event_type == AuditEventType.REPO_PROFILE_SKIPPED:
        return f"no repo profile ({meta.get('reason', 'skipped')}); written without repo context"
    sha = str(meta.get("commit_sha", ""))[:8]
    count = "?"
    try:
        profile = db.get(RepoProfile, uuid.UUID(str(meta.get("profile_id"))))
    except ValueError:
        profile = None
    if profile is not None:
        count = str(len((profile.content.get("analysis") or {}).get("features") or []))
    return (
        f"grounded in {meta.get('project_path', '?')}@{sha}, {count} existing features listed, "
        f"profile {meta.get('prompt_version', '?')} (generated: the code wins)"
    )


def profile_usage_line(db: Session, workflow_id: uuid.UUID) -> str | None:
    """Which stages were given the workflow's pinned repo profile, from their execution records.

    ``None`` when the workflow pinned no profile. Stages are listed in the order they first ran; a
    stage that ran without the profile (an older run) is simply absent.
    """
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.repo_profile_id is None:
        return None
    pinned = str(workflow.repo_profile_id)
    rows = db.scalars(
        select(AgentExecution)
        .where(AgentExecution.workflow_id == workflow_id)
        .order_by(AgentExecution.started_at)
    ).all()
    stages: list[str] = []
    for row in rows:
        used = (row.run_metadata or {}).get("repo_profile") or {}
        if used.get("profile_id") == pinned and row.agent_type not in stages:
            stages.append(row.agent_type)
    profile = db.get(RepoProfile, workflow.repo_profile_id)
    where = pinned[:8]
    if profile is not None:
        where = f"{profile.project_path}@{profile.commit_sha[:8]}"
    return f"{where} (profile {pinned[:8]}) used by: {', '.join(stages) or 'no stage yet'}"
