"""Read-only questions the screens ask the database.

Nothing here writes. State transitions, approvals and costs are the services' business; this module
only lists and counts what they stored.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, String, cast, func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.costs import SpendTotals, UsageReportService
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeBudget,
    has_engineering_run,
    resume_budget,
)
from gtaf_factory.orchestrator.repo_connections.models import RepoTarget
from gtaf_factory.policy_engine import PolicyEngine

#: Workflows that no longer go anywhere (the states ``WorkflowService.resume_workflow`` refuses).
TERMINAL_STATES = frozenset(
    {
        WorkflowState.FAILED,
        WorkflowState.CANCELLED,
        WorkflowState.DRAFT_MR_CREATED,
        WorkflowState.AWAITING_HUMAN_REVIEW,
        WorkflowState.PRODUCT_REJECTED,
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
    }
)

#: The states in which the factory waits for a person.
WAITING_ON_HUMAN = (
    WorkflowState.AWAITING_PRODUCT_APPROVAL,
    WorkflowState.AWAITING_HUMAN_REVIEW,
    WorkflowState.HUMAN_INTERVENTION_REQUIRED,
    WorkflowState.AWAITING_CHANGE_APPROVAL,
)

SNIPPET_CHARS = 60


@dataclass(frozen=True)
class WorkflowRow:
    workflow_id: uuid.UUID
    state: WorkflowState
    title: str
    snippet: str
    updated_at: datetime
    spend: SpendTotals | None  # None: no agent has run yet
    #: How many resumes a failed workflow has used and may have (None: not asked for, or
    #: the workflow is not failed).
    resumes: ResumeBudget | None = None

    @property
    def short_id(self) -> str:
        return str(self.workflow_id)[:8]


def _of_repository(query: Select, target: RepoTarget | None) -> Select:
    """Only the workflows of ``target``; None: all.

    A saved connection is matched by its id. The ``.env`` target has no id, and every repository
    ``.env`` ever pointed at stored its workflows that way, so those are also matched by the
    project path of the repo profile they pinned. A workflow that never reached a profile (it
    stopped before the PM step) cannot be placed and stays visible, so it can still be deleted.
    """
    if target is None:
        return query
    if target.connection_id is None:
        return query.where(
            Workflow.repo_connection_id.is_(None),
            Workflow.repo_profile_id.is_(None)
            | Workflow.repo_profile_id.in_(_profiles_of(target.project_path)),
        )
    return query.where(Workflow.repo_connection_id == target.connection_id)


def _profiles_of(project_path: str) -> Select:
    return select(RepoProfile.profile_id).where(
        func.lower(RepoProfile.project_path) == project_path.strip().lower()
    )


def waiting_counts(db: Session, target: RepoTarget | None = None) -> dict[WorkflowState, int]:
    """How many workflows wait on a human in each of the three states (zero when none), for the
    repository ``target`` (every repository when None)."""
    rows = db.execute(
        _of_repository(
            select(Workflow.current_state, func.count())
            .where(Workflow.current_state.in_(WAITING_ON_HUMAN))
            .group_by(Workflow.current_state),
            target,
        )
    ).all()
    counts = {state: 0 for state in WAITING_ON_HUMAN}
    counts.update({state: n for state, n in rows})
    return counts


def _in_repository(db: Session, workflow: Workflow, target: RepoTarget) -> bool:
    if workflow.repo_connection_id != target.connection_id:
        return False
    if target.connection_id is not None or workflow.repo_profile_id is None:
        return True
    return workflow.repo_profile_id in set(db.scalars(_profiles_of(target.project_path)))


def _snippets(db: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = db.execute(
        select(Artefact.workflow_id, Artefact.content)
        .where(Artefact.workflow_id.in_(ids), Artefact.type == ArtefactType.RESEARCH)
        .order_by(Artefact.created_at)
    ).all()
    found: dict[uuid.UUID, str] = {}
    for workflow_id, content in rows:
        if workflow_id not in found and isinstance(content, dict):
            found[workflow_id] = " ".join(str(content.get("description") or "").split())
    return found


def shorten(text: str, limit: int = SNIPPET_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def active_workflows(
    db: Session,
    limit: int = 30,
    *,
    include_terminal: bool = False,
    target: RepoTarget | None = None,
    policy: PolicyEngine | None = None,
) -> list[WorkflowRow]:
    """Workflows that can still move (or, with ``include_terminal``, every workflow), most
    recently updated first, with their cost so far. Only those of ``target`` when it is given.
    With ``policy``, a failed workflow also carries how many resumes it has used."""
    query = _of_repository(select(Workflow), target)
    query = query.order_by(Workflow.updated_at.desc()).limit(limit)
    if not include_terminal:
        # FAILED is terminal for the state machine, but a failed engineering run is resumable.
        query = query.where(Workflow.current_state.notin_(TERMINAL_STATES - {WorkflowState.FAILED}))
    workflows = list(db.scalars(query))
    if not include_terminal:
        workflows = [
            w
            for w in workflows
            if w.current_state is not WorkflowState.FAILED or has_engineering_run(db, w.workflow_id)
        ]
    ids = [w.workflow_id for w in workflows]
    snippets = _snippets(db, ids)
    spend = UsageReportService(db).per_workflow(ids)
    return [
        WorkflowRow(
            workflow_id=w.workflow_id,
            state=w.current_state,
            title=w.name,
            snippet=shorten(snippets.get(w.workflow_id) or w.name),
            updated_at=w.updated_at,
            spend=spend.get(w.workflow_id),
            resumes=(
                resume_budget(db, w.workflow_id, policy)
                if policy is not None and w.current_state is WorkflowState.FAILED
                else None
            ),
        )
        for w in workflows
    ]


def find_workflow(db: Session, text: str, target: RepoTarget | None = None) -> Workflow | None:
    """A workflow by full id or by an unambiguous id prefix (the short id the lists show). A
    workflow of another repository than ``target`` is not found."""
    text = text.strip().lower()
    if not text:
        return None
    try:
        workflow = db.get(Workflow, uuid.UUID(text))
    except ValueError:
        workflow = None
    else:
        if workflow is None or target is None:
            return workflow
        return workflow if _in_repository(db, workflow, target) else None
    if not all(c in "0123456789abcdef-" for c in text) or len(text) < 4:
        return None
    matches = list(
        db.scalars(
            _of_repository(
                select(Workflow).where(cast(Workflow.workflow_id, String).like(f"{text}%")),
                target,
            ).limit(2)
        )
    )
    return matches[0] if len(matches) == 1 else None


def is_continuable(db: Session, workflow_id: uuid.UUID) -> bool:
    """Can the driver take this workflow further? Not once it has ended; a failed engineering run
    can still be resumed."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        return False
    if workflow.current_state is WorkflowState.FAILED:
        return has_engineering_run(db, workflow_id)
    return workflow.current_state not in TERMINAL_STATES
