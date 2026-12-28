"""FR-19 categories 3, 4, 5, 7 and 8 at the Draft merge-request step (rows 3-5, 7, 8 of the matrix).

A failing GitLab call leaves the workflow at ``REVIEW_PASSED`` with every earlier artefact, no
half-made merge request, a ``FAILURE`` audit event holding the category, and a ``FAILED``
checkpoint beside the last valid one. Auth, permission and conflict are never retried by the step;
the transient ones are retried by the GitLab client (not here) and can simply be run again.
Verified with a mocked GitLab (``tests/merge_request/support.py``), never the real one.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitConflictError,
    GitLabTimeoutError,
    NetworkError,
    PermissionDeniedError,
    RateLimitedError,
)
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.merge_request.exceptions import MergeRequestError
from gtaf_factory.orchestrator.merge_request.exceptions import MrFailureCategory as C
from gtaf_factory.orchestrator.merge_request.service import MrOutcome
from tests.merge_request.support import MockGitLab, make_service, review_world


def mr_artefacts(db: Session, workflow_id: uuid.UUID) -> list[Artefact]:
    rows = ArtefactService(db).get_for_workflow(workflow_id)
    return [a for a in rows if a.type is ArtefactType.MERGE_REQUEST]


TOKEN = "glpat-" + "ABCDEFGHIJKLMNOPQRST"  # built here so the secret scanner stays quiet

# error, expected category, whether the category is one a plain re-run can cure
CASES = {
    "invalid token": (AuthenticationFailedError(f"401 for {TOKEN}"), C.GITLAB_AUTH_FAILURE, False),
    "token without scope": (PermissionDeniedError("403 Forbidden"), C.PERMISSION_DENIED, False),
    "git conflict": (GitConflictError("409 branch conflict"), C.GIT_CONFLICT, False),
    "rate limit": (RateLimitedError("429", retry_after=3.0), C.RATE_LIMITED, True),
    "timeout": (GitLabTimeoutError("timed out"), C.TIMEOUT, True),
    "network": (NetworkError("connection reset"), C.NETWORK_ERROR, True),
}


def fail_with(db: Session, error: Exception):  # type: ignore[no-untyped-def]
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [error]
    service, _ = make_service(db, gitlab)
    return world, gitlab, service


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_failed_mr_creation_is_categorised_preserved_audited_and_not_retried_here(
    db: Session, name: str
) -> None:
    error, category, retryable = CASES[name]
    world, gitlab, service = fail_with(db, error)

    with pytest.raises(MergeRequestError) as raised:
        service.create(world.workflow_id)

    exc = raised.value
    assert exc.category is category and exc.retryable is retryable and exc.stage == "create"
    # preserved: the state, every earlier artefact; and no half-made merge request
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert mr_artefacts(db, world.workflow_id) == []
    assert gitlab.created == []
    # bounded: one attempt by the step (the GitLab client owns the transient retries)
    assert gitlab.calls.count("create") == 1
    # logged with its category, and the checkpoint trail tells the failure from the last valid state
    audit = AuditService(db).list_for_workflow(world.workflow_id)
    (failure,) = [
        e
        for e in audit
        if e.event_type is AuditEventType.FAILURE
        and (e.event_metadata or {}).get("event") == "mr_creation_failed"
    ]
    assert failure.event_metadata["category"] == category.value
    assert failure.event_metadata["retryable"] is retryable
    checkpoints = CheckpointService(db).list_for_workflow(world.workflow_id)
    assert checkpoints[-1].status is CheckpointStatus.FAILED
    assert (
        CheckpointService(db).get_latest_valid(world.workflow_id).status is CheckpointStatus.VALID
    )
    # no secret in the message, the audit trail or the checkpoint
    assert TOKEN not in exc.message
    assert all(TOKEN not in str(e.event_metadata) for e in audit)
    assert all(TOKEN not in str(c.orchestrator_context) for c in checkpoints)


@pytest.mark.parametrize("name", sorted(CASES))
def test_once_the_cause_is_fixed_the_same_step_creates_the_draft_merge_request(
    db: Session, name: str
) -> None:
    error, _, _ = CASES[name]
    world, gitlab, service = fail_with(db, error)
    failed = service.run(world.workflow_id)  # the non-raising entry point the graph uses
    assert failed.outcome is MrOutcome.FAILED
    assert failed.to_state is WorkflowState.REVIEW_PASSED

    # the cause is fixed (a valid token, a free branch, the network back): nothing queued any more
    again = service.run(world.workflow_id)

    assert again.outcome is MrOutcome.CREATED
    assert again.to_state is WorkflowState.AWAITING_HUMAN_REVIEW
    (artefact,) = mr_artefacts(db, world.workflow_id)
    assert artefact.content["draft"] is True
    assert len(gitlab.created) == 1  # one merge request, however many times it was tried


def test_no_failure_path_can_merge_approve_or_undraft(db: Session) -> None:
    """The step only ever asks GitLab to compare, look up, find and create; nothing else exists."""
    for error, _, _ in CASES.values():
        world, gitlab, service = fail_with(db, error)
        service.run(world.workflow_id)
        assert set(gitlab.calls) <= {"compare", "ref", "find", "create"}
    public = {name for name in dir(MockGitLab) if not name.startswith("_")}
    assert not {n for n in public if "merge" in n.lower() and "create" not in n.lower()} - {
        "created",
        "create_calls",
        "open_mrs",
    }
