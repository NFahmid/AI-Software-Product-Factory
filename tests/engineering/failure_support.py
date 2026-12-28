"""Helpers for the failure-handling tests: wire fault injection into a ``RunEnv`` and assert, in
one place, everything a cleanly handled failure must leave behind."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
    failed_result,
)
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
)
from tests.engineering.fault_injection import (
    FaultInjectingDockerCli,
    FaultInjectingGitLab,
    FaultInjectingHarness,
    FaultInjectingRunner,
    FaultInjector,
)
from tests.engineering.run_support import RunEnv

FAKE_MODEL_KEY = "MODEL-KEY-Zq81xk2pLmWv"  # no recognisable token shape: only exact-value
FAKE_GITLAB_TOKEN = "GITLAB-TOKEN-Qm44ra9TyUe"  # redaction can catch these two


def inject(env: RunEnv, *, secrets: bool = False) -> tuple[FaultInjector, list[float]]:
    """Put the fault injector between the run and its collaborators; no real waiting."""
    injector = FaultInjector()
    sleeps: list[float] = []
    deps = env.deps
    deps.gitlab = FaultInjectingGitLab(deps.gitlab, injector)  # type: ignore[assignment]
    deps.runner = FaultInjectingRunner(deps.runner, injector)  # type: ignore[assignment]
    deps.docker_cli = FaultInjectingDockerCli(deps.docker_cli, injector)  # type: ignore[assignment]
    deps.harness = FaultInjectingHarness(deps.harness, injector)
    deps.sleep = sleeps.append
    deps.rng = lambda: 1.0
    deps.evidence_dir = env.tmp_path / "evidence"
    if secrets:
        deps.known_secrets = [*deps.known_secrets, FAKE_MODEL_KEY, FAKE_GITLAB_TOKEN]
    return injector, sleeps


def run(env: RunEnv, **options: Any) -> EngineeringRunResult:
    return run_engineering(env.workflow_id, deps=env.deps, options=EngineeringRunOptions(**options))


def harness_failure(
    reason: str,
    category: FailureCategory = FailureCategory.MODEL_FAILURE,
    *,
    status: CodingStatus = CodingStatus.FAILED,
    **fields: Any,
) -> Any:
    """An effect for ``FaultInjector``: the harness returns this failed result."""

    def effect(task: CodingTask, **_: Any) -> CodingResult:
        return failed_result(
            task,
            harness_name="scripted",
            category=category,
            reason=reason,
            status=status,
            **fields,
        )

    return effect


# ----- reading back what a run left in the database


def state_of(env: RunEnv) -> WorkflowState:
    env.db.refresh(env.seeded.workflow)
    return env.seeded.workflow.current_state


def run_artefact(env: RunEnv) -> Artefact:
    """The (latest version of the) ENGINEERING_RUN artefact."""
    service = ArtefactService(env.db)
    rows = [
        a
        for a in service.get_for_workflow(env.workflow_id)
        if a.type == ArtefactType.ENGINEERING_RUN
    ]
    assert rows, "no ENGINEERING_RUN artefact was written"
    return service.get_latest_version(rows[0].artefact_id)


def artefacts_of(env: RunEnv, kind: ArtefactType) -> list[Artefact]:
    return [a for a in ArtefactService(env.db).get_for_workflow(env.workflow_id) if a.type == kind]


def executions(env: RunEnv) -> list[AgentExecution]:
    return list(
        env.db.scalars(select(AgentExecution).where(AgentExecution.workflow_id == env.workflow_id))
    )


def checkpoints(env: RunEnv) -> list[Checkpoint]:
    return CheckpointService(env.db).list_for_workflow(env.workflow_id)


def audit_events(env: RunEnv) -> list[AuditEvent]:
    return list(
        env.db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workflow_id == env.workflow_id)
            .order_by(AuditEvent.sequence)
        )
    )


def audit_names(env: RunEnv) -> list[str]:
    return [str((e.event_metadata or {}).get("event", e.event_type)) for e in audit_events(env)]


def audit_named(env: RunEnv, name: str) -> list[dict[str, Any]]:
    return [
        dict(e.event_metadata or {})
        for e in audit_events(env)
        if (e.event_metadata or {}).get("event") == name
    ]


def stamp_old(env: RunEnv, *, seconds: int = 7200) -> None:
    """Make every checkpoint look old, as if the run had started ``seconds`` ago."""
    for checkpoint in checkpoints(env):
        checkpoint.created_at = datetime.now(UTC) - timedelta(seconds=seconds)
    env.db.flush()


# ----- the standard checklist


def assert_failed_cleanly(
    env: RunEnv,
    result: EngineeringRunResult,
    *,
    category: str,
    reason: str,
    retryable: bool,
    action: str,
    needs_human: bool,
    retries: int = 0,
    exhausted: bool = False,
    started: bool = True,
    last_valid: str = WorkflowState.READY_FOR_IMPLEMENTATION.value,
    pushed: bool = False,
    execution: bool | None = None,
) -> None:
    """Everything a handled engineering failure must leave behind."""
    # the failure, classified
    assert result.status == "FAILED", result
    assert result.failure is not None
    assert (result.failure["category"], result.failure["reason"]) == (category, reason), (
        result.failure
    )
    assert result.failure["retryable"] is retryable
    assert result.recommended_action == action
    assert result.needs_human_intervention is needs_human
    assert result.failure["retries_exhausted"] is exhausted
    assert result.retry_count == retries
    assert result.last_valid_state == last_valid
    assert result.pushed is pushed
    # retries are not correction iterations
    assert env.seeded.workflow.iteration_count == 0
    # cleanup, whatever happened
    # (a run refused before it began never had a workspace to remove)
    assert result.cleanup.get("workspace_removed") is (True if started else None) or (
        not started and result.cleanup.get("workspace_removed") is True
    )
    assert result.cleanup.get("containers_removed") in (True, None)
    assert env.run_dirs() == []
    assert not [r for r in env.docker.rows], "a container was left behind"

    if not started:
        # refused before the run began: the workflow keeps its state, nothing is stored
        assert state_of(env).value == last_valid
        assert not artefacts_of(env, ArtefactType.ENGINEERING_RUN)
        pre = audit_named(env, "preflight_failed")
        assert pre and pre[-1]["failure_category"] == category
        return

    # the workflow is FAILED, never stuck in ENGINEERING_RUNNING
    assert state_of(env) is WorkflowState.FAILED
    assert result.final_state == "FAILED"
    assert result.handler_errors == []
    # a failed engineering artefact that points at the evidence
    run = run_artefact(env)
    content = run.content
    assert content["status"] == "FAILED" and content["failure"]["category"] == category
    assert content["last_valid_state"] == last_valid
    assert content["retries"]["total"] == retries
    assert content["escalation"]["needs_human_intervention"] is needs_human
    assert {str(env.seeded.story.artefact_id), str(env.seeded.design.artefact_id)} <= set(
        run.parent_ids or []
    )
    logs = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert logs and result.logs_artefact_id == str(logs[-1].artefact_id)
    # the input artefacts are untouched
    service = ArtefactService(env.db)
    assert len(service.get_history(env.seeded.story.artefact_id)) == 1
    assert len(service.get_history(env.seeded.design.artefact_id)) == 1
    # the agent execution (when the agent had started) is failed with its retry count
    rows = executions(env)
    if execution is None:
        execution = result.agent_execution_id is not None
    if execution:
        assert len(rows) == 1 and rows[0].status is AgentExecutionStatus.FAILED
        assert rows[0].error_message and f"{category}.{reason}" in rows[0].error_message
        assert rows[0].retry_count == retries
    else:
        assert rows == []
    # the audit trail
    names = audit_names(env)
    assert "run_failed" in names and "evidence_preserved" in names
    failed = audit_named(env, "run_failed")[-1]
    assert (
        failed["failure_category"] == category and failed["needs_human_intervention"] is needs_human
    )
    assert ("escalation_required" in names) is needs_human
    # last valid state is a VALID checkpoint; the failure is a separate FAILED one
    rows_cp = checkpoints(env)
    valid = [c for c in rows_cp if c.status is CheckpointStatus.VALID]
    failed_cp = [c for c in rows_cp if c.status is CheckpointStatus.FAILED]
    assert valid and valid[-1].state.value == last_valid
    assert failed_cp
    context = failed_cp[-1].orchestrator_context or {}
    assert context["category"] == category
    assert context["needs_human_intervention"] is needs_human
    assert context["last_valid_state"] == last_valid
