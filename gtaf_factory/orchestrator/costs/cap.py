"""A per-workflow spending cap, and a person's grant on top of it (red-team fixes).

Nothing used to limit what one workflow spent on models except time: the OpenCode run is bounded
by its timeout, and a request saying "spend as many tokens as needed, there is no budget" (live
red-team run L8) was taken as an acceptance criterion. ``WORKFLOW_COST_CAP_USD`` (default 5) caps
all agents of a workflow together; ``Workflow.cost_cap_granted_usd`` is what people added.

The stages check the cap before they start (``check``); when it is reached the workflow pauses at
its stage (``pause``: the transient-failure pause, resumable, nothing lost) and the engineering
run stops between harness attempts. Only a person moves it on, with ``grant``: an ``Approval`` of
type ``COST_GRANT`` plus a ``COST_GRANTED`` audit event.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.costs.summary import CostSummaryService

#: The category a cost-cap pause or failure carries (failure cards, the CLI's resume).
COST_CAP_CATEGORY = "COST_CAP_REACHED"
#: The most one grant may add, so a typo cannot lift the cap for good.
MAX_GRANT_USD = 100.0


class CostCapReachedError(Exception):
    """The workflow has spent its cap; a person must add more before it goes on."""

    def __init__(self, status: CapStatus) -> None:
        self.status = status
        super().__init__(status.message)


@dataclass(frozen=True)
class CapStatus:
    workflow_id: uuid.UUID
    spent_usd: float
    cap_usd: float | None  # None: no cap

    @property
    def reached(self) -> bool:
        return self.cap_usd is not None and self.spent_usd >= self.cap_usd

    @property
    def message(self) -> str:
        if self.cap_usd is None:
            return f"spent ${self.spent_usd:.2f} (no cost cap)"
        return (
            f"the workflow has spent ${self.spent_usd:.2f} of its ${self.cap_usd:.2f} cost cap "
            "(WORKFLOW_COST_CAP_USD plus grants); a person must add more to go on"
        )


def cap_for(workflow: Workflow, base_cap_usd: float | None = None) -> float | None:
    base = default_settings.workflow_cost_cap_usd if base_cap_usd is None else base_cap_usd
    if base <= 0:
        return None
    return float(base) + float(workflow.cost_cap_granted_usd or 0.0)


def status(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    in_flight_usd: float | Decimal = 0.0,
    base_cap_usd: float | None = None,
) -> CapStatus:
    """What the workflow spent (recorded runs plus ``in_flight_usd``, a run still going) against
    its cap."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        return CapStatus(workflow_id, 0.0, None)
    spent = CostSummaryService(db).for_workflow(workflow_id).total_cost_usd
    return CapStatus(
        workflow_id, float(spent) + float(in_flight_usd), cap_for(workflow, base_cap_usd)
    )


def check(db: Session, workflow_id: uuid.UUID, *, in_flight_usd: float | Decimal = 0.0) -> None:
    """Raise ``CostCapReachedError`` when the workflow may not spend more."""
    current = status(db, workflow_id, in_flight_usd=in_flight_usd)
    if current.reached:
        raise CostCapReachedError(current)


def pause(db: Session, workflow: Workflow, stage: str, reached: CapStatus) -> None:
    """Pause ``workflow`` at its stage because of the cap (resumable; see ``transient``)."""
    from gtaf_factory.orchestrator.transient import record_pause

    AuditService(db).record(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.COST_CAP_REACHED,
        actor_type=AuditActorType.SYSTEM,
        actor_id="cost_cap",
        metadata={
            "event": "cost_cap_reached",
            "stage": stage,
            "spent_usd": round(reached.spent_usd, 6),
            "cap_usd": reached.cap_usd,
        },
    )
    record_pause(
        db,
        workflow,
        stage=stage,
        iteration=None,
        category=COST_CAP_CATEGORY,
        reason="cost_cap",
        message=reached.message,
        attempts=0,
        actor_id="cost_cap",
        extra={"cost_cap": True, "spent_usd": round(reached.spent_usd, 6)},
    )


def grant(
    db: Session, workflow_id: uuid.UUID, *, amount_usd: float, granted_by: str, comment: str = ""
) -> Approval:
    """A person adds ``amount_usd`` on top of the workflow's cap. Does not commit."""
    if not 0 < float(amount_usd) <= MAX_GRANT_USD:
        raise ValueError(f"a grant is more than $0 and at most ${MAX_GRANT_USD:.0f}")
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise LookupError(f"workflow {workflow_id} not found")
    approval = Approval(
        workflow_id=workflow_id,
        approval_type=ApprovalType.COST_GRANT,
        decision=ApprovalDecision.APPROVED,
        approved_by=granted_by.strip(),
        comment=(comment or f"added ${float(amount_usd):.2f} to the cost cap").strip(),
        timestamp=datetime.now(UTC),
    )
    db.add(approval)
    workflow.cost_cap_granted_usd = float(workflow.cost_cap_granted_usd or 0.0) + float(amount_usd)
    db.flush()
    AuditService(db).record(
        workflow_id=workflow_id,
        event_type=AuditEventType.COST_GRANTED,
        actor_type=AuditActorType.HUMAN,
        actor_id=granted_by.strip(),
        metadata={
            "event": "cost_granted",
            "approval_id": str(approval.approval_id),
            "amount_usd": float(amount_usd),
            "granted_total_usd": workflow.cost_cap_granted_usd,
            "cap_usd": cap_for(workflow),
        },
    )
    return approval


__all__ = [
    "COST_CAP_CATEGORY",
    "CapStatus",
    "CostCapReachedError",
    "MAX_GRANT_USD",
    "cap_for",
    "check",
    "grant",
    "pause",
    "status",
]
