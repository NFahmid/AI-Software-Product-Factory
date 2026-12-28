"""The rules a human gate decision must pass before it is recorded, shared by every front-end.

The API (``api/routes/workflows.py``) and the CLI (``cli/gates.py``) both call these before they
call ``WorkflowService``; neither re-implements them. This module only decides whether a decision
is allowed. It records nothing and changes no state.
"""

from __future__ import annotations

from gtaf_factory.orchestrator.workflows.intervention import is_human_actor_id
from gtaf_factory.policy_engine import PolicyEngine

#: The actor type the approval policy receives. There is no authenticated principal type yet; the
#: front-ends that reach these gates are for humans only (see api.dependencies).
HUMAN_ACTOR_TYPE = "human"
PRODUCT_GATE = "product_approval"
DESIGN_GATE = "design_approval"

#: Decisions the product gate accepts, as the policy names them.
PRODUCT_DECISIONS = ("approve", "reject", "request_revision", "cancel")
#: Decisions the optional design gate accepts.
DESIGN_DECISIONS = ("approve", "reject", "request_revision")


def normalize_actor_id(raw: str | None) -> str | None:
    """The actor id stripped of surrounding whitespace, or None when it is missing or blank."""
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def non_human_actor_problem(actor_id: str) -> str | None:
    """Why this identity may not decide a human gate, or None when it may.

    It refuses the identities this system uses for its own agents, steps and service accounts. It
    does not authenticate anyone (see docs/architecture.md, operating assumptions and limits).
    """
    if is_human_actor_id(actor_id):
        return None
    return "Only a human may decide this gate; that identity belongs to the system."


def enforce_product_decision(
    engine: PolicyEngine,
    decision: str,
    comment: str | None,
    workflow_id: str,
    actor_type: str = HUMAN_ACTOR_TYPE,
) -> None:
    """Enforce the approval policy before a product decision is recorded.

    Raises ``PolicyViolationError`` (with ``rule_id`` and ``message``) when the decision is not
    allowed, for example a revision request without a comment.
    """
    engine.check_approval_decision(
        PRODUCT_GATE,
        decision,
        actor_type=actor_type,
        comment=comment,
        workflow_id=workflow_id,
    )


def enforce_design_decision(
    engine: PolicyEngine,
    decision: str,
    comment: str | None,
    workflow_id: str,
    actor_type: str = HUMAN_ACTOR_TYPE,
) -> None:
    """The same check for the optional design gate (``design_approval`` in the approval policy)."""
    engine.check_approval_decision(
        DESIGN_GATE,
        decision,
        actor_type=actor_type,
        comment=comment,
        workflow_id=workflow_id,
    )
