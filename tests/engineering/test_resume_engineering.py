"""``resume_engineering``: restart the engineering step from the preserved last valid state, with
a fresh workspace and the existing upstream artefacts, and refuse when it must not."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeOverride,
    ResumeRefusedError,
    prepare_resume,
    resume_engineering,
)
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.failure_support import (
    artefacts_of,
    audit_events,
    audit_named,
    harness_failure,
    inject,
    run,
    state_of,
)
from tests.engineering.run_support import RunEnv, make_run_env

NO_CHANGES = harness_failure(
    "OpenCode exited 0 but the workspace is unchanged",
    FailureCategory.NO_CHANGES,
    status=CodingStatus.NO_CHANGES,
)
OVERRIDE = ResumeOverride(by="maintainer@example.com", reason="checked the task; try again")


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def resume(env: RunEnv, **kwargs: object) -> object:
    return resume_engineering(env.workflow_id, deps=env.deps, **kwargs)  # type: ignore[arg-type]


def run_lineage(env: RunEnv) -> list:  # type: ignore[type-arg]
    service = ArtefactService(env.db)
    (lineage,) = {a.artefact_id for a in artefacts_of(env, ArtefactType.ENGINEERING_RUN)}
    return service.get_history(lineage)


# ----- when it refuses


def test_only_a_failed_workflow_can_be_resumed(env: RunEnv) -> None:
    assert state_of(env) is WorkflowState.READY_FOR_IMPLEMENTATION
    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert refused.value.code == "not_failed"

    assert run(env).status == "SUCCEEDED"  # now in CI_RUNNING
    with pytest.raises(ResumeRefusedError) as again:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert again.value.code == "not_failed" and state_of(env) is WorkflowState.CI_RUNNING


def test_an_unknown_workflow_is_refused(env: RunEnv) -> None:
    import uuid

    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, uuid.uuid4(), policy=env.deps.policy)
    assert refused.value.code == "workflow_not_found"


def test_a_failure_that_needs_a_human_is_not_resumed_without_an_override(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail("harness", NO_CHANGES)
    assert run(env).needs_human_intervention is True
    assert state_of(env) is WorkflowState.FAILED
    resumed_before = len(audit_named(env, "run_failed"))

    with pytest.raises(ResumeRefusedError) as refused:
        resume(env)
    assert refused.value.code == "escalated" and "override" in str(refused.value)
    assert state_of(env) is WorkflowState.FAILED  # untouched
    assert not [e for e in audit_events(env) if e.event_type is AuditEventType.WORKFLOW_RESUMED]
    assert len(audit_named(env, "run_failed")) == resumed_before


def test_an_override_needs_who_and_why() -> None:
    for by, reason in (("", "because"), ("someone", ""), ("  ", "x")):
        with pytest.raises(ValueError):
            ResumeOverride(by=by, reason=reason)


# ----- the override is recorded


def test_a_human_override_is_audited_with_who_and_why_and_then_the_run_proceeds(
    env: RunEnv,
) -> None:
    injector, _ = inject(env)
    injector.fail("harness", NO_CHANGES)  # the first run fails; the resumed run has no fault
    run(env)

    result = resume(env, override=OVERRIDE)
    assert result.status == "SUCCEEDED"  # type: ignore[attr-defined]

    (event,) = [e for e in audit_events(env) if e.event_type is AuditEventType.WORKFLOW_RESUMED]
    assert event.actor_type is AuditActorType.HUMAN and event.actor_id == OVERRIDE.by
    metadata = event.event_metadata or {}
    assert metadata["override"] == {"by": OVERRIDE.by, "reason": OVERRIDE.reason}
    assert metadata["step"] == "engineering"
    assert metadata["failure"]["category"] == "NO_CHANGES"


# ----- what a resume reuses and what it creates


def config_failure(env: RunEnv) -> None:
    """A failure that only needs the configuration fixed (resumable without an override)."""
    injector, _ = inject(env)
    injector.fail(
        "sandbox.baseline",
        SandboxError(SandboxFailureCategory.IMAGE_NOT_FOUND, "the sandbox image is missing"),
    )


def test_a_config_failure_resumes_without_an_override_and_reuses_the_upstream_artefacts(
    env: RunEnv,
) -> None:
    config_failure(env)
    first = run(env)
    assert first.failure["recommended_action"] == "FIX_CONFIG"  # type: ignore[index]
    assert state_of(env) is WorkflowState.FAILED
    service = ArtefactService(env.db)
    story, design = env.seeded.story, env.seeded.design

    result = resume(env)  # the configuration is "fixed": the fault does not fire again

    assert result.status == "SUCCEEDED" and state_of(env) is WorkflowState.CI_RUNNING  # type: ignore[attr-defined]
    # no upstream work was regenerated
    assert len(service.get_history(story.artefact_id)) == 1
    assert len(service.get_history(design.artefact_id)) == 1
    assert len(artefacts_of(env, ArtefactType.USER_STORY)) == 1
    assert len(artefacts_of(env, ArtefactType.DESIGN)) == 1
    # and the context manifest was found again, not recreated
    assert len(artefacts_of(env, ArtefactType.ENGINEERING_TASK)) == 1


def test_the_new_run_is_the_next_version_of_the_failed_runs_artefact(env: RunEnv) -> None:
    config_failure(env)
    first = run(env)
    result = resume(env)

    history = run_lineage(env)
    assert [v.version for v in history] == [1, 2]
    assert history[0].content["status"] == "FAILED"  # the failed record is never rewritten
    assert history[0].content["run_id"] == first.run_id
    assert history[1].content["status"] == "SUCCEEDED"
    assert history[1].content["run_id"] == result.run_id != first.run_id  # type: ignore[attr-defined]
    resume_info = history[1].content["resume"]
    assert resume_info["previous_run_artefact_id"] == str(history[0].artefact_id)
    assert resume_info["number"] == 1
    assert result.resumed_from_run_artefact_id == str(history[0].artefact_id)  # type: ignore[attr-defined]
    manifest = artefacts_of(env, ArtefactType.ENGINEERING_TASK)[0]
    assert str(manifest.artefact_id) in (history[1].parent_ids or [])


def test_a_resume_always_starts_in_a_fresh_workspace(env: RunEnv) -> None:
    config_failure(env)
    run(env)
    resume(env)
    workspaces = [str(path) for _, path in env.harness.calls]
    assert len(workspaces) == 1  # the first run failed before the agent started
    assert env.run_dirs() == []  # nothing of either attempt is left behind


def test_resume_never_touches_the_iteration_counter(env: RunEnv) -> None:
    config_failure(env)
    run(env)
    resume(env)
    assert env.seeded.workflow.iteration_count == 0


# ----- the caps


def test_resume_cannot_loop_forever_and_the_retry_budget_is_shared(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    injector, _ = inject(env)
    injector.always("harness", harness_failure("OpenCode exited 1: APIError (HTTP 429): slow"))
    shipped = env.deps.policy.engineering_retry()
    assert shipped.max_resumes == 10  # the shipped limit
    # Ten real resumes would only repeat this test slowly: run it against a limit of 3.
    monkeypatch.setattr(
        env.deps.policy, "engineering_retry", lambda: shipped.model_copy(update={"max_resumes": 3})
    )
    limit = shipped.global_max_retries  # 6
    max_resumes = env.deps.policy.engineering_retry().max_resumes  # 3

    results = [run(env)]
    for _ in range(max_resumes):
        results.append(resume(env, override=OVERRIDE))  # type: ignore[arg-type]
    versions = run_lineage(env)

    assert len(versions) == max_resumes + 1
    # each run used what the earlier ones left of the global cap (rate limits: 2 retries a run)
    budgets = [v.content["retries"]["budget_limit"] for v in versions]
    assert budgets == [limit, limit - 2, limit - 4, limit - 6]
    assert [v.content["retries"]["total"] for v in versions] == [2, 2, 2, 0]  # the last had none
    with pytest.raises(ResumeRefusedError) as refused:
        resume(env, override=OVERRIDE)  # type: ignore[arg-type]
    assert refused.value.code == "max_resumes"
    assert state_of(env) is WorkflowState.FAILED


def test_the_run_option_caps_the_retries_of_one_run(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.always("harness", harness_failure("OpenCode exited 1: APIError (HTTP 429): slow"))
    result = run(env, retry_budget=1)
    assert result.retry_count == 1 and len(sleeps) == 1  # the global budget stopped it early
    assert result.failure["retries_exhausted"] is True  # type: ignore[index]
    assert "global retry budget" in result.failure["diagnostics"]["retry_stopped"]  # type: ignore[index]


def test_the_options_model_rejects_a_negative_budget() -> None:
    with pytest.raises(ValueError):
        EngineeringRunOptions(retry_budget=-1)


def test_prepare_resume_does_not_commit_or_restore_when_it_refuses(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail("harness", NO_CHANGES)
    run(env)
    with pytest.raises(ResumeRefusedError):
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert state_of(env) is WorkflowState.FAILED
