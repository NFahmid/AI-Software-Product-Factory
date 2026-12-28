"""The product flow end to end through the real screens: create, PM run, decide.

Keystrokes are piped into prompt_toolkit exactly as a person would type them (``ENTER``, digit
shortcuts, Esc+Enter to submit the editor). The language model is the only fake.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.screens.main_menu import run_main_menu
from gtaf_factory.cli.screens.new_workflow import new_workflow
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.approval import Approval, ApprovalDecision
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from tests.cli.conftest import ACTOR
from tests.cli.support import CTRL_C, ENTER, ESC_ENTER, NO_FILES
from tests.test_graph_api_integration import valid_design_response, valid_pm_response
from tests.test_pm_run_endpoint import revised_pm_response

PROBLEM = "Readers lose their streak when they miss a scheduled reading session."

# Menu positions (the digit shortcut selects at once).
NEW = "1"
APPROVE, REJECT, REVISE, CANCEL, RAW_JSON, MARKDOWN, LATER = "1", "2", "3", "4", "5", "6", "7"


def create_via_screen(  # type: ignore[no-untyped-def]
    make_ctx, llm, *extra_keys: str, responses: list[str], **overrides: object
):
    """Type a problem into the editor and let the PM run; ``extra_keys`` answer the gate and
    ``overrides`` are passed to the context (``design_approval=True`` turns the design gate on)."""
    llm.responses.extend(responses)
    return make_ctx(PROBLEM, ESC_ENTER, ENTER, NO_FILES, ENTER, *extra_keys, **overrides)


def workflow_of(db: Session) -> Workflow:
    db.expire_all()
    return db.scalars(select(Workflow).order_by(Workflow.created_at.desc())).first()  # type: ignore[return-value]


def approvals(db: Session, workflow: Workflow) -> list[Approval]:
    return list(db.scalars(select(Approval).where(Approval.workflow_id == workflow.workflow_id)))


def run_new(ctx):  # type: ignore[no-untyped-def]
    workflow_id = new_workflow(ctx)
    assert workflow_id is not None
    WorkflowDriver(ctx).drive(workflow_id)
    return workflow_id


# ----- creating --------------------------------------------------------------------------


def test_the_editor_creates_a_workflow_and_the_pm_run_reaches_the_gate(
    make_ctx, llm, db, terminal
) -> None:
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    workflow_id = run_new(ctx)

    workflow = db.get(Workflow, workflow_id)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL
    assert workflow.created_by == ACTOR
    assert "Product decision" in terminal.output
    assert "A missed session is automatically moved" in terminal.output
    assert llm.stream_calls == 1  # the CLI streams; the API path does not
    assert approvals(db, workflow) == []  # "decide later" decided nothing


def test_a_blank_statement_is_refused_inline_and_can_be_edited(make_ctx, llm, db, terminal) -> None:
    llm.responses.append(valid_pm_response())
    # First entry is only spaces (refused), then a real statement; then title, create, decide later.
    ctx = make_ctx("   ", ESC_ENTER, ENTER, PROBLEM, ESC_ENTER, ENTER, NO_FILES, ENTER, LATER)
    run_new(ctx)
    assert "must not be blank" in terminal.output or "at least 1 character" in terminal.output
    assert workflow_of(db).current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_at_file_loads_the_statement_from_a_file(make_ctx, llm, db, terminal, tmp_path) -> None:
    path = tmp_path / "problem.md"
    path.write_text("# Missed sessions\n\n" + PROBLEM, encoding="utf-8")
    llm.responses.append(valid_pm_response())
    ctx = make_ctx(f"@{path}", ESC_ENTER, ENTER, NO_FILES, ENTER, LATER)
    run_new(ctx)
    assert "Loaded" in terminal.output
    workflow = workflow_of(db)
    assert workflow.name == "Missed sessions"
    research = db.scalars(
        select(Artefact).where(
            Artefact.workflow_id == workflow.workflow_id, Artefact.type == ArtefactType.RESEARCH
        )
    ).first()
    assert PROBLEM in research.content["description"]


def test_a_missing_file_is_reported_and_nothing_is_created(make_ctx, db, terminal) -> None:
    before = db.scalars(select(Workflow)).all()
    ctx = make_ctx("@does/not/exist.md", ESC_ENTER, CTRL_C)
    assert new_workflow(ctx) is None
    assert "No such file" in terminal.output
    assert len(db.scalars(select(Workflow)).all()) == len(before)


# ----- the product gate ------------------------------------------------------------------


def test_approve_records_the_actor_and_continues_to_design(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,  # no comment
        responses=[valid_pm_response(), valid_design_response()],
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (approval,) = approvals(db, workflow)
    assert approval.decision == ApprovalDecision.APPROVED
    assert approval.approved_by == ACTOR  # recorded exactly as the API records it
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    assert "Design" in terminal.output and "acceptance criteria cited" in terminal.output


def test_reject_needs_a_confirmation_and_ends_the_workflow(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(
        make_ctx, llm, REJECT, "not for us", ENTER, "y", ENTER, responses=[valid_pm_response()]
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (approval,) = approvals(db, workflow)
    assert (approval.decision, approval.comment) == (ApprovalDecision.REJECTED, "not for us")
    assert workflow.current_state == WorkflowState.PRODUCT_REJECTED
    assert "ended: PRODUCT_REJECTED" in terminal.output  # the final summary


def test_declining_the_reject_confirmation_decides_nothing(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx, llm, REJECT, ENTER, "n", ENTER, LATER, responses=[valid_pm_response()]
    )
    run_new(ctx)
    workflow = workflow_of(db)
    assert approvals(db, workflow) == []
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_cancel_needs_a_confirmation(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx, llm, CANCEL, ENTER, "y", ENTER, responses=[valid_pm_response()]
    )
    run_new(ctx)
    workflow = workflow_of(db)
    (approval,) = approvals(db, workflow)
    assert approval.decision == ApprovalDecision.CANCELLED
    assert workflow.current_state == WorkflowState.CANCELLED


def test_a_revision_without_a_comment_is_refused_then_runs_the_pm_again(
    make_ctx, llm, db, terminal
) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        REVISE,
        ENTER,  # an empty comment: refused
        "drop the notification email",
        ENTER,
        LATER,  # back at the gate with the revised story
        responses=[valid_pm_response(), revised_pm_response()],
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (approval,) = approvals(db, workflow)  # the refused attempt recorded nothing
    assert approval.decision == ApprovalDecision.REVISION_REQUESTED
    assert approval.comment == "drop the notification email"
    assert llm.stream_calls == 2  # the PM ran again, streamed
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL
    assert "No notification email is sent" in terminal.output  # the revised card
    assert "revision 1" in terminal.output
    story = db.scalars(
        select(Artefact).where(
            Artefact.workflow_id == workflow.workflow_id, Artefact.type == ArtefactType.USER_STORY
        )
    ).all()
    assert sorted(a.version for a in story) == [1, 2]  # the old version is kept


def test_raw_json_and_markdown_views_decide_nothing(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(
        make_ctx, llm, RAW_JSON, MARKDOWN, LATER, responses=[valid_pm_response()]
    )
    run_new(ctx)
    assert '"acceptance_criteria"' in terminal.output
    assert "Acceptance criteria" in terminal.output
    assert approvals(db, workflow_of(db)) == []


def test_decide_later_leaves_the_workflow_resumable_from_the_menu(
    make_ctx, llm, db, terminal
) -> None:
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    run_new(ctx)
    workflow = workflow_of(db)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL

    # Later: menu -> Resume -> that workflow -> approve -> design -> quit.
    llm.responses.append(valid_design_response())
    # Workflows ("2") -> newest ("1") -> Continue ("1") -> approve -> design; delivery has no
    # GitLab here, so the error offers details ("n"); "What next?" -> Enter (home) -> quit ("7").
    resumed = make_ctx("2", "1", "1", APPROVE, ENTER, "n", ENTER, ENTER, "7")
    run_main_menu(resumed, show_header=False)
    db.expire_all()
    assert db.get(Workflow, workflow.workflow_id).current_state == (
        WorkflowState.READY_FOR_IMPLEMENTATION
    )


# ----- nothing is decided without a person ------------------------------------------------


@pytest.mark.parametrize("script", ["gate_menu", "reject_confirmation", "revision_comment"])
def test_end_of_input_at_a_prompt_never_decides(make_ctx, llm, db, script) -> None:
    """The keyboard closes at each prompt of the gate: nothing is recorded, nothing is defaulted."""
    llm.responses.append(valid_pm_response())
    keys = {
        "gate_menu": (),
        "reject_confirmation": (REJECT, ENTER),
        "revision_comment": (REVISE,),
    }[script]
    ctx = create_via_screen(make_ctx, llm, *keys, responses=[])
    ctx.prompter._input.close()  # type: ignore[attr-defined]

    with pytest.raises(EOFError):
        run_new(ctx)

    workflow = workflow_of(db)
    assert approvals(db, workflow) == []
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


# ----- Ctrl+C -----------------------------------------------------------------------------


def test_ctrl_c_during_the_pm_run_leaves_the_workflow_resumable(
    make_ctx, llm, db, terminal
) -> None:
    llm.responses.extend([KeyboardInterrupt(), valid_pm_response()])  # the 2nd call never happens
    ctx = make_ctx(PROBLEM, ESC_ENTER, ENTER, NO_FILES, ENTER)
    workflow_id = new_workflow(ctx)
    assert workflow_id is not None
    WorkflowDriver(ctx).drive(workflow_id)  # the stage unwinds as if Ctrl+C had been confirmed

    workflow = db.get(Workflow, workflow_id)
    assert workflow.current_state == WorkflowState.NEW  # the interrupted stage's work was dropped
    assert "Stopped" in terminal.output and "resumes from there" in terminal.output
    assert approvals(db, workflow) == []
    executions = db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == workflow_id)
    ).all()
    assert executions == []  # no half-written run is left behind

    # Resume: the same driver, from the stored state.
    ctx2 = make_ctx(LATER)
    WorkflowDriver(ctx2).drive(workflow_id)
    db.expire_all()
    assert db.get(Workflow, workflow_id).current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL
