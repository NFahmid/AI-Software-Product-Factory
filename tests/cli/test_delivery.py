"""The delivery half through the CLI: confirmation before pushing, the stage cards, the correction
loop, the escalation gate and the Draft MR end screen.

The loop is the real one (``tests/review_loop/support.py``): real database, services, state machine,
CI gate, review and engineering run, with git against a local bare remote. Fake: the coding harness,
the Reviewer's model and the CI sandbox. Nothing here reaches Docker, GitLab or a model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.delivery import DeliveryRunner
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.format import UNICODE_GLYPHS
from gtaf_factory.cli.gates import EscalationOutcome, escalation_gate
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig
from gtaf_factory.orchestrator.graph.build import build_delivery_graph
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.workflows.intervention import InterventionDecision
from tests.cli.conftest import ACTOR
from tests.cli.support import CTRL_C, ENTER
from tests.engineering.run_support import BRANCH, git
from tests.merge_request.support import MockGitLab, make_service, review_world
from tests.review_loop.support import (
    LoopEnv,
    make_loop_env,
    review_changes_required,
    review_changes_required_again,
    review_passed,
)

LIVE = CliOptions(allow_push=True)


class FakeStack:
    """What ``build_delivery_stack`` returns, over the test loop instead of Docker and GitLab."""

    def __init__(self, deps: GraphDeps, repository: RepositoryConfig, engine: Any) -> None:
        self._deps = deps
        self.repository = repository
        self.engine = engine
        self.target_project = "group/demo"
        self.deps = None
        self.options = None

    def graph(self, checkpointer: InMemorySaver, start: str):  # type: ignore[no-untyped-def]
        return build_delivery_graph(self._deps, checkpointer, start=start)  # type: ignore[arg-type]


def loop_factory(loop: LoopEnv, policy, calls: list[str] | None = None):  # type: ignore[no-untyped-def]
    def factory(db: Session, progress: Any = None) -> FakeStack:
        if calls is not None:
            calls.append("built")
        loop.review_service._progress = progress  # the Reviewer streams into the CLI's view
        return FakeStack(loop.deps(), loop.run_env.deps.repository, policy)

    return factory


def state_of(db: Session, workflow_id) -> WorkflowState:  # type: ignore[no-untyped-def]
    db.expire_all()
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    return workflow.current_state


def resolutions(db: Session, workflow_id) -> list[Approval]:  # type: ignore[no-untyped-def]
    return list(
        db.scalars(
            select(Approval).where(
                Approval.workflow_id == workflow_id,
                Approval.approval_type == ApprovalType.INTERVENTION_RESOLUTION,
            )
        )
    )


# ----- before anything is pushed ----------------------------------------------------------


def test_with_push_off_the_one_question_turns_it_on_and_the_delivery_runs(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx("y", ENTER, delivery_factory=loop_factory(loop, policy))  # no --allow-push
    assert ctx.options.allow_push is False

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert "Pushing is off for this session" in shown
    assert "group/demo" in shown and "ai-factory/US-001-" in shown
    assert "Push is on for this session" in shown
    assert ctx.options.allow_push is True  # for the rest of the session
    assert len(loop.harness.calls) == 1
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED


def test_declining_with_push_off_changes_nothing_and_keeps_push_off(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    built: list[str] = []
    ctx = make_ctx("n", ENTER, delivery_factory=loop_factory(loop, policy, built))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert ctx.options.allow_push is False
    assert state_of(db, loop.workflow_id) is WorkflowState.READY_FOR_IMPLEMENTATION
    assert loop.harness.calls == [] and "Not started" in terminal.output


def test_enter_alone_is_a_no(tmp_path: Path, db: Session, make_ctx, policy) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx(ENTER, delivery_factory=loop_factory(loop, policy))
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert ctx.options.allow_push is False and loop.harness.calls == []


def test_end_of_input_never_turns_push_on(tmp_path: Path, db: Session, make_ctx, policy) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx(delivery_factory=loop_factory(loop, policy))  # the keyboard is closed
    with pytest.raises(EOFError):
        WorkflowDriver(ctx).drive(loop.workflow_id)
    assert ctx.options.allow_push is False and loop.harness.calls == []


def test_a_local_fixture_session_never_offers_to_push(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    built: list[str] = []
    ctx = make_ctx(
        options=CliOptions(local_fixture=True), delivery_factory=loop_factory(loop, policy, built)
    )
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert "local fixture" in terminal.output and built == [] and loop.harness.calls == []
    assert state_of(db, loop.workflow_id) is WorkflowState.READY_FOR_IMPLEMENTATION


# ----- the Settings menu -----------------------------------------------------------------


def test_settings_can_turn_push_on_after_a_confirmation_and_off_again(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.info import settings_menu

    # turn push on (a confirmation answered with Enter), the screen redraws showing it, then Back
    # (the default row, so Enter)
    ctx = make_ctx("1", "y", ENTER, ENTER)
    settings_menu(ctx)
    assert ctx.options.allow_push is True
    assert "Push mode" in terminal.output and "live push" in terminal.output

    off = make_ctx("1", ENTER, options=CliOptions(allow_push=True))
    settings_menu(off)
    assert off.options.allow_push is False


def test_settings_push_stays_off_without_a_yes(make_ctx) -> None:
    from gtaf_factory.cli.screens.info import settings_menu

    declined = make_ctx("1", "n", ENTER, ENTER)
    settings_menu(declined)
    assert declined.options.allow_push is False
    closed = make_ctx("1")  # the keyboard closes at the confirmation
    with pytest.raises(EOFError):
        settings_menu(closed)
    assert closed.options.allow_push is False


def test_settings_offer_no_push_switch_for_a_local_fixture(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.info import settings_menu

    ctx = make_ctx(ENTER, options=CliOptions(local_fixture=True))  # only "Back" to press
    settings_menu(ctx)
    assert ctx.options.allow_push is False


def test_the_push_is_confirmed_with_project_branch_and_base_and_declining_changes_nothing(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx("n", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert "This will push to the real remote" in shown
    assert (
        "group/demo" in shown and "ai-factory/US-001-" in shown and "Draft merge request" in shown
    )
    assert "Not started. The workflow is unchanged." in shown
    assert state_of(db, loop.workflow_id) is WorkflowState.READY_FOR_IMPLEMENTATION
    assert loop.harness.calls == []


def test_a_taken_branch_runs_the_whole_loop_on_the_workflows_own_branch(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    git(loop.run_env.bare, "branch", BRANCH, "main")
    untouched = git(loop.run_env.bare, "rev-parse", BRANCH)
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert len(loop.harness.calls) == 2  # iteration 1 and the correction, on the same branch
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED
    assert git(loop.run_env.bare, "rev-parse", BRANCH) == untouched


def test_a_refused_run_says_why_instead_of_only_asking_to_resume(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    """Regression: a refused pre-flight changes no state, so the session printed "Stopped at
    READY_FOR_IMPLEMENTATION; resume" for ever, and the reason existed only in the audit log."""
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    own = f"{BRANCH}-{str(loop.workflow_id)[:8]}"
    git(loop.run_env.bare, "branch", BRANCH, "main")
    git(loop.run_env.bare, "branch", own, "main")
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = " ".join(terminal.output.split())
    assert "Engineering did not start" in shown and "already exists on the remote" in shown
    assert "resume the workflow to go on" not in shown
    assert loop.harness.calls == []
    assert state_of(db, loop.workflow_id) is WorkflowState.READY_FOR_IMPLEMENTATION


def test_end_of_input_at_the_push_question_never_pushes(
    tmp_path: Path, db: Session, make_ctx, policy
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx(options=LIVE, delivery_factory=loop_factory(loop, policy), eof=True)

    with pytest.raises(EOFError):
        WorkflowDriver(ctx).drive(loop.workflow_id)
    assert loop.harness.calls == []


# ----- the loop ---------------------------------------------------------------------------


def test_a_correction_shows_each_stage_and_goes_back_to_engineering(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    loop.llm.stream_chunk_size = 50
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert len(loop.harness.calls) == 2  # iteration 1 and the correction
    assert shown.count("Engineering SUCCEEDED") == 2
    assert "CI passed" in shown and "lint" in shown and "test" in shown
    assert "Review changes_required" in shown and "Blocking issues" in shown and "B1" in shown
    assert "Non-blocking issues" in shown
    allowed = policy.review_loop().max_engineering_iterations  # what the card tells the person
    assert f"back to Engineering for iteration 2 of {allowed} allowed" in shown
    assert "Review passed" in shown
    assert loop.llm.stream_calls == 2  # the Reviewer was streamed
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED  # this loop has no MR


def test_ctrl_c_during_engineering_stops_cleanly_and_the_run_is_recorded_as_interrupted(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])

    def interrupted(workspace: Path) -> None:
        raise KeyboardInterrupt

    loop.harness._act = interrupted
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert "Stopped." in terminal.output and "resumes from there" in terminal.output
    state = state_of(db, loop.workflow_id)
    assert state in (WorkflowState.FAILED, WorkflowState.ENGINEERING_RUNNING)


# ----- showing a stage on request ---------------------------------------------------------


def test_failing_ci_output_is_offered_not_dumped(make_ctx, terminal) -> None:
    from gtaf_factory.cli.stages import failing_checks
    from gtaf_factory.cli.ui.delivery_view import DeliveryView
    from gtaf_factory.cli.ui.stream import StreamView
    from gtaf_factory.cli.ui.tracker import PipelineTracker

    ci: dict[str, Any] = {
        "status": "failed",
        "checks": [
            {"name": "lint", "status": "passed", "stdout": {"text": "ok"}, "stderr": {"text": ""}},
            {
                "name": "test",
                "status": "failed",
                "stdout": {"text": "\n".join(f"line {i}" for i in range(100))},
                "stderr": {"text": "AssertionError: boom"},
            },
        ],
    }
    assert [name for name, _ in failing_checks(ci)] == ["test"]

    ctx = make_ctx("1", ENTER, "2", ENTER)  # show the output of "test", then Continue
    stream = StreamView(ctx.console, ctx.glyphs)
    view = DeliveryView(ctx.console, ctx.glyphs, PipelineTracker(ctx.glyphs), stream)
    DeliveryRunner(ctx, WorkflowDriver(ctx))._offer_failure_output(ci, view)

    shown = terminal.output
    assert "AssertionError: boom" in shown and "line 99" in shown
    assert "line 0" not in shown and "earlier lines not shown" in shown  # only the tail


# ----- the escalation gate ----------------------------------------------------------------


def escalated(tmp_path: Path, db: Session) -> LoopEnv:
    """A workflow handed to a human: the Reviewer never passes and the limit is one run."""
    loop = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_changes_required(), review_changes_required_again(2)],
        max_engineering_iterations=1,
    )
    final = loop.run_graph()
    assert final["engineering_outcome"] == "escalated"
    assert loop.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    return loop


def test_the_escalation_report_is_shown_with_the_human_only_options(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = escalated(tmp_path, db)
    ctx = make_ctx("4")  # decide later
    assert escalation_gate(ctx, loop.workflow_id) is EscalationOutcome.LATER

    shown = terminal.output
    assert (
        "Human intervention required" in shown and "the correction loop reached its limit" in shown
    )
    assert "Iterations" in shown and "Unresolved blocking issues" in shown
    assert resolutions(db, loop.workflow_id) == []


def test_granting_iterations_records_the_human_and_reopens_the_loop(
    tmp_path: Path, db: Session, make_ctx
) -> None:
    loop = escalated(tmp_path, db)
    ctx = make_ctx("1", "5", ENTER, ENTER, "more time", ENTER)  # 5 is refused; Enter = 2
    assert escalation_gate(ctx, loop.workflow_id) is EscalationOutcome.GRANTED

    (approval,) = resolutions(db, loop.workflow_id)
    assert approval.approved_by == ACTOR and approval.decision == ApprovalDecision.APPROVED
    assert approval.comment == "more time"
    assert state_of(db, loop.workflow_id) is WorkflowState.CHANGES_REQUIRED
    assert loop.workflow.granted_iterations == 2


def test_cancel_and_mark_failed_need_a_confirmation(tmp_path: Path, db: Session, make_ctx) -> None:
    loop = escalated(tmp_path, db)
    declined = make_ctx("2", ENTER, "n", ENTER, "4")  # cancel, no comment, decline, decide later
    assert escalation_gate(declined, loop.workflow_id) is EscalationOutcome.LATER
    assert resolutions(db, loop.workflow_id) == []

    ctx = make_ctx("3", ENTER, "y", ENTER)  # mark failed
    assert escalation_gate(ctx, loop.workflow_id) is EscalationOutcome.MARKED_FAILED
    (approval,) = resolutions(db, loop.workflow_id)
    assert approval.decision == ApprovalDecision.REJECTED and approval.approved_by == ACTOR
    assert state_of(db, loop.workflow_id) is WorkflowState.FAILED


def test_cancel_resolves_the_intervention(tmp_path: Path, db: Session, make_ctx) -> None:
    loop = escalated(tmp_path, db)
    ctx = make_ctx("2", ENTER, "y", ENTER)
    assert escalation_gate(ctx, loop.workflow_id) is EscalationOutcome.CANCELLED
    assert state_of(db, loop.workflow_id) is WorkflowState.CANCELLED


@pytest.mark.parametrize("keys", [(), ("1",), ("2", ENTER), ("3", ENTER)])
def test_end_of_input_at_any_escalation_prompt_resolves_nothing(
    tmp_path: Path, db: Session, make_ctx, keys: tuple[str, ...]
) -> None:
    loop = escalated(tmp_path, db)
    ctx = make_ctx(*keys, eof=True)
    with pytest.raises(EOFError):
        escalation_gate(ctx, loop.workflow_id)
    assert resolutions(db, loop.workflow_id) == []
    assert state_of(db, loop.workflow_id) is WorkflowState.HUMAN_INTERVENTION_REQUIRED


def test_ctrl_c_at_the_escalation_menu_decides_nothing(
    tmp_path: Path, db: Session, make_ctx
) -> None:
    loop = escalated(tmp_path, db)
    ctx = make_ctx(CTRL_C)
    assert escalation_gate(ctx, loop.workflow_id) is EscalationOutcome.LATER
    assert resolutions(db, loop.workflow_id) == []


def test_the_service_refuses_a_non_human_even_if_the_cli_were_misused(
    tmp_path: Path, db: Session
) -> None:
    from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError
    from gtaf_factory.orchestrator.workflows.service import WorkflowService

    loop = escalated(tmp_path, db)
    with pytest.raises(InterventionNotAllowedError):
        WorkflowService(db).resolve_intervention(
            loop.workflow_id, decision=InterventionDecision.CANCEL, resolved_by="orchestrator"
        )


# ----- the Draft MR end screen ------------------------------------------------------------


def mr_stack(db: Session, policy, gitlab: MockGitLab) -> tuple[Any, FakeStack, Workflow]:
    world = review_world(db)
    service, _ = make_service(db, gitlab)
    deps = GraphDeps(None, None, None, None, merge_request_service=service)  # type: ignore[arg-type]
    stack = FakeStack(deps, RepositoryConfig(name="owner/demo", base_branch="main"), policy)
    return world, stack, world.workflow


def test_a_draft_mr_ends_at_awaiting_human_review_with_a_link_and_no_merge_capability(
    db: Session, make_ctx, policy, terminal
) -> None:
    world, stack, workflow = mr_stack(db, policy, MockGitLab())
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=lambda db, progress=None: stack)

    WorkflowDriver(ctx).drive(workflow.workflow_id)

    shown = terminal.output
    assert state_of(db, workflow.workflow_id) is WorkflowState.AWAITING_HUMAN_REVIEW
    assert "Draft merge request created" in shown
    assert "merge_requests/7" in shown and "ai-factory/US-001-1" in shown
    assert "AWAITING_HUMAN_REVIEW" in shown
    assert "Final review happens in GitLab" in shown and "never merges" in shown
    assert "ended: AWAITING_HUMAN_REVIEW" in shown  # the cost summary closes the run


def test_a_failed_mr_keeps_the_review_and_says_it_can_be_retried(
    db: Session, make_ctx, policy, terminal
) -> None:
    from gtaf_factory.integrations.gitlab import NetworkError

    gitlab = MockGitLab()
    gitlab.fail["create"] = [NetworkError("down")]
    world, stack, workflow = mr_stack(db, policy, gitlab)
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=lambda db, progress=None: stack)

    WorkflowDriver(ctx).drive(workflow.workflow_id)

    assert state_of(db, workflow.workflow_id) is WorkflowState.REVIEW_PASSED
    assert "the Draft MR could not be created" in terminal.output
    assert "can be retried" in terminal.output


# ----- resuming a failed run that asked for a human ---------------------------------------


def test_the_override_gate_needs_a_yes_and_a_reason_and_records_who(make_ctx) -> None:
    from gtaf_factory.cli.gates import resume_override_gate

    ctx = make_ctx("y", ENTER, "the cache files are junk", ENTER)  # an empty reason is refused
    override = resume_override_gate(ctx, "the failure needs a human")
    assert override is not None
    assert (override.by, override.reason) == (ACTOR, "the cache files are junk")

    assert resume_override_gate(make_ctx(ENTER), "x") is None  # Enter is a no
    assert resume_override_gate(make_ctx("n", ENTER), "x") is None
    assert resume_override_gate(make_ctx("y", ENTER, CTRL_C), "x") is None  # backed out
    with pytest.raises(EOFError):
        resume_override_gate(make_ctx("y", ENTER), "x")  # the keyboard closes at the reason


def failed_after_an_engineering_run(tmp_path: Path, db: Session):  # type: ignore[no-untyped-def]
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    loop.engineering.run(loop.workflow_id)  # leaves an engineering checkpoint
    loop.workflow.current_state = WorkflowState.FAILED
    db.flush()
    db.commit()  # the test session drops what is not committed, as a real one does on close
    return loop


def test_a_refused_resume_is_overridden_only_with_the_humans_reason(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    loop = failed_after_an_engineering_run(tmp_path, db)
    calls: list[Any] = []

    class Result:
        status = "FAILED"
        iteration = 1

    def fake_resume(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        calls.append(override)
        if override is None:
            raise ResumeRefusedError("escalated", "the failure needs a human (HUMAN_INTERVENTION)")
        return Result()

    monkeypatch.setattr(delivery, "resume_engineering", fake_resume)
    # The person is asked before the push question: the failure needs a human (the real check).
    ctx = make_ctx(
        "y", ENTER, "caches were the cause", ENTER, "y", ENTER,
        options=LIVE, delivery_factory=loop_factory(loop, policy),
    )  # fmt: skip

    WorkflowDriver(ctx).drive(loop.workflow_id)

    (override,) = calls  # the one resume already carries the decision
    assert (override.by, override.reason) == (ACTOR, "caches were the cause")
    assert "cannot be resumed on its own" in terminal.output
    assert "The resumed run failed" in terminal.output
    shown = " ".join(terminal.output.split())
    assert shown.index("cannot be resumed on its own") < shown.index("This will push")


def test_declining_the_override_resumes_nothing(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    loop = failed_after_an_engineering_run(tmp_path, db)
    calls: list[Any] = []

    def refuse(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        calls.append(override)
        raise ResumeRefusedError("escalated", "needs a human")

    monkeypatch.setattr(delivery, "resume_engineering", refuse)
    ctx = make_ctx("n", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert calls == [] and "Not resumed" in terminal.output  # declined before the push question
    assert "This will push" not in terminal.output


def test_other_refusals_are_not_overridable(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    loop = failed_after_an_engineering_run(tmp_path, db)

    def refuse(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        raise ResumeRefusedError("max_resumes", "already resumed 2 time(s)", hints=("Do this.",))

    # The pre-flight passed; the run was refused after it (another terminal used the last resume).
    monkeypatch.setattr(delivery, "check_resumable", lambda *a, **k: None)
    monkeypatch.setattr(delivery, "resume_engineering", refuse)
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy))
    WorkflowDriver(ctx).drive(loop.workflow_id)  # asks nothing more: the keyboard is closed
    out = " ".join(terminal.output.split())
    assert "Cannot resume workflow" in out and "Next: " in out and "Do this." in out
    assert "Resume refused (" not in out


def test_the_agents_final_message_is_shown_with_the_run(
    tmp_path: Path, db: Session, make_ctx
) -> None:
    """A run that changed nothing, or only tests, is explained by what the agent itself said."""
    import json

    from gtaf_factory.cli.stages import agent_final_message
    from gtaf_factory.cli.ui.stage_cards import render_engineering
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    events = [
        {"type": "text", "part": {"text": "first thoughts"}},
        {"type": "tool_use", "part": {"tool": "read"}},
        {"type": "text", "part": {"text": "README.md already existed; no changes are needed."}},
    ]
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.CODE_EXECUTION_RESULT,
        content={
            "run_id": "eng-test",
            "logs": {"harness_stdout": "\n".join(map(json.dumps, events))},
        },
        produced_by="engineer",
    )

    said = agent_final_message(db, loop.workflow_id, "eng-test")
    assert said == "README.md already existed; no changes are needed."
    assert agent_final_message(db, loop.workflow_id, "another-run") is None
    assert agent_final_message(db, loop.workflow_id, None) is None

    ctx = make_ctx()
    run = {"run_id": "eng-test", "iteration": 2, "status": "FAILED", "failed_phase": "harness"}
    with ctx.console.capture() as capture:
        ctx.console.print(render_engineering(run, ctx.glyphs, said))
    assert "Agent said" in capture.get() and "already existed" in capture.get()


# ----- a run recorded as running that a person knows is dead ------------------------------------


def test_a_run_recorded_as_running_is_resumed_on_the_persons_word_that_it_is_dead(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    """Docker stopped under a running engineering step, the database connection was lost and the
    process ended. The workflow is still ENGINEERING_RUNNING and the run is young, so resume waits
    an hour by itself; the person can say it is dead, with their name and why."""
    import gtaf_factory.cli.delivery as delivery
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    loop = failed_after_an_engineering_run(tmp_path, db)
    calls: list[tuple[Any, bool]] = []

    class Result:
        status = "FAILED"
        iteration = 1

    def fake_resume(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        calls.append((override, assume_dead))
        if not assume_dead:
            raise ResumeRefusedError("run_in_progress", "its run does not look dead")
        return Result()

    monkeypatch.setattr(delivery, "check_resumable", lambda *a, **k: None)  # judged at resume time
    monkeypatch.setattr(delivery, "resume_engineering", fake_resume)
    ctx = make_ctx(
        "y", ENTER, "y", ENTER, "docker stopped under it", ENTER,
        options=LIVE, delivery_factory=loop_factory(loop, policy),
    )  # fmt: skip

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert calls[0] == (None, False)  # first the plain resume, refused
    override, dead = calls[1]
    assert dead is True and (override.by, override.reason) == (ACTOR, "docker stopped under it")
    shown = " ".join(terminal.output.split())  # the console wraps long lines
    assert "recorded as still running" in shown
    assert "two runs would work on one workflow" in shown


def test_declining_to_call_the_run_dead_resumes_nothing(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    loop = failed_after_an_engineering_run(tmp_path, db)
    calls: list[bool] = []

    def refuse(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        calls.append(assume_dead)
        raise ResumeRefusedError("run_in_progress", "its run does not look dead")

    monkeypatch.setattr(delivery, "check_resumable", lambda *a, **k: None)  # judged at resume time
    monkeypatch.setattr(delivery, "resume_engineering", refuse)
    ctx = make_ctx(
        "y", ENTER, "n", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy)
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert calls == [False] and "Not resumed" in terminal.output  # asked once, never forced


# ----- a workflow that cannot be resumed is refused before anything is asked --------------------


def limit_budget(**kwargs: Any):  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.engineer.resume import ResumeBudget

    fields: dict[str, Any] = {
        "iteration": 1,
        "resumed": 3,
        "policy_limit": 3,
        "granted": 0,
        "hard_cap": 3,
        "last_failure": "ENVIRONMENT.BASELINE_TESTS_FAILED",
        "failed_step": "baseline",
    }
    return ResumeBudget(**{**fields, **kwargs})


def limit_refusal(budget):  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError, resume_hints

    return ResumeRefusedError(
        "max_resumes",
        f"the resume limit is reached ({budget.resumed} of {budget.limit} used)",
        hints=resume_hints("max_resumes", budget),
        budget=budget,
    )


def test_a_workflow_at_its_resume_limit_is_refused_before_the_push_question(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery

    loop = failed_after_an_engineering_run(tmp_path, db)
    built: list[str] = []

    def refuse(db, workflow_id, *, policy, override=None):  # type: ignore[no-untyped-def]
        raise limit_refusal(limit_budget())  # at the hard cap: nothing a person can raise

    monkeypatch.setattr(delivery, "check_resumable", refuse)
    ctx = make_ctx(options=LIVE, delivery_factory=loop_factory(loop, policy, built))

    WorkflowDriver(ctx).drive(loop.workflow_id)

    out = " ".join(terminal.output.split())
    assert "Cannot resume workflow" in out and "(3 of 3 used)" in out
    assert "Last failure: ENVIRONMENT.BASELINE_TESTS_FAILED at step 'baseline'" in out
    assert "Next:" in out and "cannot be raised any further" in out
    assert "Nothing was pushed." in out
    assert "This will push" not in out and "Push and open a Draft MR?" not in out
    assert built == []  # no stack, no clone, no remote: nothing was prepared
    assert state_of(db, loop.workflow_id) is WorkflowState.FAILED
    assert UNICODE_GLYPHS.failed in out  # the phase bar marks the failed stage


def test_the_limit_can_be_raised_for_this_workflow_with_a_name_and_a_reason(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery

    loop = failed_after_an_engineering_run(tmp_path, db)
    granted: list[dict[str, Any]] = []
    resumed: list[Any] = []
    allowed = {"yes": False}

    def check(db, workflow_id, *, policy, override=None):  # type: ignore[no-untyped-def]
        if not allowed["yes"]:
            raise limit_refusal(limit_budget(hard_cap=10))
        return limit_budget(hard_cap=10, granted=2)

    def grant(db, workflow_id, **kwargs):  # type: ignore[no-untyped-def]
        granted.append(kwargs)
        allowed["yes"] = True
        return limit_budget(hard_cap=10, granted=2)

    class Result:
        status = "FAILED"
        iteration = 1

    def fake_resume(workflow_id, *, deps, options, override=None, assume_dead=False):  # type: ignore[no-untyped-def]
        resumed.append(override)
        return Result()

    monkeypatch.setattr(delivery, "check_resumable", check)
    monkeypatch.setattr(delivery, "grant_resumes", grant)
    monkeypatch.setattr(delivery, "resume_engineering", fake_resume)
    ctx = make_ctx(
        "y", ENTER, "2", ENTER, "the sandbox image was fixed", ENTER, "y", ENTER,
        options=LIVE, delivery_factory=loop_factory(loop, policy),
    )  # fmt: skip

    WorkflowDriver(ctx).drive(loop.workflow_id)

    (call,) = granted
    assert (call["additional"], call["by"], call["reason"]) == (
        2,
        ACTOR,
        "the sandbox image was fixed",
    )
    assert resumed == [None]  # the run went on, after the person had decided
    out = " ".join(terminal.output.split())
    assert "You can allow up to 7 more for this workflow only" in out
    assert out.index("You can allow up to 7 more") < out.index("This will push")


def test_declining_to_raise_the_limit_resumes_nothing(
    tmp_path: Path, db: Session, make_ctx, policy, terminal, monkeypatch
) -> None:
    import gtaf_factory.cli.delivery as delivery

    loop = failed_after_an_engineering_run(tmp_path, db)
    called: list[str] = []

    def refuse(db, workflow_id, *, policy, override=None):  # type: ignore[no-untyped-def]
        raise limit_refusal(limit_budget(hard_cap=10))

    def never(*args, **kwargs):  # type: ignore[no-untyped-def]
        called.append("resume or grant")

    monkeypatch.setattr(delivery, "check_resumable", refuse)
    monkeypatch.setattr(delivery, "grant_resumes", never)
    monkeypatch.setattr(delivery, "resume_engineering", never)
    ctx = make_ctx(
        "n", ENTER, options=LIVE, delivery_factory=loop_factory(loop, policy)
    )  # fmt: skip

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert called == []
    assert "Next:" in " ".join(terminal.output.split())
