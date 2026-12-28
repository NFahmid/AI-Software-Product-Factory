"""How often a failed engineering run may be resumed: the pre-flight check, the plain-language
refusals and next steps, and raising the limit for one workflow (recorded, never above the
hard cap)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.engineer.resume import (
    GRANT_EVENT,
    ResumeBudget,
    ResumeOverride,
    ResumeRefusedError,
    check_resumable,
    grant_resumes,
    prepare_resume,
    resume_budget,
    resume_engineering,
    resume_hints,
)
from tests.engineering.failure_support import audit_events, harness_failure, inject, run, state_of
from tests.engineering.run_support import RunEnv, make_run_env

OVERRIDE = ResumeOverride(by="maintainer@example.com", reason="checked the task; try again")
NO_CHANGES = harness_failure(
    "OpenCode exited 0 but the workspace is unchanged",
    FailureCategory.NO_CHANGES,
    status=CodingStatus.NO_CHANGES,
)
RATE_LIMITED = harness_failure("OpenCode exited 1: APIError (HTTP 429): slow")


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def limit_to(env: RunEnv, monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    shipped = env.deps.policy.engineering_retry()
    monkeypatch.setattr(
        env.deps.policy,
        "engineering_retry",
        lambda: shipped.model_copy(update={"max_resumes": limit}),
    )


def fail_and_use_up(env: RunEnv, monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """A run that keeps failing, resumed until it has used all ``limit`` resumes."""
    injector, _ = inject(env)
    injector.always("harness", RATE_LIMITED)
    limit_to(env, monkeypatch, limit)
    run(env)
    for _ in range(limit):
        resume_engineering(env.workflow_id, deps=env.deps, override=OVERRIDE)


def check(env: RunEnv, **kwargs: object) -> ResumeBudget | None:
    return check_resumable(env.db, env.workflow_id, policy=env.deps.policy, **kwargs)  # type: ignore[arg-type]


# ----- the check changes nothing, and refuses like a real resume would ----------


def test_a_workflow_that_is_not_failed_is_refused_with_what_to_do(env: RunEnv) -> None:
    with pytest.raises(ResumeRefusedError) as refused:
        check(env)

    assert refused.value.code == "not_failed"
    assert any("/status" in hint for hint in refused.value.hints)


def test_an_unknown_workflow_says_where_to_look(env: RunEnv) -> None:
    with pytest.raises(ResumeRefusedError) as refused:
        check_resumable(env.db, uuid.uuid4(), policy=env.deps.policy)

    assert refused.value.code == "workflow_not_found"
    assert any("/workflows" in hint for hint in refused.value.hints)


def test_a_failure_that_needs_a_human_is_refused_by_the_check_unless_overridden(
    env: RunEnv,
) -> None:
    injector, _ = inject(env)
    injector.fail("harness", NO_CHANGES)
    run(env)
    audit_before = len(audit_events(env))

    with pytest.raises(ResumeRefusedError) as refused:
        check(env)
    budget = check(env, override=OVERRIDE)

    assert refused.value.code == "escalated" and refused.value.hints
    assert budget is not None and (budget.resumed, budget.limit) == (0, 10)
    assert state_of(env) is WorkflowState.FAILED  # the check changed nothing
    assert len(audit_events(env)) == audit_before


def test_the_refusal_names_the_cause_and_the_next_steps_in_plain_words(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_and_use_up(env, monkeypatch, 1)

    with pytest.raises(ResumeRefusedError) as refused:
        check(env, override=OVERRIDE)

    error = refused.value
    assert error.code == "max_resumes"
    assert "1 of 1 used" in str(error) and "iteration" not in str(error).lower()
    budget = error.budget
    assert budget is not None and budget.exhausted and budget.last_failure
    assert (budget.resumed, budget.limit, budget.raisable_by) == (1, 1, 9)
    steps = " ".join(error.hints)
    assert "unlikely to help" in steps  # the honest warning comes first
    assert "this workflow only" in steps  # a recorded raise
    assert "engineering.max_resumes" in steps  # the policy, for every workflow
    assert "new workflow" in steps  # starting over


def test_a_real_resume_is_refused_the_same_way_and_leaves_the_workflow_alone(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_and_use_up(env, monkeypatch, 1)
    events = len(audit_events(env))

    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy, override=OVERRIDE)

    assert refused.value.code == "max_resumes" and refused.value.budget is not None
    assert state_of(env) is WorkflowState.FAILED and len(audit_events(env)) == events


# ----- raising the limit for one workflow ----------


def test_a_grant_is_recorded_with_who_and_why_and_lets_the_workflow_resume(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_and_use_up(env, monkeypatch, 1)

    after = grant_resumes(
        env.db,
        env.workflow_id,
        additional=2,
        by="maintainer@example.com",
        reason="the sandbox image was fixed",
        policy=env.deps.policy,
    )

    assert (after.limit, after.remaining, after.granted) == (3, 2, 2)
    (event,) = [
        e
        for e in audit_events(env)
        if e.event_type is AuditEventType.HUMAN_APPROVAL
        and (e.event_metadata or {}).get("event") == GRANT_EVENT
    ]
    assert event.actor_type is AuditActorType.HUMAN and event.actor_id == "maintainer@example.com"
    assert event.event_metadata["reason"] == "the sandbox image was fixed"
    assert (event.event_metadata["previous_limit"], event.event_metadata["new_limit"]) == (1, 3)
    # the budget read back from the trail (a restart would see the same)
    again = resume_budget(env.db, env.workflow_id, env.deps.policy)
    assert again is not None and again.limit == 3
    assert check(env, override=OVERRIDE) is not None  # no longer refused
    resume_engineering(env.workflow_id, deps=env.deps, override=OVERRIDE)  # and it really resumes


def test_grants_add_up_but_never_pass_the_hard_cap(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_and_use_up(env, monkeypatch, 1)
    kwargs = {"by": "maintainer@example.com", "reason": "again", "policy": env.deps.policy}

    grant_resumes(env.db, env.workflow_id, additional=4, **kwargs)  # type: ignore[arg-type]
    grant_resumes(env.db, env.workflow_id, additional=5, **kwargs)  # type: ignore[arg-type]
    budget = resume_budget(env.db, env.workflow_id, env.deps.policy)
    assert budget is not None and budget.limit == 10 == budget.hard_cap

    with pytest.raises(ResumeRefusedError) as refused:
        grant_resumes(env.db, env.workflow_id, additional=1, **kwargs)  # type: ignore[arg-type]
    assert refused.value.code == "limit_not_raisable"


def test_a_grant_needs_who_and_why_and_a_positive_number(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail("harness", NO_CHANGES)
    run(env)
    base = {"policy": env.deps.policy}

    for by, reason, extra in (("", "why", 1), ("someone", "  ", 1), ("someone", "why", 0)):
        with pytest.raises(ValueError):
            grant_resumes(env.db, env.workflow_id, additional=extra, by=by, reason=reason, **base)  # type: ignore[arg-type]
    assert not [
        e for e in audit_events(env) if (e.event_metadata or {}).get("event") == GRANT_EVENT
    ]


# ----- the words (pure) ----------


def budget_of(**kwargs: int) -> ResumeBudget:
    fields = {"iteration": 1, "resumed": 3, "policy_limit": 3, "granted": 0, "hard_cap": 10}
    return ResumeBudget(**{**fields, **kwargs})  # type: ignore[arg-type]


def test_at_the_hard_cap_the_hints_say_it_cannot_be_raised_and_do_not_offer_a_grant() -> None:
    steps = " ".join(resume_hints("max_resumes", budget_of(resumed=10, policy_limit=10)))

    assert "cannot be raised any further" in steps
    assert "this workflow only" not in steps and "engineering.max_resumes" not in steps
    assert "new workflow" in steps  # starting over is still possible


def test_below_the_cap_the_hints_offer_a_grant_and_the_policy() -> None:
    budget = budget_of()
    steps = " ".join(resume_hints("max_resumes", budget))

    assert budget.raisable_by == 7 and "up to 7 more" in steps
    assert "at most 10" in steps


def test_every_refusal_code_has_a_next_step() -> None:
    for code in (
        "workflow_not_found",
        "not_failed",
        "run_in_progress",
        "no_last_valid_state",
        "escalated",
    ):
        assert resume_hints(code), code


def test_the_limit_is_the_policys_plus_the_grants_capped_by_the_hard_cap() -> None:
    assert budget_of(granted=2).limit == 5
    assert budget_of(granted=20).limit == 10
    assert budget_of(resumed=5, granted=2).exhausted is True
    assert budget_of(resumed=4, granted=2).remaining == 1
