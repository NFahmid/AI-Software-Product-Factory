"""The design gate's subject: the Design Agent's latest design and its context, read-only."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import attachment_summaries
from gtaf_factory.orchestrator.costs import CostSummaryService, RunCost
from gtaf_factory.orchestrator.workflows.exceptions import WorkflowNotFoundError


@dataclass(frozen=True)
class DesignView:
    workflow_id: uuid.UUID
    design: dict[str, Any]
    design_artefact_id: uuid.UUID
    version: int
    #: The approved User Story the design implements; None when it cannot be read.
    story: dict[str, Any] | None
    story_version: int | None
    #: The run that produced this version, when it is on record.
    run: RunCost | None
    #: What the person asked to change each time they sent the design back, oldest first.
    revision_comments: list[str] = field(default_factory=list)
    #: The request's files: ``(filename, purpose, what the agents get of it)``.
    attachments: list[tuple[str, str, str]] = field(default_factory=list)


def load_design(db: Session, workflow_id: uuid.UUID) -> DesignView:
    if db.get(Workflow, workflow_id) is None:
        raise WorkflowNotFoundError(workflow_id)
    artefacts = ArtefactService(db)
    refs = artefacts.get_for_workflow(workflow_id)
    design_ref = next((a for a in refs if a.type == ArtefactType.DESIGN), None)
    if design_ref is None:
        raise LookupError("The workflow has no design yet.")
    design = artefacts.get_latest_version(design_ref.artefact_id)
    story_ref = next((a for a in refs if a.type == ArtefactType.USER_STORY), None)
    story = artefacts.get_latest_version(story_ref.artefact_id) if story_ref else None

    cost = CostSummaryService(db).for_workflow(workflow_id)
    design_runs = [a for a in cost.agents if a.agent == "design"]
    run: RunCost | None = None
    if design_runs and design_runs[0].runs:
        by_id = {r.execution_id: r for r in design_runs[0].runs}
        run = by_id.get(design.execution_id) if design.execution_id else None
        run = run or design_runs[0].runs[-1]

    revisions = db.scalars(
        select(Approval)
        .where(
            Approval.workflow_id == workflow_id,
            Approval.approval_type == ApprovalType.DESIGN_APPROVAL,
            Approval.decision == ApprovalDecision.REVISION_REQUESTED,
        )
        .order_by(Approval.timestamp)
    ).all()
    return DesignView(
        workflow_id=workflow_id,
        design=design.content,
        design_artefact_id=design.artefact_id,
        version=design.version,
        story=story.content if story else None,
        story_version=story.version if story else None,
        run=run,
        revision_comments=[r.comment or "" for r in revisions],
        attachments=attachment_summaries(db, workflow_id),
    )
