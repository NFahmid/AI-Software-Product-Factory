"""Temporary failures never end a workflow: one classifier, one retry plan, one way to pause.

Every stage meets the same outside world (GitLab, git, the model provider, Docker, the network),
and each used to decide on its own what a failure there meant: review retried a lost diff once
with no wait and then FAILED the workflow; PM and Design FAILED it once the provider's retries
ran out. A dropped connection then cost a whole workflow. This module gives every stage the same
three answers.

**What kind of failure is it?** ``classify`` sorts a failure category (the names the GitLab
module, the LLM layer, the sandbox and the stages already use) into one of four kinds:

==================  ===============================================  =========================
kind                examples                                         what the stage does
==================  ===============================================  =========================
``TRANSIENT``       network error, timeout, rate limit, provider     retry with backoff, then
                    5xx, Docker not answering                        **pause** (resumable)
``INFRASTRUCTURE``  login rejected, no permission, repository or     stop; a person fixes the
                    image missing                                    setup
``AGENT``           invalid output after the correction retries,     the stage's own rule
                    guardrail violation, no changes
``POLICY``          a policy refused it, the CI gate did not pass    the stage's own rule
==================  ===============================================  =========================

**How long to keep trying?** ``TransientRetry`` is the plan for a stage-level retry, from the
policy's ``STAGE_TRANSIENT`` entry (``policies/retry_policy.yaml``: about 10 s, 30 s, 90 s). It sits
*above* each call's own retries (the git runner, the GitLab API client, the LLM client): those
absorb a blip of a second, this one rides out a minute or two of trouble. Before each wait it also
waits for the network to come back when the machine is offline.

**What when it is still failing?** ``record_pause`` leaves the workflow in the state it is in
(``REVIEW_RUNNING``, ``PM_RUNNING``, ``DESIGN_RUNNING``) and records why: a ``FAILURE`` audit event
``stage_paused`` and a FAILED-status checkpoint *at that state* with ``paused: True``, the
category, the attempts and the evidence. Running the stage again (the CLI's Retry now / Resume)
picks it up from there; nothing that was done before is lost or redone. ``FAILED`` is kept for
failures a retry cannot cure.
"""

from __future__ import annotations

import enum
import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.policy_engine.models import RetrySpec

logger = get_logger(__name__)


class FailureKind(enum.StrEnum):
    TRANSIENT = "transient"  # a retry may cure it: retry, then pause
    INFRASTRUCTURE = "infrastructure"  # the setup is wrong: a person fixes it
    AGENT = "agent"  # the agent's output was not acceptable
    POLICY = "policy"  # a rule refused it


TRANSIENT_CATEGORIES = frozenset(
    {
        "RATE_LIMITED",
        "TIMEOUT",
        "NETWORK_ERROR",
        "LLM_API_ERROR",
        "DOCKER_UNAVAILABLE",
        "TRANSIENT",  # the review diff source's own name for the three GitLab ones above
    }
)
INFRASTRUCTURE_CATEGORIES = frozenset(
    {
        "GITLAB_AUTH_FAILURE",
        "PERMISSION_DENIED",
        "REPOSITORY_NOT_FOUND",
        "BRANCH_NOT_FOUND",
        "IMAGE_NOT_FOUND",
        "DOCKER_FAILURE",
        "GIT_COMMAND_FAILED",
        "GITLAB_ERROR",
        "AUTHENTICATION_ERROR",
    }
)
POLICY_CATEGORIES = frozenset(
    {
        "POLICY_VIOLATION",
        "CI_GATE_NOT_PASSED",
        "INDEPENDENCE_POLICY_VIOLATION",
        "HEAD_MISMATCH",
    }
)


def classify(category: str | None, *, transient: bool | None = None) -> FailureKind:
    """The kind of a failure category. ``transient`` is the caller's own verdict when it has one
    (an LLM error that says it cannot be cured by asking again, a GitLab error's ``retryable``):
    it overrides the name, because the same category can be either (a provider error for a
    rejected key is not temporary; one for a 503 is)."""
    name = str(category or "").rsplit(".", 1)[-1].upper()
    if transient is True:
        return FailureKind.TRANSIENT
    if name in TRANSIENT_CATEGORIES and transient is not False:
        return FailureKind.TRANSIENT
    if name in POLICY_CATEGORIES:
        return FailureKind.POLICY
    if name in INFRASTRUCTURE_CATEGORIES or name in TRANSIENT_CATEGORIES:
        return FailureKind.INFRASTRUCTURE
    return FailureKind.AGENT


def is_transient(category: str | None, *, transient: bool | None = None) -> bool:
    return classify(category, transient=transient) is FailureKind.TRANSIENT


#: The policy category of a stage-level retry, and the plan used when a policy does not list it.
STAGE_RETRY_CATEGORY = "STAGE_TRANSIENT"
DEFAULT_STAGE_RETRY = RetrySpec(
    max_attempts=4,
    backoff_base_seconds=10.0,
    backoff_factor=3.0,
    backoff_max_seconds=120.0,
    jitter=True,
)


def stage_retry_spec(policy: Any | None) -> RetrySpec:
    """The policy's ``STAGE_TRANSIENT`` plan; the built-in one when the policy does not list it
    (an older policy file must not turn every temporary failure into an immediate pause)."""
    if policy is None:
        from gtaf_factory.orchestrator.default_policy import default_policy

        policy = default_policy()
    try:
        listed = {key.value for key in policy.retry.retries.by_category}
    except AttributeError:  # a test double without the full policy model
        listed = set()
    if STAGE_RETRY_CATEGORY not in listed:
        return DEFAULT_STAGE_RETRY
    spec: RetrySpec = policy.retry_for(STAGE_RETRY_CATEGORY)
    return spec


@dataclass
class TransientRetry:
    """The stage-level retry plan for one stage run: ``max_attempts`` counts the first try.

    Use ``next_delay(attempts_so_far)`` in a loop that has its own shape (the review step), or
    ``wait`` to sleep before the next try (waiting for the network first when it is down).
    """

    spec: RetrySpec = DEFAULT_STAGE_RETRY
    sleep: Callable[[float], None] = time.sleep
    network_wait: Callable[[str], bool] = wait_if_offline
    rng: Callable[[], float] = field(default=random.random)

    @property
    def max_attempts(self) -> int:
        return int(self.spec.max_attempts)

    def next_delay(self, attempts_so_far: int) -> float | None:
        """Seconds to wait before the next try, or None when the attempts are used up."""
        if attempts_so_far >= self.max_attempts:
            return None
        return self.spec.delay(attempts_so_far - 1, self.rng())

    def wait(self, delay: float, what: str) -> None:
        try:
            self.network_wait(what)  # blocks while the machine is offline (when switched on)
        except Exception:  # noqa: BLE001 - waiting for the network must never fail a stage
            logger.debug("network wait failed for %s", what, exc_info=True)
        if delay > 0:
            self.sleep(delay)


def record_pause(
    db: Session,
    workflow: Workflow,
    *,
    stage: str,
    category: str,
    message: str,
    actor_id: str,
    reason: str | None = None,
    attempts: int | None = None,
    iteration: int | None = None,
    diagnostics: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record that ``stage`` paused on a temporary failure; the workflow state is not changed.

    Writes the ``stage_paused`` audit event and a FAILED-status checkpoint at the current state
    (the failure card reads it as *paused*, the CLI offers Retry now). Does not commit.
    """
    message = default_redactor.redact(message)
    evidence = default_redactor.redact_obj(dict(diagnostics or {}))
    state = workflow.current_state
    common = {
        "stage": stage,
        "iteration": iteration,
        "category": category,
        "kind": FailureKind.TRANSIENT.value,
        "attempts": attempts,
        "state": str(state),
        "resumable": True,
        "reason": message,
        "reason_code": reason,
    }
    AuditService(db).record(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.FAILURE,
        actor_type=AuditActorType.SYSTEM,
        actor_id=actor_id,
        metadata={
            "event": "stage_paused",
            "workflow_id": str(workflow.workflow_id),
            **common,
            **({"details": evidence} if evidence else {}),
            **(extra or {}),
        },
    )
    CheckpointService(db).create(
        workflow.workflow_id,
        state,
        status=CheckpointStatus.FAILED,
        iteration_count=workflow.iteration_count,
        error_message=message[:500],
        orchestrator_context={
            "step": stage,
            "iteration": iteration,
            "failure_category": category,
            "reason": reason,
            "retryable": True,
            "paused": True,
            "resumable": True,
            "attempts": attempts,
            "diagnostics": evidence,
            "last_valid_state": str(state),
            **(extra or {}),
        },
    )


def paused_stage(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The pause the workflow is in now, or None: its newest checkpoint is a pause recorded at
    the workflow's current state (anything newer means the stage ran again)."""
    from sqlalchemy import select

    from gtaf_factory.database.models.checkpoint import Checkpoint

    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        return None
    rows = db.scalars(select(Checkpoint).where(Checkpoint.workflow_id == workflow_id)).all()
    if not rows:
        return None
    latest = max(rows, key=lambda c: (c.created_at, c.status is CheckpointStatus.FAILED))
    context = dict(latest.orchestrator_context or {})
    if (
        latest.status is CheckpointStatus.FAILED
        and latest.state is workflow.current_state
        and context.get("resumable")
    ):
        return {"stage": context.get("step"), "message": latest.error_message, **context}
    return None


__all__ = [
    "DEFAULT_STAGE_RETRY",
    "FailureKind",
    "STAGE_RETRY_CATEGORY",
    "TransientRetry",
    "classify",
    "is_transient",
    "paused_stage",
    "record_pause",
    "stage_retry_spec",
]
