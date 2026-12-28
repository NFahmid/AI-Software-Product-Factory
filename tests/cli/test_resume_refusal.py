"""A refused resume explains itself: the card, the failed stage in the phase bar, the resume
count in the lists, and the limit gate that raises the limit for one workflow."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime

from gtaf_factory.cli.format import UNICODE_GLYPHS
from gtaf_factory.cli.queries import WorkflowRow
from gtaf_factory.cli.ui.resume_refusal import render_resume_refusal
from gtaf_factory.cli.ui.tables import render_trace, render_workflows, resumes_cell
from gtaf_factory.cli.ui.theme import make_console
from gtaf_factory.cli.ui.tracker import DONE, FAILED, PENDING, PipelineTracker
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.engineer.resume import ResumeBudget, ResumeRefusedError, resume_hints
from gtaf_factory.orchestrator.traceability.graph import FullChain

G = UNICODE_GLYPHS
WORKFLOW = uuid.UUID("751b9804-0000-0000-0000-000000000000")


def budget(**kwargs: object) -> ResumeBudget:
    fields: dict[str, object] = {
        "iteration": 1,
        "resumed": 3,
        "policy_limit": 3,
        "granted": 0,
        "hard_cap": 10,
        "last_failure": "ENVIRONMENT.BASELINE_TESTS_FAILED",
        "failed_step": "baseline",
        "failure_message": "the baseline test command exited with 127 (command not found)",
    }
    return ResumeBudget(**{**fields, **kwargs})  # type: ignore[arg-type]


def text_of(renderable: object, width: int = 110) -> str:
    out = io.StringIO()
    make_console(file=out, width=width).print(renderable)
    return " ".join(out.getvalue().split())  # wrapped lines read as one


def limit_refusal(b: ResumeBudget) -> ResumeRefusedError:
    return ResumeRefusedError(
        "max_resumes",
        f"the resume limit is reached ({b.resumed} of {b.limit} used)",
        hints=resume_hints("max_resumes", b),
        budget=b,
    )


# ----- the card ---------------------------------------------------------------------------------


def test_the_card_names_the_workflow_the_cause_and_what_to_do_next() -> None:
    out = text_of(render_resume_refusal(WORKFLOW, limit_refusal(budget()), G))

    assert "Cannot resume workflow 751b9804: the resume limit is reached (3 of 3 used)." in out
    assert "Last failure: ENVIRONMENT.BASELINE_TESTS_FAILED at step 'baseline'" in out
    assert "exited with 127" in out
    assert "Next:" in out
    assert "this workflow only" in out and "engineering.max_resumes" in out
    assert "The workflow is unchanged. Nothing was pushed." in out
    assert "iteration" not in out.lower()  # an internal word a user cannot place


def test_a_refusal_without_a_budget_still_gets_its_next_step() -> None:
    error = ResumeRefusedError(
        "not_failed", "only a FAILED workflow can be resumed", hints=resume_hints("not_failed")
    )

    out = text_of(render_resume_refusal(WORKFLOW, error, G))

    assert "Cannot resume workflow 751b9804" in out and "Next:" in out and "Last failure" not in out


def test_a_long_failure_message_is_cut_to_one_short_line() -> None:
    out = text_of(
        render_resume_refusal(WORKFLOW, limit_refusal(budget(failure_message="x " * 500)), G)
    )

    assert "…" in out and out.count("Last failure") == 1


# ----- the phase bar ----------------------------------------------------------------------------


def test_a_failed_workflow_marks_the_stage_it_failed_at() -> None:
    tracker = PipelineTracker(G)

    tracker.sync(WorkflowState.FAILED, failed_stage="engineering")

    assert [tracker.status(k) for k in ("pm", "approval", "design")] == [DONE] * 3
    assert tracker.status("engineering") == FAILED
    assert [tracker.status(k) for k in ("ci", "review", "mr")] == [PENDING] * 3
    assert G.failed in text_of(tracker.render())


def test_a_failed_workflow_with_no_known_stage_is_left_as_it_was() -> None:
    tracker = PipelineTracker(G)

    tracker.sync(WorkflowState.FAILED)

    assert all(tracker.status(k) == PENDING for k in ("pm", "engineering", "mr"))


def test_the_failed_stage_is_cleared_when_the_resume_starts() -> None:
    tracker = PipelineTracker(G)
    tracker.sync(WorkflowState.FAILED, failed_stage="engineering")

    tracker.sync(WorkflowState.ENGINEERING_RUNNING)

    assert tracker.running() == "engineering"


# ----- the lists --------------------------------------------------------------------------------


def row(state: WorkflowState, resumes: ResumeBudget | None) -> WorkflowRow:
    return WorkflowRow(
        workflow_id=uuid.uuid4(),
        state=state,
        title="t",
        snippet="a story",
        updated_at=datetime.now(UTC),
        spend=None,
        resumes=resumes,
    )


def test_the_workflow_list_shows_resumes_used_and_that_the_limit_is_reached() -> None:
    rows = [
        row(WorkflowState.FAILED, budget(resumed=3)),
        row(WorkflowState.FAILED, budget(resumed=1)),
        row(WorkflowState.CI_RUNNING, None),
    ]

    out = text_of(render_workflows(rows, datetime.now(UTC), G), width=140)

    assert "Resumes" in out and "3/3 limit reached" in out and "1/3" in out


def test_the_list_has_no_resumes_column_when_nothing_failed() -> None:
    out = text_of(render_workflows([row(WorkflowState.CI_RUNNING, None)], datetime.now(UTC), G))

    assert "Resumes" not in out


def test_the_resume_cell_counts_the_limit_with_grants() -> None:
    assert resumes_cell(None).plain == ""
    assert resumes_cell(budget(resumed=3, granted=2)).plain == "3/5"
    assert resumes_cell(budget(resumed=5, granted=2)).plain == "5/5 limit reached"


def chain() -> FullChain:
    return FullChain(
        workflow_id=WORKFLOW,
        research=[],
        opportunities=[],
        epics=[],
        stories=[],
        designs=[],
        iterations=[],
        merge_requests=[],
        other=[],
        ordered=[],
    )


def test_the_trace_says_how_many_resumes_were_used() -> None:
    reached = text_of(render_trace(chain(), G, resumes=budget(resumed=3)))
    left = text_of(render_trace(chain(), G, resumes=budget(resumed=1)))
    none = text_of(render_trace(chain(), G, resumes=budget(resumed=0)))

    assert "Engineering resumes: 3 of 3 used; the limit is reached." in reached
    assert "Engineering resumes: 1 of 3 used; 2 left." in left
    assert "Engineering resumes" not in none
