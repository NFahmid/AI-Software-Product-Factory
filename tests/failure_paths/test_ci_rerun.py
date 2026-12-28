"""Re-running only the CI step after a CI failure that gave no verdict on the code.

Real: the database, the state machine, the CI gate and step, the engineering run. Fake: the coding
harness, the CI sandbox and the workspace provider. No Docker, no network, no model.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci.rerun import (
    MAX_CI_RERUNS,
    CiRerunRefusedError,
    check_ci_rerun,
    prepare_ci_rerun,
)
from gtaf_factory.orchestrator.ci.step import CiStepService
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.validation_engine.loader import parse_validation_config
from tests.review_loop.support import LoopEnv, make_loop_env, review_passed


class BrokenWorkspaces:
    """Opening the workspace fails the way a refused Docker mount does: before any check."""

    @contextmanager
    def open(self, workflow_id: uuid.UUID, engineering_run: Artefact) -> Iterator[Path]:
        raise SandboxError(SandboxFailureCategory.DOCKER_FAILURE, "docker create failed (exit 1)")
        yield Path()  # pragma: no cover


def failed_ci_env(tmp_path: Path, db: Session) -> tuple[LoopEnv, CiStepService]:
    """A workflow whose engineering run succeeded and whose CI step crashed without a result."""
    env = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    healthy = env.ci
    env.ci = CiStepService(
        env.db,
        runner=env.ci_sandbox,
        workspaces=BrokenWorkspaces(),  # type: ignore[arg-type]
        config_loader=lambda repository: parse_validation_config(
            "version: 1\nchecks:\n  - name: test\n    command: pytest -q\n"
        ),
    )
    env.run_graph()
    assert env.workflow.current_state is WorkflowState.FAILED
    return env, healthy


def test_a_ci_that_could_not_run_can_be_re_run_for_the_same_commit(
    tmp_path: Path, db: Session
) -> None:
    env, healthy = failed_ci_env(tmp_path, db)
    assert env.artefacts(ArtefactType.CI_RESULT) == []  # nothing judged the code
    runs_before = len(env.harness.calls)

    plan = check_ci_rerun(db, env.workflow_id)
    assert plan.iteration == 1 and plan.commit_sha and plan.branch
    assert plan.last_error is not None and "DOCKER_FAILURE" in plan.last_error

    prepare_ci_rerun(db, env.workflow_id, by="Test Human")
    db.flush()
    assert env.workflow.current_state is WorkflowState.CI_RUNNING

    env.ci = healthy
    env.run_graph(start="ci")

    assert len(env.harness.calls) == runs_before  # the coding agent was not run again
    assert len(env.artefacts(ArtefactType.ENGINEERING_RUN)) == 1
    assert len(env.artefacts(ArtefactType.CI_RESULT)) == 1
    assert ("FAILED", "CI_RUNNING") in env.transitions()
    assert ("CI_RUNNING", "REVIEW_RUNNING") in env.transitions()  # the commit passed this time


def test_the_re_run_is_audited_with_who_and_what(tmp_path: Path, db: Session) -> None:
    env, _ = failed_ci_env(tmp_path, db)

    prepare_ci_rerun(db, env.workflow_id, by="Test Human")
    db.flush()

    events = [
        e
        for e in AuditService(db).list_for_workflow(env.workflow_id)
        if e.event_type is AuditEventType.WORKFLOW_RESUMED
    ]
    assert len(events) == 1
    meta = events[0].event_metadata
    assert meta["step"] == "ci" and meta["rerun_number"] == 1 and meta["commit_sha"]
    assert events[0].actor_id == "Test Human"


def test_a_workflow_that_is_not_failed_is_refused(tmp_path: Path, db: Session) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_passed()])

    with pytest.raises(CiRerunRefusedError) as raised:
        check_ci_rerun(db, env.workflow_id)

    assert raised.value.code == "not_failed"


def test_a_real_verdict_on_the_code_is_never_overturned(tmp_path: Path, db: Session) -> None:
    """CI ran and a required check failed: the code was judged, a re-run must not hide that."""
    from tests.failure_paths.test_ci_and_review_failures import (
        FAILED_TEST,
        ScriptedSandbox,
        with_checks,
    )

    env = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    with_checks(env, tmp_path, ScriptedSandbox({"npm test": [FAILED_TEST]}), "test: npm test")
    env.run_graph(recursion_limit=10)

    with pytest.raises(CiRerunRefusedError) as raised:
        check_ci_rerun(db, env.workflow_id)

    assert raised.value.code in {"not_failed", "has_verdict", "not_a_ci_failure"}


def test_there_is_a_limit_on_re_runs(tmp_path: Path, db: Session) -> None:
    env, _ = failed_ci_env(tmp_path, db)
    from gtaf_factory.database.models.checkpoint import CheckpointStatus
    from gtaf_factory.orchestrator.checkpoints.service import CheckpointService

    for _ in range(MAX_CI_RERUNS):
        CheckpointService(db).create(
            env.workflow_id,
            WorkflowState.CI_RUNNING,
            status=CheckpointStatus.VALID,
            orchestrator_context={"step": "ci", "rerun": True},
        )
    # the most recent CI checkpoint is now a valid one: restore the failure being latest
    CheckpointService(db).create(
        env.workflow_id,
        WorkflowState.FAILED,
        status=CheckpointStatus.FAILED,
        orchestrator_context={"step": "ci", "iteration": 1, "error": "again"},
    )
    db.flush()

    with pytest.raises(CiRerunRefusedError) as raised:
        check_ci_rerun(db, env.workflow_id)

    assert raised.value.code == "too_many"
