"""``handle_failure``: idempotent, resilient to its own collaborators failing, free of secrets;
and the interrupted / crashed run, which must never leave the workflow stuck."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer import failure_handler, resume
from gtaf_factory.orchestrator.engineer import run as run_module
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeRefusedError,
    detect_stale_run,
    prepare_resume,
)
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.failure_support import (
    FAKE_GITLAB_TOKEN,
    FAKE_MODEL_KEY,
    artefacts_of,
    audit_events,
    audit_named,
    checkpoints,
    executions,
    harness_failure,
    inject,
    run,
    run_artefact,
    stamp_old,
    state_of,
)
from tests.engineering.run_support import RunEnv, ScriptedHarness, make_run_env
from tests.engineering.test_failure_scenarios import _everything_stored


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def failing_run_env(tmp_path: Path, db: Session) -> RunEnv:
    """A run that fails after the agent started: it changes nothing (NO_CHANGES)."""
    return make_run_env(tmp_path, db, harness=ScriptedHarness(files={}))


# ----- idempotence


def test_handling_the_same_failure_twice_records_it_once(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = failing_run_env(tmp_path, db)
    real = run_module.handle_failure

    def twice(ctx: Any) -> None:
        real(ctx)
        real(ctx)  # a second call must be a no-op, not a duplicate record or an error

    monkeypatch.setattr(run_module, "handle_failure", twice)
    result = run(env)

    assert result.status == "FAILED" and result.handler_errors == []
    assert len(artefacts_of(env, ArtefactType.ENGINEERING_RUN)) == 1
    assert len(artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)) == 1
    assert len([c for c in checkpoints(env) if c.status is CheckpointStatus.FAILED]) == 1
    assert len(audit_named(env, "run_failed")) == 1
    assert len(executions(env)) == 1 and state_of(env) is WorkflowState.FAILED


# ----- it never raises and never masks the original failure


@pytest.mark.parametrize(
    "stage",
    [
        "_store_evidence",
        "_fail_execution",
        "_audit_failure",
        "_failed_checkpoint",
        "_move_to_failed",
    ],
)
def test_a_stage_that_fails_neither_raises_nor_hides_the_original_failure(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    env = failing_run_env(tmp_path, db)
    env.deps.evidence_dir = tmp_path / "evidence"

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"{stage} is broken: token {FAKE_GITLAB_TOKEN}")

    target = "write_run_artefacts" if stage == "_store_evidence" else stage
    monkeypatch.setattr(failure_handler, target, broken)
    result = run(env)  # must not raise

    assert result.status == "FAILED"
    assert result.failure is not None and result.failure["category"] == "NO_CHANGES"  # not masked
    name = {
        "_store_evidence": "artefacts",
        "_fail_execution": "execution",
        "_audit_failure": "audit",
        "_failed_checkpoint": "checkpoint",
        "_move_to_failed": "state",
    }[stage]
    assert any(error.startswith(name) for error in result.handler_errors)
    assert FAKE_GITLAB_TOKEN not in "".join(result.handler_errors)  # only the type, never the text
    # the other stages still did their job, and cleanup always happens
    assert env.run_dirs() == [] and result.cleanup["workspace_removed"] is True
    if stage != "_move_to_failed":
        assert state_of(env) is WorkflowState.FAILED
    if stage != "_fail_execution":
        assert executions(env)[0].status.value == "FAILED"
    if stage != "_failed_checkpoint":
        assert [c for c in checkpoints(env) if c.status is CheckpointStatus.FAILED]
    if stage == "_store_evidence":
        files = list((tmp_path / "evidence").glob("*.json"))
        assert files, "the evidence must survive an unavailable artefact store"
        assert FAKE_GITLAB_TOKEN not in files[0].read_text(encoding="utf-8")
        assert result.evidence_files


def test_a_store_that_is_down_entirely_still_ends_in_a_failed_workflow(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = failing_run_env(tmp_path, db)
    env.deps.evidence_dir = tmp_path / "evidence"

    def down(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the artefact store is down")

    injector, _ = inject(env)

    def store_goes_down(**_: Any) -> None:
        monkeypatch.setattr(ArtefactService, "create", down)
        monkeypatch.setattr(ArtefactService, "create_version", down)

    injector.fail("harness", store_goes_down)  # a side effect: the harness then runs as usual
    result = run(env)
    assert result.status == "FAILED" and result.failure["category"] == "NO_CHANGES"  # type: ignore[index]
    assert state_of(env) is WorkflowState.FAILED  # not stuck in ENGINEERING_RUNNING
    assert result.handler_errors and result.evidence_files


# ----- secret hygiene


def test_no_secret_appears_in_any_log_artefact_audit_event_or_diagnostic(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_MODEL_KEY)
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", FAKE_GITLAB_TOKEN)
    env = make_run_env(tmp_path, db)
    injector, _ = inject(env, secrets=True)
    # the key and the token in a harness failure, in a docker error and in a GitLab error
    both = f"key={FAKE_MODEL_KEY} token={FAKE_GITLAB_TOKEN}"
    injector.always(
        "harness", harness_failure(f"APIError (HTTP 401): {both}", stdout=both, stderr=both)
    )
    injector.fail(
        "sandbox.baseline",
        SandboxError(SandboxFailureCategory.DOCKER_FAILURE, f"container died {both}"),
    )
    with caplog.at_level("DEBUG"):
        result = run(env)

    assert result.status == "FAILED"
    stored = _everything_stored(env, result) + caplog.text
    for secret in (FAKE_MODEL_KEY, FAKE_GITLAB_TOKEN):
        assert secret not in stored
    for exc_text in (str(e.event_metadata) for e in audit_events(env)):
        assert FAKE_MODEL_KEY not in exc_text and FAKE_GITLAB_TOKEN not in exc_text


# ----- interruption


def test_an_interrupt_is_recorded_before_it_propagates_and_is_resumable(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail("harness", KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run(env)

    assert state_of(env) is WorkflowState.FAILED  # not stuck in ENGINEERING_RUNNING
    run_record = run_artefact(env).content
    assert run_record["status"] == "FAILED"
    assert run_record["failure"]["category"] == "INTERRUPTED"
    assert run_record["failure"]["recommended_action"] == "RETRY"
    assert run_record["escalation"]["needs_human_intervention"] is False
    assert env.run_dirs() == [] and env.docker.rows == []
    # an interrupted run needs no human decision: it can be resumed as is
    plan = prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert plan.restored_state is WorkflowState.READY_FOR_IMPLEMENTATION
    assert state_of(env) is WorkflowState.READY_FOR_IMPLEMENTATION


# ----- a crash (nothing could be recorded)


def crashed_env(tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch) -> RunEnv:
    """The process died mid-run: no failure was recorded and the workflow is still running."""
    env = make_run_env(tmp_path, db)
    injector, _ = inject(env)
    injector.fail("harness", RuntimeError("the machine lost power"))
    monkeypatch.setattr(run_module, "handle_failure", lambda ctx: None)
    result = run(env)
    assert result.status == "FAILED"  # what the dead process would have returned
    return env


def test_a_crash_leaves_a_stale_engineering_running_that_resume_recognises(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = crashed_env(tmp_path, db, monkeypatch)
    assert state_of(env) is WorkflowState.ENGINEERING_RUNNING
    assert artefacts_of(env, ArtefactType.ENGINEERING_RUN) == []

    # a run that just started is not stale: two runs must never work on one workflow
    assert detect_stale_run(env.db, env.workflow_id, stale_after_seconds=3600) is None
    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert refused.value.code == "run_in_progress"
    assert state_of(env) is WorkflowState.ENGINEERING_RUNNING

    # an old one with no result is presumed dead
    stamp_old(env)
    stale = detect_stale_run(env.db, env.workflow_id, stale_after_seconds=3600)
    assert stale is not None and stale.iteration == 1 and not stale.failure_recorded

    plan = prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert plan.was_stale and plan.restored_state is WorkflowState.READY_FOR_IMPLEMENTATION
    assert state_of(env) is WorkflowState.READY_FOR_IMPLEMENTATION
    record = run_artefact(env).content
    assert record["status"] == "FAILED" and record["failure"]["category"] == "INTERRUPTED"
    assert audit_named(env, "run_presumed_dead")


def test_a_failure_whose_state_change_was_lost_is_recovered_at_once(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = failing_run_env(tmp_path, db)
    monkeypatch.setattr(
        failure_handler, "_move_to_failed", lambda ctx: (_ for _ in ()).throw(RuntimeError("x"))
    )
    result = run(env)
    assert state_of(env) is WorkflowState.ENGINEERING_RUNNING and result.handler_errors
    monkeypatch.undo()

    # the run's own FAILED record exists, so no waiting; its escalation (NO_CHANGES needs a
    # human) is still honoured
    stale = detect_stale_run(env.db, env.workflow_id, stale_after_seconds=10**9)
    assert stale is not None and stale.failure_recorded
    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert refused.value.code == "escalated"


def test_a_failure_with_no_recorded_details_is_treated_as_needing_a_human(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = failing_run_env(tmp_path, db)
    for stage in ("_store_evidence", "_failed_checkpoint"):
        monkeypatch.setattr(
            failure_handler, stage, lambda ctx: (_ for _ in ()).throw(RuntimeError("x"))
        )
    run(env)
    assert state_of(env) is WorkflowState.FAILED
    assert not [c for c in checkpoints(env) if c.status is CheckpointStatus.FAILED]
    with pytest.raises(ResumeRefusedError) as refused:
        prepare_resume(env.db, env.workflow_id, policy=env.deps.policy)
    assert refused.value.code == "escalated"  # unknown failure: never resumed automatically


def test_the_resume_module_does_not_use_the_pm_or_design_agents() -> None:
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(resume))
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    }
    banned = (
        "gtaf_factory.agents.pm",
        "gtaf_factory.agents.design",
        "gtaf_factory.orchestrator.pm",
        "gtaf_factory.orchestrator.design",
    )
    assert not [m for m in imported if m.startswith(banned)]


def test_audit_events_for_the_failure_use_existing_event_types(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("harness", harness_failure("OpenCode exited 1: APIError (HTTP 401): bad key"))
    run(env)
    types = {e.event_type for e in audit_events(env)}
    assert AuditEventType.FAILURE in types  # run_failed and escalation_required
    assert AuditEventType.CODE_GENERATION in types and AuditEventType.CODE_GENERATED in types
    assert FailureCategory.MODEL_FAILURE.value  # the harness category enum is untouched
    assert CodingStatus.FAILED.value == "FAILED"


def test_a_person_can_declare_a_young_run_dead_and_it_is_recorded(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker or the database stopped under a running step: the run is minutes old, not an hour,
    but a person knows it is dead. Resume then records the interruption and goes on, with who said
    so and why on the audit trail."""
    from gtaf_factory.orchestrator.engineer.resume import ResumeOverride, resume_engineering

    env = crashed_env(tmp_path, db, monkeypatch)
    with pytest.raises(ValueError, match="needs who decided"):
        resume_engineering(env.workflow_id, deps=env.deps, assume_dead=True)
    with pytest.raises(ResumeRefusedError) as refused:  # without the word of a person: refused
        resume_engineering(env.workflow_id, deps=env.deps)
    assert refused.value.code == "run_in_progress"

    override = ResumeOverride(by="alex@example.com", reason="docker stopped under the run")
    result = resume_engineering(env.workflow_id, deps=env.deps, override=override, assume_dead=True)

    assert result.status == "SUCCEEDED"
    assert audit_named(env, "run_presumed_dead")
    resumed = audit_named(env, "workflow_resumed") or [
        e for e in audit_events(env) if (e.event_metadata or {}).get("stale_run_recovered") is True
    ]
    assert resumed
