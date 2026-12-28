"""The pure gate rules, the merge/approve/ready guard, and the structural proof that the Draft
merge request code has no way to merge, approve or un-draft anything."""

from __future__ import annotations

import pytest

from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.merge_request import (
    DraftMergeRequestService,
    ForbiddenMergeRequestAction,
    MergeRequestGuard,
    MrFailureCategory,
)
from gtaf_factory.orchestrator.merge_request.exceptions import MergeRequestError
from gtaf_factory.orchestrator.merge_request.gate import (
    BranchGateFacts,
    LocalGateFacts,
    branch_name_problem,
    evaluate_local_gate,
    raise_if_failed,
)
from gtaf_factory.policy_engine import PolicyViolationError
from tests.escalation.support import make_workflow
from tests.policy_support import make_engine

C = MrFailureCategory


def local(**changes) -> LocalGateFacts:
    base = dict(
        workflow_state=WorkflowState.REVIEW_PASSED,
        ci_passed=True,
        ci_reason="passed",
        review_decision="passed",
        review_covers_current_run=True,
        branch_name_problem=None,
    )
    base.update(changes)
    return LocalGateFacts(**base)


def categories(failures) -> list[MrFailureCategory]:
    return [f.category for f in failures]


# ----- the local gate -----------------------------------------------------------------------------


def test_everything_in_order_passes():
    assert evaluate_local_gate(local()) == []


def test_all_failures_are_collected_in_a_fixed_order():
    failures = evaluate_local_gate(
        local(
            workflow_state=WorkflowState.CHANGES_REQUIRED,
            ci_passed=False,
            review_decision="failed",
            branch_name_problem="x",
        )
    )

    assert categories(failures) == [
        C.INVALID_WORKFLOW_STATE,
        C.CI_GATE_NOT_PASSED,
        C.REVIEW_NOT_PASSED,
        C.INVALID_BRANCH_NAME,
    ]


# ----- the branch gate ---------------------------------------------------------------------------


def branch(**changes) -> BranchGateFacts:
    base = dict(
        source_exists=True, head_sha="a" * 40, expected_commit_sha="a" * 40, commits_ahead=1
    )
    base.update(changes)
    return BranchGateFacts(**base)


def test_the_branch_name_must_be_the_factorys_story_branch():
    for name, ok in [
        ("ai-factory/US-001-reschedule", True),
        ("main", False),
        ("feature/US-001-x", False),
        ("ai-factory/US-002-x", False),  # another story's branch
        ("", False),
    ]:
        problem = branch_name_problem(name, "US-001", make_engine())

        assert (problem is None) is ok


def test_raise_if_failed_raises_the_first_category_with_all_reasons():
    failures = evaluate_local_gate(local(ci_passed=False, review_decision=None))

    with pytest.raises(MergeRequestError) as exc:
        raise_if_failed(failures, stage="gate")

    assert exc.value.category is C.CI_GATE_NOT_PASSED
    assert len(exc.value.details["reasons"]) == 2
    raise_if_failed([], stage="gate")  # nothing to raise


# ----- retry classification ----------------------------------------------------------------------


def test_only_transient_categories_are_retryable():
    retryable = {c for c in MrFailureCategory if MergeRequestError(c, "x").retryable}

    assert retryable == {C.RATE_LIMITED, C.TIMEOUT, C.NETWORK_ERROR}


# ----- the guard ---------------------------------------------------------------------------------


@pytest.mark.parametrize("action", list(ForbiddenMergeRequestAction))
def test_merging_approving_or_un_drafting_raises_a_policy_violation_and_is_audited(db, action):
    workflow = make_workflow(db, WorkflowState.AWAITING_HUMAN_REVIEW)

    with pytest.raises(PolicyViolationError) as exc:
        MergeRequestGuard(db, policy=make_engine()).refuse(
            action, workflow.workflow_id, requested_by="some-agent"
        )

    assert exc.value.rule_id == "action.forbidden"
    (event,) = [
        e
        for e in AuditService(db).list_for_workflow(workflow.workflow_id)
        if (e.event_metadata or {}).get("event") == "mr_forbidden_action_blocked"
    ]
    assert event.event_type is AuditEventType.FAILURE
    assert event.event_metadata["action"] == action.value
    assert event.event_metadata["requested_by"] == "some-agent"


# ----- nothing in the code can merge, approve or un-draft ----------------------------------------

FORBIDDEN_WORDS = ("merge", "approve", "accept", "ready", "undraft", "unmark")
ALLOWED_PUBLIC = {"create", "run"}


def test_the_service_offers_create_and_run_and_nothing_else():
    public = {n for n in dir(DraftMergeRequestService) if not n.startswith("_")}

    assert public == ALLOWED_PUBLIC


def test_the_gitlab_surface_the_step_uses_has_no_dangerous_method():
    from gtaf_factory.orchestrator.merge_request.service import MergeRequestGitLab

    names = {n for n in dir(MergeRequestGitLab) if not n.startswith("_")}

    assert names == {
        "compare_branch_to_target",
        "find_open_mrs_for_branch",
        "create_draft_merge_request",
        "get_remote_ref_sha",
    }
    assert not [n for n in names if any(w in n for w in ("approve", "accept", "ready", "undraft"))]


def test_a_target_that_contains_what_the_work_is_built_on_is_aligned():
    from gtaf_factory.orchestrator.merge_request.gate import evaluate_target_alignment

    assert evaluate_target_alignment(ahead_of_target=3, ahead_of_base=3) == []


@pytest.mark.parametrize("ahead_of_target", [4, 10])
def test_a_target_missing_commits_the_work_is_based_on_is_not_aligned(ahead_of_target):
    from gtaf_factory.orchestrator.merge_request.gate import evaluate_target_alignment

    failures = evaluate_target_alignment(ahead_of_target=ahead_of_target, ahead_of_base=3)

    assert [f.category for f in failures] == [C.TARGET_BRANCH_BEHIND]
