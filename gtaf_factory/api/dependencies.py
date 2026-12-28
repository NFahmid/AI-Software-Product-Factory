"""Shared FastAPI dependencies for the control API.

Currently holds only the human-actor-identity boundary used by the
product-approval endpoints. See ``get_human_actor_id`` for why this
exists and its explicit limitations.
"""

from fastapi import Depends, Header, HTTPException, status

from gtaf_factory.orchestrator.workflows.decisions import (
    non_human_actor_problem,
    normalize_actor_id,
)


def get_human_actor_id(x_actor_id: str | None = Header(default=None)) -> str:
    """Resolve the identity of the human making an approval-gate decision.

    This is a **deliberately minimal placeholder** for a real
    authentication system, which this project does not have yet (no
    session/JWT/API-key handling exists anywhere in the codebase). The
    boundary it establishes is what matters: identity
    is something the *server* derives from the request, never a value
    read out of the JSON request body — so an approval endpoint's
    ``ApprovalRequest`` schema has no ``approved_by``/identity field for
    a client to set arbitrarily.

    Today, "derives from the request" means "reads a required header."
    When real authentication is added, only this function needs to
    change (e.g. to validate a bearer token and extract its subject) —
    every service method downstream already only ever receives a plain
    ``str`` identity and has no idea how it was obtained.

    Rejects the request with 401 if the header is missing or blank,
    since an approval action must always be attributable to a specific
    identity (never silently defaulted to "anonymous" or a fixed string).
    """
    actor_id = normalize_actor_id(x_actor_id)
    if actor_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="An X-Actor-Id header identifying the human actor is required.",
        )
    return actor_id


def get_human_decider(actor_id: str = Depends(get_human_actor_id)) -> str:
    """The identity of whoever is deciding a human gate (approve, reject, revise, cancel,
    resolve an intervention): it must not be one of this system's own identities.

    ``get_human_actor_id`` only says *someone* named themselves; this refuses (403) a name that
    belongs to an agent, the orchestrator, a pipeline step or another service account, so those
    cannot approve their own work by sending their own name. It does not authenticate the caller:
    the header is still self-asserted (see docs/architecture.md, operating assumptions and limits).
    """
    problem = non_human_actor_problem(actor_id)
    if problem is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=problem)
    return actor_id
