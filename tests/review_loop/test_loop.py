"""The correction loop end to end, with fakes only (no Docker, no network, no model).

    fake harness (with a deliberate defect) -> real engineering run -> pushed -> CI -> review
    -> changes_required -> the correction run gets the review's findings -> the fake harness fixes
    the defect -> pushed on top -> CI again -> review again -> passed -> REVIEW_PASSED.

See ``tests/review_loop/support.py`` for what is real and what is fake.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.artefacts.hashing import calculate_content_hash
from tests.engineering.run_support import BRANCH, git, heads
from tests.review_loop.support import (
    DEFECT,
    FIX,
    NON_BLOCKING,
    SequencedHarness,
    attempt_files,
    make_loop_env,
    review_changes_required,
    review_changes_required_again,
    review_passed,
)

ENTRY = ("READY_FOR_IMPLEMENTATION", "ENGINEERING_RUNNING")


def loop_transitions(env) -> list[tuple[str, str]]:
    found = env.transitions()
    return found[found.index(ENTRY) :]


# ----- the exit criterion -----------------------------------------------------------------------


def test_defect_review_correction_ci_review_passed(tmp_path: Path, db: Session) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])

    final = env.run_graph()

    # ... it ends in REVIEW_PASSED, having gone round once
    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert final["review_outcome"] == "passed" and final["review_decision"] == "passed"
    # no step was skipped, CI after the correction included: every hop is in the table, in order
    assert loop_transitions(env) == [
        ("READY_FOR_IMPLEMENTATION", "ENGINEERING_RUNNING"),
        ("ENGINEERING_RUNNING", "CI_RUNNING"),
        ("CI_RUNNING", "REVIEW_RUNNING"),
        ("REVIEW_RUNNING", "CHANGES_REQUIRED"),
        ("CHANGES_REQUIRED", "ENGINEERING_RUNNING"),
        ("ENGINEERING_RUNNING", "CI_RUNNING"),
        ("CI_RUNNING", "REVIEW_RUNNING"),
        ("REVIEW_RUNNING", "REVIEW_PASSED"),
    ]
    assert len(env.harness.calls) == 2 and len(env.llm.calls) == 2
    assert len(env.ci_sandbox.commands) == 4  # lint + test, twice: the correction was checked

    # the artefact chain, one entry per iteration, nothing overwritten
    runs = sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.content["iteration"])
    assert [r.content["iteration"] for r in runs] == [1, 2]
    assert [r.content["status"] for r in runs] == ["SUCCEEDED", "SUCCEEDED"]
    ci = env.history(ArtefactType.CI_RESULT)
    assert [(c.version, c.content["iteration"]) for c in ci] == [(1, 1), (2, 2)]
    assert [c.content["source_engineering_run_id"] for c in ci] == [
        str(r.artefact_id) for r in runs
    ]
    reviews = env.history(ArtefactType.REVIEW_REPORT)
    assert [(r.version, r.content["iteration"]) for r in reviews] == [(1, 1), (2, 2)]
    assert [r.content["decision"] for r in reviews] == ["changes_required", "passed"]
    assert [r.content["review_id"] for r in reviews] == ["REV-001", "REV-002"]
    story, design = env.run_env.seeded.story, env.run_env.seeded.design
    for review, run, ci_row in zip(reviews, runs, ci, strict=True):
        assert review.parent_ids == [
            str(story.artefact_id),
            str(design.artefact_id),
            str(run.artefact_id),
            str(ci_row.artefact_id),
        ]
        assert review.content["source_engineering_run_id"] == str(run.artefact_id)
        assert review.content["source_ci_result_id"] == str(ci_row.artefact_id)
        assert review.content["source_ci_result_version"] == ci_row.version
    # iteration 1's records are exactly what they were (their stored hash still matches)
    for stored in (*runs, *ci, *reviews):
        assert stored.content_hash == calculate_content_hash(stored.content)
    assert reviews[0].content["blocking_issues"][0]["description"] == DEFECT
    # the correction run is linked to the review that asked for it, and the first run is not
    assert str(reviews[0].artefact_id) in (runs[1].parent_ids or [])
    assert str(reviews[0].artefact_id) not in (runs[0].parent_ids or [])
    tasks = env.artefacts(ArtefactType.ENGINEERING_TASK)
    assert len(tasks) == 2  # one recorded task per iteration, none replaced
    # iteration_count counts the corrections started
    assert env.workflow.iteration_count == 1


def test_the_correction_run_receives_the_reviews_structured_findings(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])

    env.run_graph()

    first_task, _ = env.harness.calls[0]
    task, _ = env.harness.calls[1]
    assert first_task.previous_review_feedback == []  # iteration 1: nothing to correct yet
    feedback = task.previous_review_feedback
    assert len(feedback) == 2
    assert feedback[0].startswith("[criterion] AC2 (acceptance criterion 2) is not met:")
    assert feedback[1].startswith("[blocking] B1 app.py:12: ")
    assert DEFECT in feedback[1] and f"Fix: {FIX}" in feedback[1]
    # the decision and iteration are in the instructions; non-blocking findings and the
    # Reviewer's own reasoning are not
    assert "Review REV-001, iteration 1: decision changes_required." in task.instructions
    assert "## 5. Review feedback to address" in task.instructions
    sent = task.instructions + "\n".join(feedback)
    assert NON_BLOCKING not in sent
    assert "SECRET-REASONING-OF-THE-REVIEWER" not in sent
    assert task.iteration == 2


def test_the_reviewer_checks_the_previous_issues_on_iteration_two(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])

    env.run_graph()

    system_1, user_1 = (m.content for m in env.llm.calls[0])
    system_2, user_2 = (m.content for m in env.llm.calls[1])
    assert "## 6." not in user_1  # nothing to verify on the first review
    assert "## 6. Blocking issues of the previous review" in user_2
    assert "- B1: " in user_2 and "AC2: reschedule() accepts a date before today" in user_2
    assert "(status: unknown)" in user_2 and "REV-001" in user_2
    assert '<untrusted_data kind="previous_issues"' in user_2
    assert "PREV <id>" in system_2  # v3 asks for a verdict on each previous issue
    # the reviewer sees the cumulative diff: the fix is only in the second one
    assert "must not be before today" not in user_1
    assert "must not be before today" in user_2
    # the correction was reviewed by the same prompt version, and it is recorded
    reviews = env.history(ArtefactType.REVIEW_REPORT)
    assert {r.prompt_version for r in reviews} == {"reviewer-v11"}


def test_the_second_run_continues_the_same_branch_on_top_of_the_first(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    bare = env.run_env.bare
    base_before = heads(bare)["main"]

    env.run_graph()

    remote = heads(bare)
    runs = sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.content["iteration"])
    first, second = (r.content["commit_sha"] for r in runs)
    assert set(remote) == {"main", BRANCH}  # no other branch was ever made
    assert remote["main"] == base_before  # the base branch never moved
    assert remote[BRANCH] == second and first != second
    assert runs[0].content["branch"] == runs[1].content["branch"] == BRANCH
    # history only grew: the first commit is an ancestor of the second, which sits right on it
    git(bare, "merge-base", "--is-ancestor", first, second)
    assert git(bare, "rev-parse", f"{second}^") == first
    assert git(bare, "rev-list", "--count", f"{base_before}..{second}") == "2"


# ----- the iteration limit ---------------------------------------------------------


def test_a_reviewer_that_never_passes_escalates_at_the_limit(tmp_path: Path, db: Session) -> None:
    from gtaf_factory.orchestrator.state_machine.intervention import base_iteration_limit

    limit = (
        base_iteration_limit()
    )  # policies/retry_policy.yaml: review_loop.max_engineering_iterations
    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_changes_required_again(n) for n in range(1, limit + 3)],
        harness=SequencedHarness([attempt_files(n) for n in range(1, limit + 1)]),
        max_engineering_iterations=limit,
    )

    final = env.run_graph()

    assert env.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    assert final["engineering_outcome"] == "escalated"
    assert final["engineering_iteration"] == limit + 1  # the one that was refused
    assert len(env.artefacts(ArtefactType.ENGINEERING_RUN)) == limit  # the next never started
    assert len(env.harness.calls) == limit and len(env.llm.calls) == limit
    assert [r.content["decision"] for r in env.history(ArtefactType.REVIEW_REPORT)] == [
        "changes_required"
    ] * limit
    assert env.workflow.iteration_count == limit  # a send-back per run: the last used the limit up
    assert loop_transitions(env)[-2:] == [
        ("REVIEW_RUNNING", "CHANGES_REQUIRED"),
        ("CHANGES_REQUIRED", "HUMAN_INTERVENTION_REQUIRED"),
    ]
    assert not env.events(AuditEventType.FAILURE)  # an escalation is not a failure


def test_the_limit_is_configurable_and_counts_the_first_attempt(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_changes_required_again(n) for n in (1, 2, 3)],
        harness=SequencedHarness([attempt_files(1), attempt_files(2)]),
        max_engineering_iterations=2,
    )

    env.run_graph()

    assert env.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    assert len(env.harness.calls) == 2 and len(env.llm.calls) == 2


def test_the_limit_has_one_source_the_retry_policy(tmp_path: Path, db: Session) -> None:
    from gtaf_factory.orchestrator.state_machine.intervention import base_iteration_limit

    assert base_iteration_limit() == 5  # policies/retry_policy.yaml: review_loop (the hard cap)
    env = make_loop_env(tmp_path, db, review_answers=[], max_engineering_iterations=None)
    assert env.run_env.deps.policy.review_loop().max_engineering_iterations == 5


# ----- branch safety ------------------------------------------------------------------------------


def test_a_correction_never_targets_a_protected_branch_or_rewrites_history(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    env.run_graph()

    pushes = [
        e.event_metadata
        for e in env.events(AuditEventType.TOOL_INVOCATION, "push")
        if e.event_metadata
    ]
    assert [p["branch"] for p in pushes] == [BRANCH, BRANCH]
    assert all(p["branch"].startswith("ai-factory/") and p["branch"] != "main" for p in pushes)
    # the integration's own audit trail: only branch pushes of the feature branch, no force
    gitlab_calls = env.run_env.calls
    assert not [c for c in gitlab_calls if "merge_request" in c or "delete" in c or "force" in c]
    assert gitlab_calls.count("gitlab.push_branch") == 2
    # the correction reused the branch (no second creation): its audit event says so
    names = [
        (e.event_metadata or {}).get("event") for e in env.events(AuditEventType.BRANCH_CREATED)
    ]
    assert names == ["branch_created", "branch_reused"]


def test_the_reviewers_path_uses_only_read_operations_on_gitlab(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    env.run_graph()

    allowed = {
        "gitlab.verify_repository",
        "gitlab.get_remote_ref_sha",
        "gitlab.clone_repository",
        "gitlab.checkout_base_branch",
        "gitlab.create_feature_branch",
        "gitlab.get_diff",
    }
    assert env.diff_calls and set(env.diff_calls) <= allowed
    assert not [c for c in env.diff_calls if "push" in c or "commit" in c or "merge" in c]


# ----- the other way into CHANGES_REQUIRED: a correctable CI failure ------------------------------


def test_a_ci_failure_sends_the_change_back_without_a_review_and_then_it_is_reviewed(
    tmp_path: Path, db: Session
) -> None:
    from gtaf_factory.sandbox.models import SandboxStatus
    from tests.review_loop.support import fixed_files
    from tests.validation_engine.support import FakeSandbox, sandbox_result

    sandbox = FakeSandbox(
        {
            "pytest -q": sandbox_result(
                SandboxStatus.FAILED, exit_code=1, stderr="FAIL test_app.py::test_x - boom"
            )
        }
    )

    def first_attempt(repo: Path) -> dict[str, str]:
        return fixed_files(repo)

    def second_attempt(repo: Path) -> dict[str, str]:
        sandbox.outcomes.clear()  # the correction fixes what CI complained about
        out = fixed_files(repo)
        return {"app.py": out["app.py"] + "\n# fixed after CI\n"}

    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_passed()],
        harness=SequencedHarness([first_attempt, second_attempt]),
        ci_sandbox=sandbox,
    )

    env.run_graph()

    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert loop_transitions(env) == [
        ("READY_FOR_IMPLEMENTATION", "ENGINEERING_RUNNING"),
        ("ENGINEERING_RUNNING", "CI_RUNNING"),
        ("CI_RUNNING", "CHANGES_REQUIRED"),  # CI sent it back: no review of iteration 1 exists
        ("CHANGES_REQUIRED", "ENGINEERING_RUNNING"),
        ("ENGINEERING_RUNNING", "CI_RUNNING"),
        ("CI_RUNNING", "REVIEW_RUNNING"),
        ("REVIEW_RUNNING", "REVIEW_PASSED"),
    ]
    assert len(env.llm.calls) == 1  # only the corrected code was ever reviewed
    feedback = env.harness.calls[1][0].previous_review_feedback
    assert len(feedback) == 1 and feedback[0].startswith("[ci_check] test [TEST_FAILURE]")
    assert "## 6." not in str(env.llm.calls[0][1].content)  # there was no review to verify against
    reviews = env.history(ArtefactType.REVIEW_REPORT)
    assert [(r.version, r.content["iteration"]) for r in reviews] == [(1, 2)]
    assert env.workflow.iteration_count == 1
