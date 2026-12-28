"""The cleanup script: previews by default, deletes the whole footprint of a workflow, nothing else.

Runs against the rolled-back test transaction; the script's interactive ``main`` is not run here.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.database import session as session_module
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.scripts.delete_workflows import (
    delete_workflows,
    main,
    preview,
    select_workflows,
)
from tests.failure_paths.conftest import db  # noqa: F401
from tests.test_workflow_deletion import make_workflow as everything
from tests.test_workflow_deletion import rows_of, running_evaluation


def make_workflow(db: Session, state: WorkflowState) -> Workflow:  # noqa: F811
    workflow = Workflow(name=f"cleanup {state.value}", created_by="test")
    db.add(workflow)
    db.flush()
    workflow.current_state = state
    execution = AgentExecutionService(db).start(workflow.workflow_id, "product_manager")
    AgentExecutionService(db).complete(execution, estimated_cost=Decimal("0.01"))
    ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"description": "x"},
        produced_by="human",
        execution_id=execution.execution_id,  # an artefact that points at an execution
    )
    db.flush()
    return workflow


def count(db: Session, table, workflow: Workflow) -> int:  # noqa: F811
    return (
        db.scalar(
            select(func.count()).select_from(table).where(table.workflow_id == workflow.workflow_id)
        )
        or 0
    )


def test_selecting_by_state_and_by_id_prefix(db: Session) -> None:  # noqa: F811
    failed = make_workflow(db, WorkflowState.FAILED)
    fine = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    by_state = {w.workflow_id for w in select_workflows(db, ["failed"], [])}
    assert failed.workflow_id in by_state and fine.workflow_id not in by_state
    by_id = select_workflows(db, [], [str(fine.workflow_id)[:12]])
    assert [w.workflow_id for w in by_id] == [fine.workflow_id]
    assert select_workflows(db, [], []) == []  # naming nothing selects nothing


def test_the_preview_counts_rows_and_cost_without_deleting(db: Session) -> None:  # noqa: F811
    workflow = make_workflow(db, WorkflowState.FAILED)
    (item,) = preview(db, [workflow])
    assert item.rows["artefacts"] == 1 and item.rows["agent_executions"] == 1
    assert item.rows["audit_events"] >= 2 and item.cost == Decimal("0.010000")
    assert db.get(Workflow, workflow.workflow_id) is not None


def test_delete_removes_the_whole_footprint_of_the_named_workflows_only(
    db: Session,  # noqa: F811
) -> None:
    doomed = make_workflow(db, WorkflowState.FAILED)
    kept = make_workflow(db, WorkflowState.FAILED)

    delete_workflows(db, [doomed.workflow_id])
    db.flush()
    db.expire_all()

    assert db.get(Workflow, doomed.workflow_id) is None
    for table in (Artefact, AgentExecution, AuditEvent):
        assert count(db, table, doomed) == 0
    assert db.get(Workflow, kept.workflow_id) is not None
    assert count(db, Artefact, kept) == 1 and count(db, AgentExecution, kept) == 1


def test_deleting_nothing_is_a_no_op(db: Session) -> None:  # noqa: F811
    workflow = make_workflow(db, WorkflowState.FAILED)
    delete_workflows(db, [])
    assert db.get(Workflow, workflow.workflow_id) is not None


def test_a_workflow_with_one_of_everything_it_can_own_is_deleted(
    db: Session,  # noqa: F811
) -> None:
    doomed, kept = everything(db, "doomed"), everything(db, "kept")
    doomed_id, kept_id = doomed.workflow_id, kept.workflow_id
    kept_before = rows_of(db, kept_id)

    assert all(preview(db, [doomed])[0].rows.values())
    delete_workflows(db, [doomed_id])

    assert set(rows_of(db, doomed_id).values()) == {0}
    assert rows_of(db, kept_id) == kept_before


@pytest.mark.parametrize("delete", [False, True])
def test_the_command_warns_about_a_running_evaluation(
    db: Session,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    delete: bool,
) -> None:
    workflow = everything(db, "being evaluated")
    running_evaluation(db, workflow, timedelta(seconds=1))
    monkeypatch.setattr(session_module, "SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr("builtins.input", lambda _question: "no")

    main(["--id", str(workflow.workflow_id), *(["--delete"] if delete else [])])

    out = capsys.readouterr().out
    assert "evaluation is running now" in out
    assert ("makes a running evaluation fail" in out) is delete
    assert db.get(Workflow, workflow.workflow_id) is not None
