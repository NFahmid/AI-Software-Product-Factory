"""The correction loop with a limit, end to end with fakes only (no Docker, no network, no model).

Real: the database, the artefact store, the state machine and its guards, the CI step, the review
step, the escalation service, the engineering run (real git against a local bare remote) and the
workflow service. Fake: the coding harness, the Reviewer model, the CI sandbox
(``tests/review_loop/support.py``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.intervention import InterventionDecision
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from gtaf_factory.schemas.escalation_report import EscalationReportArtefact
from tests.escalation.support import HUMAN
from tests.review.support import dumps, findings, issue, not_met
from tests.review_loop.support import (
    LoopEnv,
    SequencedHarness,
    attempt_files,
    fixed_files,
    make_loop_env,
    review_changes_required_again,
)

HIR = WorkflowState.HUMAN_INTERVENTION_REQUIRED
CR = WorkflowState.CHANGES_REQUIRED


def never_passing_env(tmp_path: Path, db: Session, **kwargs) -> LoopEnv:  # type: ignore[no-untyped-def]
    """A Reviewer that always asks for changes, and a harness that always has something to push."""
    return make_loop_env(
        tmp_path,
        db,
        review_answers=[review_changes_required_again(n) for n in range(1, 9)],
        harness=SequencedHarness([attempt_files(n) for n in range(1, 8)]),
        **kwargs,
    )


def runs(env: LoopEnv):  # type: ignore[no-untyped-def]
    return sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.content["iteration"])


def latest_report(env: LoopEnv) -> EscalationReportArtefact:
    (lineage,) = env.artefacts(ArtefactType.ESCALATION_REPORT)[:1]
    latest = ArtefactService(env.db).get_latest_version(lineage.artefact_id)
    return EscalationReportArtefact.model_validate(latest.content)


# ----- the exit criterion ---------------------------------------------------------------------


def test_a_reviewer_that_never_passes_stops_after_exactly_three_runs_and_a_grant_buys_one_more(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db)

    final = env.run_graph()

    # three engineering runs, never a fourth; the workflow now waits for a human
    assert env.workflow.current_state is HIR
    assert final["engineering_outcome"] == "escalated"
    assert [r.content["iteration"] for r in runs(env)] == [1, 2, 3]
    assert len(env.harness.calls) == 3 and len(env.llm.calls) == 3
    assert env.workflow.iteration_count == 3
    first = latest_report(env)
    assert first.reason == "iteration_limit_reached" and len(first.iterations) == 3

    # a human grants exactly one more
    service = WorkflowService(env.db)
    result = service.resolve_intervention(
        env.workflow_id,
        decision=InterventionDecision.GRANT_ADDITIONAL_ITERATIONS,
        resolved_by=HUMAN,
        additional_iterations=1,
        comment="one more try, the last finding looks fixable",
    )
    assert result.granted == 1
    assert env.workflow.current_state is CR and env.workflow.granted_iterations == 1
    assert env.workflow.iteration_count == 3  # a grant is not a send-back, and nothing reset it

    env.run_graph(start="engineering")

    # exactly one more run, then it escalates again, this time with a report of all four
    assert env.workflow.current_state is HIR
    assert [r.content["iteration"] for r in runs(env)] == [1, 2, 3, 4]
    assert len(env.harness.calls) == 4 and len(env.llm.calls) == 4
    assert env.workflow.iteration_count == 4
    second = latest_report(env)
    assert (second.granted_iterations, second.allowed_iterations) == (1, 4)
    assert [i.iteration for i in second.iterations] == [1, 2, 3, 4]
    versions = ArtefactService(db).get_history(
        env.artefacts(ArtefactType.ESCALATION_REPORT)[0].artefact_id
    )
    assert [v.version for v in versions] == [1, 2]  # one lineage, a new version per escalation
    assert len(env.events(AuditEventType.ESCALATION_ENTERED)) == 2


def test_the_transition_log_of_a_limited_loop_is_what_the_docs_say(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()

    transitions = env.transitions()
    assert transitions[-3:] == [
        ("CI_RUNNING", "REVIEW_RUNNING"),
        ("REVIEW_RUNNING", "CHANGES_REQUIRED"),
        ("CHANGES_REQUIRED", "HUMAN_INTERVENTION_REQUIRED"),
    ]
    assert ("CHANGES_REQUIRED", "ENGINEERING_RUNNING") in transitions
    assert transitions.count(("CHANGES_REQUIRED", "ENGINEERING_RUNNING")) == 2  # runs 2 and 3


# ----- both ways into CHANGES_REQUIRED count -------------------------------------------------


def test_a_ci_send_back_and_two_review_send_backs_use_up_three_runs(
    tmp_path: Path, db: Session
) -> None:
    from gtaf_factory.sandbox.models import SandboxStatus
    from tests.validation_engine.support import FakeSandbox, sandbox_result

    sandbox = FakeSandbox(
        {
            "pytest -q": sandbox_result(
                SandboxStatus.FAILED, exit_code=1, stderr="FAIL test_app.py::test_x - boom"
            )
        }
    )

    def second(repo: Path) -> dict[str, str]:
        sandbox.outcomes.clear()  # the correction fixes what CI complained about
        return {"app.py": fixed_files(repo)["app.py"] + "\n# fixed after CI\n"}

    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_changes_required_again(n) for n in (2, 3, 4)],
        harness=SequencedHarness([fixed_files, second, attempt_files(3), attempt_files(4)]),
        ci_sandbox=sandbox,
    )

    env.run_graph()

    assert env.workflow.current_state is HIR
    assert [r.content["iteration"] for r in runs(env)] == [1, 2, 3]  # not a fourth
    assert env.workflow.iteration_count == 3  # one CI send-back + two review send-backs
    report = latest_report(env)
    first, *_ = report.iterations
    assert first.review_id is None and first.ci_outcome != "passed"  # CI stopped it: no review
    assert all(i.review_decision == "changes_required" for i in report.iterations[1:])


# ----- the Reviewer asks for a human ----------------------------------------------------------


def test_the_reviewers_failed_decision_escalates_at_once_whatever_the_count(
    tmp_path: Path, db: Session
) -> None:
    answer = findings(
        "failed",
        criteria_results=[not_met(1), not_met(2), not_met(3)],
        blocking_issues=[issue("B1", description="The change is unrelated to the story.")],
    )
    env = make_loop_env(tmp_path, db, review_answers=[dumps(answer)])

    final = env.run_graph()

    assert env.workflow.current_state is HIR
    assert final["review_outcome"] == "escalated"
    assert env.workflow.iteration_count == 0  # no limit involved
    assert len(runs(env)) == 1
    report = latest_report(env)
    assert report.reason == "reviewer_requested_intervention"
    assert [i.review_decision for i in report.iterations] == ["failed"]
    assert [u.id for u in report.unresolved_blocking_issues] == ["B1"]
    (entered,) = env.events(AuditEventType.ESCALATION_ENTERED)
    assert (entered.event_metadata or {})["category"] == "reviewer_requested_intervention"
    assert not env.events(AuditEventType.LOOP_LIMIT_REACHED)  # the limit had nothing to do with it


# ----- the report ----------------------------------------------------------------------------


def test_the_report_is_valid_compact_and_matches_what_was_stored(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()

    report = latest_report(env)
    stored_runs = runs(env)
    ci = {c.version: c for c in env.history(ArtefactType.CI_RESULT)}
    reviews = {r.version: r for r in env.history(ArtefactType.REVIEW_REPORT)}

    assert (
        report.reason == "iteration_limit_reached"
        and report.outcome == "human_intervention_required"
    )
    assert (report.max_engineering_iterations, report.granted_iterations) == (3, 0)
    assert (report.allowed_iterations, report.iteration_count, report.current_iteration) == (
        3,
        3,
        3,
    )
    assert report.branch == stored_runs[0].content["branch"]
    assert report.engineering_run_ids == [str(r.artefact_id) for r in stored_runs]
    for entry, run in zip(report.iterations, stored_runs, strict=True):
        assert entry.engineering_run_id == str(run.artefact_id)
        assert entry.commit_sha == run.content["commit_sha"]
        assert entry.engineering_run_status == "SUCCEEDED"
        ci_result = ci[entry.ci_result_version]  # type: ignore[index]
        assert str(ci_result.artefact_id) == entry.ci_result_id
        assert ci_result.content["iteration"] == entry.iteration
        review = reviews[entry.review_version]  # type: ignore[index]
        assert str(review.artefact_id) == entry.review_id
        assert entry.review_decision == review.content["decision"] == "changes_required"
        assert [b.id for b in entry.blocking_issues] == [
            b["id"] for b in review.content["blocking_issues"]
        ]
        assert all(len(b.summary) <= 200 for b in entry.blocking_issues)
    # what is still unresolved comes from the latest review's structured fields, nothing else
    latest_review = reviews[3].content
    assert [u.id for u in report.unresolved_blocking_issues] == [
        b["id"] for b in latest_review["blocking_issues"]
    ]
    assert (
        report.unresolved_blocking_issues[0].description
        == (latest_review["blocking_issues"][0]["description"])
    )
    # the workflow's cumulative spend is the sum of what each iteration cost
    assert report.totals.executions == 6  # three engineering runs and three reviews
    assert report.totals.estimated_cost_usd == pytest.approx(
        sum(i.estimated_cost_usd or 0 for i in report.iterations)
    )
    # compact: ids and short strings (no diffs, no logs, no raw model output)
    assert len(str(report.model_dump(mode="json"))) < 12_000
    assert "SECRET-REASONING" not in str(report.model_dump(mode="json"))


def test_the_report_is_reachable_in_the_traceability_walk(tmp_path: Path, db: Session) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    artefacts = ArtefactService(db)
    (lineage,) = env.artefacts(ArtefactType.ESCALATION_REPORT)[:1]
    report = artefacts.get_latest_version(lineage.artefact_id)
    last_review = max(env.history(ArtefactType.REVIEW_REPORT), key=lambda a: a.version)
    last_run = runs(env)[-1]

    assert report.parent_ids == [str(last_review.artefact_id), str(last_run.artefact_id)]

    seen: set[str] = set()
    frontier = [report]
    while frontier:  # walk the parents up to the story
        node = frontier.pop()
        for parent in artefacts.get_parents(node.artefact_id):
            if str(parent.artefact_id) not in seen:
                seen.add(str(parent.artefact_id))
                frontier.append(parent)
    story = env.artefacts(ArtefactType.USER_STORY)[0]
    design = env.artefacts(ArtefactType.DESIGN)[0]
    assert {str(last_review.artefact_id), str(last_run.artefact_id)} <= seen
    assert {str(story.artefact_id), str(design.artefact_id)} <= seen
    # and the other direction: from the last run the report is a descendant
    assert report.artefact_id in {
        a.artefact_id for a in artefacts.get_children(last_run.artefact_id)
    }


def test_nothing_of_an_earlier_iteration_is_lost_or_unlinked(tmp_path: Path, db: Session) -> None:
    """FR-12: every run, CI result and review of every iteration is still stored and linked."""
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    artefacts = ArtefactService(db)

    stored_runs = runs(env)
    assert len(stored_runs) == 3
    assert len({r.content["commit_sha"] for r in stored_runs}) == 3  # one commit per run
    ci = env.history(ArtefactType.CI_RESULT)
    reviews = env.history(ArtefactType.REVIEW_REPORT)
    assert [c.content["iteration"] for c in ci] == [1, 2, 3]
    assert [r.content["iteration"] for r in reviews] == [1, 2, 3]
    for run, ci_result, review in zip(stored_runs, ci, reviews, strict=True):
        assert ci_result.content["source_engineering_run_id"] == str(run.artefact_id)
        assert review.content["source_engineering_run_id"] == str(run.artefact_id)
        # every iteration's run still names the story and design it was built from
        assert {
            str(env.artefacts(ArtefactType.USER_STORY)[0].artefact_id),
            str(env.artefacts(ArtefactType.DESIGN)[0].artefact_id),
        } <= {str(p.artefact_id) for p in artefacts.get_parents(run.artefact_id)}
        assert run.content["branch"] and run.content["commit_sha"]  # the diff reference


# ----- audit: a limit is not a failure --------------------------------------------------------


def test_the_audit_trail_tells_an_escalation_from_a_failure(tmp_path: Path, db: Session) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()

    (limit,) = env.events(AuditEventType.LOOP_LIMIT_REACHED, "iteration_limit_reached")
    meta = limit.event_metadata or {}
    assert (meta["iteration_count"], meta["allowed_iterations"]) == (3, 3)
    (entered,) = env.events(AuditEventType.ESCALATION_ENTERED)
    entered_meta = entered.event_metadata or {}
    report = env.artefacts(ArtefactType.ESCALATION_REPORT)[0]
    assert entered_meta["category"] == "iteration_limit_reached"
    assert entered_meta["escalation_report_id"] == str(report.artefact_id)
    assert (entered_meta["from_state"], entered_meta["to_state"]) == (
        "CHANGES_REQUIRED",
        "HUMAN_INTERVENTION_REQUIRED",
    )
    assert not env.events(AuditEventType.FAILURE)  # nothing failed
    # the transition event carries the category and report too
    last = [
        e
        for e in env.events(AuditEventType.STATE_TRANSITIONED)
        if (e.event_metadata or {}).get("to_state") == "HUMAN_INTERVENTION_REQUIRED"
    ][-1]
    assert (last.event_metadata or {})["escalation_category"] == "iteration_limit_reached"


def test_on_exhaustion_failed_ends_in_failed_but_is_still_told_apart_from_a_crash(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db, on_exhaustion="failed")

    final = env.run_graph()

    assert env.workflow.current_state is WorkflowState.FAILED
    assert final["engineering_outcome"] == "exhausted"
    assert len(runs(env)) == 3
    assert latest_report(env).outcome == "failed"  # the report is still stored for the human
    assert env.events(AuditEventType.LOOP_LIMIT_REACHED)
    assert env.events(AuditEventType.FAILURE, "loop_limit_failed")
    assert not env.events(AuditEventType.ESCALATION_ENTERED)


# ----- nobody gets round the limit ------------------------------------------------------------


def test_a_node_that_bypasses_the_step_still_cannot_start_a_fourth_run(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    env.workflow.current_state = CR  # forced back, as a buggy caller or a bad restore might
    db.flush()

    result = run_engineering(
        env.workflow_id, 4, deps=env.run_env.deps, options=EngineeringRunOptions()
    )

    assert not result.succeeded
    assert len(env.harness.calls) == 3  # the harness was never started a fourth time
    assert not [
        r for r in runs(env) if r.content["iteration"] == 4 and r.content["status"] == "SUCCEEDED"
    ]
    assert env.workflow.iteration_count == 3


def test_the_generic_resume_and_cancel_do_not_leave_the_escalated_state(
    tmp_path: Path, db: Session
) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    service = WorkflowService(db)

    with pytest.raises(InvalidWorkflowOperationError, match="resolve-intervention"):
        service.resume_workflow(env.workflow_id, policy=env.run_env.deps.policy)
    with pytest.raises(InvalidWorkflowOperationError, match="resolve-intervention"):
        service.cancel_workflow(env.workflow_id, cancelled_by=HUMAN)

    assert env.workflow.current_state is HIR


# ----- a human's decision ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decision", "state", "approval_decision"),
    [
        (InterventionDecision.CANCEL, WorkflowState.CANCELLED, ApprovalDecision.CANCELLED),
        (InterventionDecision.MARK_FAILED, WorkflowState.FAILED, ApprovalDecision.REJECTED),
        (InterventionDecision.GRANT_ADDITIONAL_ITERATIONS, CR, ApprovalDecision.APPROVED),
    ],
)
def test_each_decision_is_applied_and_recorded_with_who_when_and_why(
    tmp_path: Path,
    db: Session,
    decision: InterventionDecision,
    state: WorkflowState,
    approval_decision: ApprovalDecision,
) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    grant = decision is InterventionDecision.GRANT_ADDITIONAL_ITERATIONS

    result = WorkflowService(db).resolve_intervention(
        env.workflow_id,
        decision=decision,
        resolved_by=HUMAN,
        comment="because I said so",
        additional_iterations=2 if grant else None,
    )

    assert env.workflow.current_state is state
    approval = db.get(Approval, result.approval.approval_id)
    assert approval is not None
    assert approval.approval_type is ApprovalType.INTERVENTION_RESOLUTION
    assert approval.decision is approval_decision
    assert approval.approved_by == HUMAN and approval.comment == "because I said so"
    assert approval.timestamp is not None
    (resolved,) = env.events(AuditEventType.INTERVENTION_RESOLVED)
    assert resolved.actor_type is AuditActorType.HUMAN and resolved.actor_id == HUMAN
    meta = resolved.event_metadata or {}
    assert meta["decision"] == decision.value
    assert (
        meta["approval_id"] == str(approval.approval_id) and meta["comment"] == "because I said so"
    )
    granted_events = env.events(AuditEventType.ITERATIONS_GRANTED)
    assert len(granted_events) == (1 if grant else 0)
    if grant:
        assert (granted_events[0].event_metadata or {})["granted"] == 2
        assert env.workflow.granted_iterations == 2 and env.workflow.iteration_count == 3
    else:
        assert env.workflow.granted_iterations == 0


def test_the_grant_ceiling_and_a_malformed_grant_are_refused_without_a_trace(
    tmp_path: Path, db: Session
) -> None:
    from gtaf_factory.orchestrator.workflows.intervention import InvalidInterventionError

    env = never_passing_env(tmp_path, db)
    env.run_graph()
    service = WorkflowService(db)
    approvals_before = db.query(Approval).filter_by(workflow_id=env.workflow_id).count()

    for bad in (0, -1, 3, 100):  # the ceiling of the shipped policy is 2
        with pytest.raises(InvalidInterventionError):
            service.resolve_intervention(
                env.workflow_id,
                decision=InterventionDecision.GRANT_ADDITIONAL_ITERATIONS,
                resolved_by=HUMAN,
                additional_iterations=bad,
            )
    with pytest.raises(InvalidInterventionError):  # iterations belong to a grant only
        service.resolve_intervention(
            env.workflow_id,
            decision=InterventionDecision.CANCEL,
            resolved_by=HUMAN,
            additional_iterations=1,
        )

    assert env.workflow.current_state is HIR and env.workflow.granted_iterations == 0
    assert db.query(Approval).filter_by(workflow_id=env.workflow_id).count() == approvals_before


def test_a_grant_defaults_to_two_iterations(tmp_path: Path, db: Session) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()

    result = WorkflowService(db).resolve_intervention(
        env.workflow_id,
        decision=InterventionDecision.GRANT_ADDITIONAL_ITERATIONS,
        resolved_by=HUMAN,
    )

    assert result.granted == 2 and env.workflow.granted_iterations == 2


@pytest.mark.parametrize(
    ("resolved_by", "actor_type"),
    [
        ("orchestrator", "human"),
        ("reviewer", "human"),
        ("agent:engineer", "human"),
        ("system", "human"),
        ("   ", "human"),
        (HUMAN, "agent"),
        (HUMAN, "system"),
    ],
)
def test_neither_an_agent_nor_the_orchestrator_can_resolve_an_intervention(
    tmp_path: Path, db: Session, resolved_by: str, actor_type: str
) -> None:
    from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError

    env = never_passing_env(tmp_path, db)
    env.run_graph()

    with pytest.raises(InterventionNotAllowedError):
        WorkflowService(db).resolve_intervention(
            env.workflow_id,
            decision=InterventionDecision.CANCEL,
            resolved_by=resolved_by,
            actor_type=actor_type,
        )

    assert env.workflow.current_state is HIR
    assert not env.events(AuditEventType.INTERVENTION_RESOLVED)


def test_a_workflow_that_is_not_waiting_cannot_be_resolved(tmp_path: Path, db: Session) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[])

    with pytest.raises(InvalidWorkflowOperationError, match="not HUMAN_INTERVENTION_REQUIRED"):
        WorkflowService(db).resolve_intervention(
            env.workflow_id, decision=InterventionDecision.CANCEL, resolved_by=HUMAN
        )


def test_a_resolution_cannot_be_used_twice(tmp_path: Path, db: Session) -> None:
    env = never_passing_env(tmp_path, db)
    env.run_graph()
    service = WorkflowService(db)
    first = service.resolve_intervention(
        env.workflow_id,
        decision=InterventionDecision.GRANT_ADDITIONAL_ITERATIONS,
        resolved_by=HUMAN,
        additional_iterations=1,
    )
    env.run_graph(start="engineering")  # escalated again
    assert env.workflow.current_state is HIR

    from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
    from tests.escalation.support import machine

    with pytest.raises(InvalidWorkflowTransitionError, match="already used"):
        machine(db).transition(
            db, env.workflow, CR, resolution_approval_id=first.approval.approval_id
        )
    assert env.workflow.current_state is HIR


def test_a_grant_the_state_machine_refuses_leaves_nothing_behind(db: Session) -> None:
    from tests.escalation.support import make_workflow

    # a count far beyond any allowance (a corrupted row): even a granted 2 does not cover it
    workflow = make_workflow(db, HIR, iteration_count=10)

    with pytest.raises(InvalidWorkflowOperationError, match="no further engineering run"):
        WorkflowService(db).resolve_intervention(
            workflow.workflow_id,
            decision=InterventionDecision.GRANT_ADDITIONAL_ITERATIONS,
            resolved_by=HUMAN,
            additional_iterations=2,
        )

    db.refresh(workflow)
    assert workflow.current_state is HIR and workflow.granted_iterations == 0
    assert db.query(Approval).filter_by(workflow_id=workflow.workflow_id).count() == 0
