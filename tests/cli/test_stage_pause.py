"""A stage that pauses on a temporary failure: the CLI explains it and offers Retry now.

A model provider that does not answer (or GitLab that cannot be reached) used to end the workflow
in FAILED. Now the stage pauses where it is (``gtaf_factory.orchestrator.transient``) and the CLI
shows the paused card with Retry now (the default) and Leave it paused. Real screens and prompter
on piped keys; the language model is the only fake.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.llm.exceptions import LLMTimeoutError
from gtaf_factory.orchestrator.transient import paused_stage, record_pause
from tests.cli.support import DOWN, ENTER
from tests.cli.test_flows import LATER, create_via_screen, run_new
from tests.test_graph_api_integration import valid_pm_response

# policies/retry_policy.yaml: a timeout is tried twice before the PM stage gives up on the call.
TIMEOUT_ATTEMPTS = 2
RETRY_NOW, LEAVE_PAUSED = ENTER, DOWN + ENTER


def test_a_model_outage_pauses_the_pm_run_and_retry_now_finishes_it(
    make_ctx, llm, db: Session, terminal
) -> None:
    outage = [LLMTimeoutError("the provider timed out")] * TIMEOUT_ATTEMPTS
    ctx = create_via_screen(make_ctx, llm, RETRY_NOW, LATER, responses=outage)
    llm.responses.append(valid_pm_response())

    workflow_id = run_new(ctx)

    db.expire_all()
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL
    out = terminal.output
    assert "Why this workflow paused" in out
    assert "The workflow paused in Product manager (stories)" in out
    assert "Trying Product manager (stories) again." in out
    assert "marked FAILED" not in out
    assert paused_stage(db, workflow_id) is None  # the pause is over


def test_leaving_it_paused_keeps_the_workflow_resumable(
    make_ctx, llm, db: Session, terminal
) -> None:
    outage = [LLMTimeoutError("the provider timed out")] * TIMEOUT_ATTEMPTS
    ctx = create_via_screen(make_ctx, llm, LEAVE_PAUSED, responses=outage)

    workflow_id = run_new(ctx)

    db.expire_all()
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None and workflow.current_state is WorkflowState.PM_RUNNING
    assert "paused in Product manager (stories) on a temporary problem" in terminal.output
    pause = paused_stage(db, workflow_id)
    assert pause is not None and pause["stage"] == "pm" and pause["failure_category"] == "TIMEOUT"

    # Resume later: the same stage runs again from PM_RUNNING and reaches the product gate.
    llm.responses.append(valid_pm_response())
    WorkflowDriver(make_ctx(LATER)).drive(workflow_id)
    db.expire_all()
    assert db.get(Workflow, workflow_id).current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL


def paused_review(db: Session) -> Workflow:
    workflow = Workflow(
        name="review paused", created_by="t", current_state=WorkflowState.REVIEW_RUNNING
    )
    db.add(workflow)
    db.flush()
    record_pause(
        db,
        workflow,
        stage="review",
        category="DIFF_UNAVAILABLE",
        message="the diff could not be retrieved: TRANSIENT: git clone failed (exit 128)",
        actor_id="review_step",
        reason="TRANSIENT",
        attempts=4,
        diagnostics={"returncode": 128, "stderr": "fatal: early EOF"},
    )
    db.flush()
    return workflow


def test_a_paused_review_offers_retry_now(make_ctx, db: Session, terminal) -> None:
    workflow = paused_review(db)
    driver = WorkflowDriver(make_ctx(RETRY_NOW))

    assert driver.offer_retry_after_pause(workflow.workflow_id) is True

    out = terminal.output
    assert "The workflow paused in Review" in out and "early EOF" in out
    assert "Trying Review again." in out


def test_a_paused_review_can_be_left_for_later(make_ctx, db: Session, terminal) -> None:
    workflow = paused_review(db)
    driver = WorkflowDriver(make_ctx(LEAVE_PAUSED))

    assert driver.offer_retry_after_pause(workflow.workflow_id) is False
    assert "paused in Review on a temporary problem" in terminal.output


def test_nothing_is_offered_when_nothing_is_paused(make_ctx, db: Session, terminal) -> None:
    workflow = Workflow(name="fine", created_by="t", current_state=WorkflowState.REVIEW_RUNNING)
    db.add(workflow)
    db.flush()

    assert WorkflowDriver(make_ctx()).offer_retry_after_pause(workflow.workflow_id) is False
    assert terminal.output == ""


# ----- resuming a FAILED workflow at the stage that failed ------------------------------------


def test_a_failed_pm_run_is_offered_a_resume_at_pm(make_ctx, llm, db: Session, terminal) -> None:
    from gtaf_factory.database.config import Settings

    attempts = Settings().pm_max_validation_retries + 1
    ctx = create_via_screen(make_ctx, llm, "n", responses=["{ not json"] * attempts)
    workflow_id = run_new(ctx)
    db.expire_all()
    assert db.get(Workflow, workflow_id).current_state is WorkflowState.FAILED

    llm.responses.append(valid_pm_response())
    WorkflowDriver(make_ctx(ENTER, LATER)).drive(workflow_id)  # Resume PM, then decide later

    db.expire_all()
    assert db.get(Workflow, workflow_id).current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL
    out = terminal.output
    assert "The workflow failed in Product manager (stories)" in out
    assert "Resuming Product manager (stories)." in out


def test_a_failed_review_is_offered_a_resume_at_the_review(make_ctx, db: Session) -> None:
    from gtaf_factory.cli.delivery import DeliveryRunner
    from gtaf_factory.cli.format import UNICODE_GLYPHS
    from gtaf_factory.cli.ui.tracker import PipelineTracker
    from gtaf_factory.orchestrator.review import DiffFailureReason
    from tests.orchestrator.test_stage_resume import failed_review

    world, _ = failed_review(db, DiffFailureReason.PERMISSION_DENIED)
    ctx = make_ctx(ENTER)
    runner = DeliveryRunner(ctx, WorkflowDriver(ctx))

    choice = runner._offer_stage_resume(  # noqa: SLF001 - the question itself is under test
        db, world.workflow_id, PipelineTracker(UNICODE_GLYPHS)
    )

    assert choice is not None and choice.stage == "review" and not choice.declined
