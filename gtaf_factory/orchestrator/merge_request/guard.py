"""The factory never merges, approves or un-drafts a merge request.

There is no code path that does any of those things: the GitLab client has no such method (a test
inspects it), the policy denies the actions whatever the YAML says
(``gtaf_factory.policy_engine.invariants.FORBIDDEN_ACTIONS``), and the code tripwire scans every shipped
package for the calls. This module is the last, explicit layer: ``MergeRequestGuard.refuse`` is
what anything that *would* try one of those actions has to go through. It writes an audit event
and raises a policy violation, always. It never touches GitLab.
"""

from __future__ import annotations

import enum
import uuid
from typing import NoReturn

from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.policy_engine import PolicyEngine

logger = get_logger(__name__)

ACTOR_ID = "merge_request_guard"


class ForbiddenMergeRequestAction(enum.StrEnum):
    """The actions on a merge request that nothing in the factory may take."""

    MERGE = "merge_merge_request"
    APPROVE = "approve_merge_request"
    MARK_READY = "mark_merge_request_ready"  # take the MR out of Draft


class MergeRequestGuard:
    def __init__(self, db: Session, *, policy: PolicyEngine | None = None) -> None:
        self._db = db
        self._policy = policy or default_policy()
        self._audit = AuditService(db)

    def refuse(
        self,
        action: ForbiddenMergeRequestAction,
        workflow_id: uuid.UUID,
        *,
        requested_by: str = "unknown",
    ) -> NoReturn:
        """Audit the attempt (committed, like the other guards' rejections) and raise
        ``policy_engine.PolicyViolationError`` (rule ``action.forbidden``)."""
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.FAILURE,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "mr_forbidden_action_blocked",
                "workflow_id": str(workflow_id),
                "action": action.value,
                "requested_by": requested_by[:100],
            },
        )
        self._db.commit()
        logger.warning(
            "workflow %s: %s refused (requested by %s)", workflow_id, action.value, requested_by
        )
        # check_action always raises for these: they are in FORBIDDEN_ACTIONS.
        self._policy.check_action(
            action.value, component="merge_request", workflow_id=str(workflow_id)
        )
        raise AssertionError(f"{action.value} is not forbidden by the policy")  # pragma: no cover
