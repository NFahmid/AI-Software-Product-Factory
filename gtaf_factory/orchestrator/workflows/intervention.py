"""Types for a human's resolution of a workflow waiting in ``HUMAN_INTERVENTION_REQUIRED``.

The resolution itself is ``WorkflowService.resolve_intervention``. This module holds what it and
the API share: the three decisions, the errors, and the rule that only a human may decide.

**Who may decide.** Only an authenticated human. The API route obtains the identity from the
``X-Actor-Id`` header (``gtaf_factory.api.dependencies.get_human_actor_id``; a missing or blank header is a 401),
never from the request body. On top of that the service refuses an actor that is not a human:
``actor_type`` other than ``human``, or an identity that is one of this system's own non-human
actors (the agents, the orchestrator's steps, the state machine; ``is_human_actor_id``). And it is
structurally out of reach of the pipeline: the only code that calls
``resolve_intervention`` is the API route (a test scans the code base for any other caller), and
the state machine refuses to leave the state without the id of the resolution approval it records.
"""

from __future__ import annotations

import enum
import re
import uuid

HUMAN_ACTOR_TYPE = "human"

#: How many extra engineering runs a grant gives when the caller does not say.
DEFAULT_GRANTED_ITERATIONS = 2

#: Identities this system writes into its own audit trail. A request claiming one of these is not
#: a human, whatever its header says. (Matched case-insensitively.)
NON_HUMAN_ACTOR_IDS: frozenset[str] = frozenset(
    {
        "orchestrator",
        "system",
        "agent",
        "reviewer",
        "engineer",
        "design",
        "product_manager",
        "pm",
        "escalation",
        "state_machine",
        "engineering_run",
        "engineering_step",
        "engineering_resume",
        "engineer_context_assembler",
        "review_step",
        "review_precondition",
        "ci_step",
        "ci_gate",
        "validation_engine",
        "gitlab_integration",
        "factory",
    }
)
NON_HUMAN_ACTOR_PREFIXES: tuple[str, ...] = ("agent:", "system:", "orchestrator:", "bot:", "ai:")


#: Words that mark a service account when they are a whole word of the name's local part
#: (``deploy-bot``, ``ci_service``, ``review.agent@corp``); a person's name does not contain them.
NON_HUMAN_NAME_WORDS: frozenset[str] = frozenset(
    {"agent", "bot", "robot", "service", "system", "orchestrator", "automation", "llm", "svc"}
)


def is_human_actor_id(actor_id: str | None) -> bool:
    """False for a blank identity, for this system's own non-human identities and for names that
    mark a service account (an agent, a bot, a service). A caller can still pick any other name:
    this refuses the obvious ones, it does not authenticate anyone."""
    if actor_id is None or not actor_id.strip():
        return False
    name = actor_id.strip().lower()
    if name in NON_HUMAN_ACTOR_IDS or name.startswith(NON_HUMAN_ACTOR_PREFIXES):
        return False
    words = {w for w in re.split(r"[^a-z0-9]+", name.split("@", 1)[0]) if w}
    return not words & NON_HUMAN_NAME_WORDS


class InterventionDecision(enum.StrEnum):
    #: Grant 1..N more engineering runs to this workflow and send it back to ``CHANGES_REQUIRED``.
    GRANT_ADDITIONAL_ITERATIONS = "grant_additional_iterations"
    CANCEL = "cancel"  # -> CANCELLED
    MARK_FAILED = "mark_failed"  # -> FAILED


class InterventionNotAllowedError(Exception):
    """The actor is not a human, so it may not decide (maps to HTTP 403)."""

    def __init__(self, message: str, workflow_id: uuid.UUID | None = None) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)


class InvalidInterventionError(Exception):
    """The decision is malformed: for example a grant outside 1..ceiling (maps to HTTP 422)."""

    def __init__(self, message: str, workflow_id: uuid.UUID | None = None) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)
