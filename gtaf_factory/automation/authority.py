"""Who an automatic decision is taken for, and the check that it may be taken at all.

The services that record a human decision (the risky change set, an escalation) refuse anyone who
is not a person. Full automation does not weaken that check; it is a second, explicit door: the
caller names ``actor_type="automation"`` and hands over an ``AutomationAuthority``, and the service
asks ``verify`` whether that authority holds *now*:

* full automation is on, and the authority's session is the one in force;
* the workflow is one this automation session took from the backlog (a workflow a person started
  by hand is never decided automatically);
* the session was opened by a person.

The decision is then recorded with the actor ``automation:<runner> for <person>``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.automation import (
    AutomationSession,
    AutomationState,
    AutomationTask,
)
from gtaf_factory.orchestrator.workflows.intervention import is_human_actor_id

AUTOMATION_ACTOR_TYPE = "automation"


class AutomationNotAllowedError(Exception):
    """Full automation may not decide this (switched off, or not its workflow)."""


@dataclass(frozen=True)
class AutomationAuthority:
    session_id: uuid.UUID
    #: The person who turned automation on.
    on_behalf_of: str
    runner_id: str
    #: Anything worth keeping about why (recorded with the decision).
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def actor_id(self) -> str:
        return f"automation:{self.runner_id} for {self.on_behalf_of}"[:255]


def verify(db: Session, authority: AutomationAuthority | None, workflow_id: uuid.UUID) -> None:
    """Raise ``AutomationNotAllowedError`` unless ``authority`` may decide for ``workflow_id``."""
    if authority is None:
        raise AutomationNotAllowedError("an automatic decision needs an automation authority")
    row = db.get(AutomationState, 1)
    if row is None or not row.enabled or row.session_id != authority.session_id:
        raise AutomationNotAllowedError(
            "full automation is off, or this decision belongs to a session that has ended"
        )
    session = db.get(AutomationSession, authority.session_id)
    if session is None or session.disabled_at is not None:
        raise AutomationNotAllowedError("the automation session has ended")
    if not is_human_actor_id(session.enabled_by) or session.enabled_by != authority.on_behalf_of:
        raise AutomationNotAllowedError("the automation session names no person")
    task = db.execute(
        select(AutomationTask.task_id).where(
            AutomationTask.workflow_id == workflow_id,
            AutomationTask.session_id == authority.session_id,
        )
    ).first()
    if task is None:
        raise AutomationNotAllowedError(
            "this workflow was not taken from the backlog by full automation; a person decides it"
        )


__all__ = [
    "AUTOMATION_ACTOR_TYPE",
    "AutomationAuthority",
    "AutomationNotAllowedError",
    "verify",
]
