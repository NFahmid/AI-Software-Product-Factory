"""Exit criteria (real Docker + real database): broken code never gets past the CI gate.

A small project with a deliberately broken test is validated in the real sandbox, starting from
``CI_RUNNING``. The workflow must end in ``CHANGES_REQUIRED`` and never touch ``REVIEW_RUNNING``
or ``REVIEW_PASSED``, and the state machine must refuse to enter review even if asked. Then the
test is fixed and the same pipeline lets the workflow through. Skipped without Docker (and the
sandbox image) or without PostgreSQL.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci import assert_ci_gate_passed
from gtaf_factory.orchestrator.ci.step import CiStepService, StaticWorkspaceProvider
from gtaf_factory.orchestrator.state_machine import (
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
    make_audit_listener,
)
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.validation_engine import GateOutcome, parse_validation_config
from gtaf_factory.validation_engine.review import get_ci_result_for_review
from gtaf_factory.validation_engine.runner import build_default_runner
from tests.validation_engine.support import set_state
from tests.validation_engine.test_docker_integration import _docker_problem, _force_rmtree

pytestmark = pytest.mark.docker

CONFIG = parse_validation_config(
    """
checks:
  - {name: syntax, command: python -m py_compile calc.py, kind: lint}
  - {name: test, command: pytest -q -p no:cacheprovider}
"""
)
TEST_BROKEN = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) == 5\n"
TEST_FIXED = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n"


@pytest.fixture
def project() -> Iterator[Path]:
    problem = _docker_problem()
    if problem:
        pytest.skip(problem)
    root = Path(SandboxSettings().factory_workspace_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    wf_dir = root / f"ci-it-{uuid.uuid4().hex[:10]}"
    repo = wf_dir / "run" / "repo"
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(TEST_BROKEN, encoding="utf-8")
    yield repo
    if wf_dir.exists():
        _force_rmtree(wf_dir)


def new_engineering_run(db, workflow, iteration: int):
    return ArtefactService(db).create(
        workflow.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {
            "schema": "engineering-run/2",
            "run_id": f"eng-{iteration}",
            "iteration": iteration,
            "repository": {"name": "bookreader/bookreader-web"},
        },
        produced_by="engineering_run",
    )


def transitions(db, workflow) -> list[tuple[str, str]]:
    events = AuditService(db).list_for_workflow(workflow.workflow_id)
    return [
        (e.event_metadata["from_state"], e.event_metadata["to_state"])
        for e in events
        if e.event_type is AuditEventType.STATE_TRANSITIONED
    ]


def test_broken_code_is_stopped_by_the_gate_and_fixed_code_goes_through(db, workflow, project):
    step = CiStepService(
        db,
        runner=build_default_runner(),
        workspaces=StaticWorkspaceProvider(project),
        config_loader=lambda repository: CONFIG,
    )

    # --- iteration 1: the test is broken ---------------------------------------------------
    new_engineering_run(db, workflow, 1)
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    first = step.run(workflow.workflow_id)

    assert first.decision.outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert workflow.current_state is WorkflowState.CHANGES_REQUIRED
    visited = {state for pair in transitions(db, workflow) for state in pair}
    assert not visited & {"REVIEW_RUNNING", "REVIEW_PASSED"}

    review = get_ci_result_for_review(db, workflow.workflow_id)
    (failed,) = review.summary.failed_required
    assert (failed.name, failed.status.value, failed.exit_code) == ("test", "failed", 1)
    assert failed.failure_category.value == "TEST_FAILURE"
    assert "assert" in failed.stdout_tail  # pytest says what broke, in the tail the reviewer sees
    assert [b.check for b in first.decision.blocking] == ["test"]  # the syntax check passed

    # even asked directly, the state machine will not let broken code into review
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    machine = WorkflowStateMachine([make_audit_listener(db, actor_id="test")])
    with pytest.raises(InvalidWorkflowTransitionError, match="CI gate"):
        machine.transition(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert workflow.current_state is WorkflowState.CI_RUNNING

    # --- iteration 2: the test is fixed ----------------------------------------------------
    (project / "test_calc.py").write_text(TEST_FIXED, encoding="utf-8")
    set_state(db, workflow, WorkflowState.CHANGES_REQUIRED)
    machine.transition(db, workflow, WorkflowState.ENGINEERING_RUNNING)
    new_engineering_run(db, workflow, 2)
    machine.transition(db, workflow, WorkflowState.CI_RUNNING)
    second = step.run(workflow.workflow_id)

    assert second.decision.outcome is GateOutcome.PASSED
    assert workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert second.ci_result_artefact_id == first.ci_result_artefact_id  # same lineage ...
    assert (first.decision.ci_result_version, second.decision.ci_result_version) == (1, 2)
    assert assert_ci_gate_passed(db, workflow.workflow_id).iteration == 2
    assert ("CI_RUNNING", "REVIEW_RUNNING") in transitions(db, workflow)
