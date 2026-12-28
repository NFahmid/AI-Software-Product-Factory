"""The pre-creation gate for a Draft merge request, as pure rules.

Two functions, each over plain facts and each returning *every* reason the workflow is not ready
(an empty list means ready), so the step can audit them all and raise on the first:

* ``evaluate_local_gate``: what is known from the database alone. The workflow is in
  ``REVIEW_PASSED``; the latest CI result shows every required check passed (the CI gate's own
  decision, recomputed from the stored artefacts); the latest review's decision is ``passed`` *and*
  is the review of the current engineering run; the feature branch name is the factory's own
  ``ai-factory/<story-id>-<slug>``. An AI review can never stand in for a failed check: the two
  are separate conditions and both must hold.
* ``evaluate_branch_gate``: what only GitLab knows. The branch exists on the remote, still points
  at the commit that was reviewed, and has at least one commit the target branch does not.

Nothing here reads a database or calls GitLab; ``gtaf_factory.orchestrator.merge_request.service`` gathers the
facts.
"""

from __future__ import annotations

from dataclasses import dataclass

from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.merge_request.exceptions import MergeRequestError, MrFailureCategory
from gtaf_factory.policy_engine import PolicyEngine, PolicyViolationError


@dataclass(frozen=True)
class GateFailure:
    category: MrFailureCategory
    message: str


@dataclass(frozen=True)
class LocalGateFacts:
    workflow_state: WorkflowState
    #: The CI gate's decision for the current iteration (all required checks passed, not stale).
    ci_passed: bool
    ci_reason: str
    #: The latest review's decision for the current engineering run (None: there is none).
    review_decision: str | None
    #: True when that review is of the current engineering run at its current version.
    review_covers_current_run: bool
    #: Why the branch name is not acceptable (None: it is).
    branch_name_problem: str | None


@dataclass(frozen=True)
class BranchGateFacts:
    source_exists: bool
    head_sha: str | None
    #: The commit the engineering run recorded (the one CI and the review judged).
    expected_commit_sha: str | None
    commits_ahead: int


def state_failures(state: WorkflowState) -> list[GateFailure]:
    """The state condition alone (checked first, before anything else is loaded)."""
    if state is WorkflowState.REVIEW_PASSED:
        return []
    return [
        GateFailure(
            MrFailureCategory.INVALID_WORKFLOW_STATE,
            f"the workflow is in {state}, not REVIEW_PASSED",
        )
    ]


def evaluate_local_gate(facts: LocalGateFacts) -> list[GateFailure]:
    failures = state_failures(facts.workflow_state)
    if not facts.ci_passed:
        failures.append(
            GateFailure(
                MrFailureCategory.CI_GATE_NOT_PASSED,
                f"not every required CI check passed for the current iteration: {facts.ci_reason}",
            )
        )
    if facts.review_decision != "passed":
        shown = facts.review_decision if facts.review_decision is not None else "no review"
        failures.append(
            GateFailure(
                MrFailureCategory.REVIEW_NOT_PASSED,
                f"the latest review's decision is {shown!r}, not 'passed'",
            )
        )
    elif not facts.review_covers_current_run:
        failures.append(
            GateFailure(
                MrFailureCategory.REVIEW_NOT_PASSED,
                "the passing review is not a review of the current engineering run",
            )
        )
    if facts.branch_name_problem is not None:
        failures.append(
            GateFailure(MrFailureCategory.INVALID_BRANCH_NAME, facts.branch_name_problem)
        )
    return failures


def evaluate_branch_gate(facts: BranchGateFacts) -> list[GateFailure]:
    if not facts.source_exists:
        return [
            GateFailure(
                MrFailureCategory.BRANCH_NOT_FOUND,
                "the feature branch does not exist on the remote",
            )
        ]
    failures: list[GateFailure] = []
    if facts.expected_commit_sha and facts.head_sha != facts.expected_commit_sha:
        failures.append(
            GateFailure(
                MrFailureCategory.BRANCH_HEAD_MISMATCH,
                "the remote branch no longer points at the commit that CI and the review judged",
            )
        )
    if facts.commits_ahead < 1:
        failures.append(
            GateFailure(
                MrFailureCategory.NO_COMMITS_AHEAD,
                "the feature branch has no commit ahead of the target branch",
            )
        )
    return failures


def evaluate_target_alignment(*, ahead_of_target: int, ahead_of_base: int) -> list[GateFailure]:
    """Is it safe to send the MR to a target other than the branch the work started from?

    The Reviewer judged the change against the engineering base branch. The MR shows the change
    against its target, so the two must be the same change: the feature branch may be ahead of
    the target by exactly as many commits as it is ahead of the base. More means the target lacks
    commits the work was built on (it is behind the base), and the MR would show, and ask a human
    to merge, changes nobody reviewed.
    """
    if ahead_of_target == ahead_of_base:
        return []
    return [
        GateFailure(
            MrFailureCategory.TARGET_BRANCH_BEHIND,
            f"the feature branch is {ahead_of_target} commits ahead of the target but "
            f"{ahead_of_base} ahead of the branch it was built and reviewed against: the target "
            "is missing commits the work is based on",
        )
    ]


def branch_name_problem(
    branch: str | None, story_id: str | None, policy: PolicyEngine
) -> str | None:
    """Why ``branch`` is not an acceptable ``ai-factory/<story-id>-<slug>`` name (None: fine)."""
    if not branch:
        return "the engineering run recorded no feature branch"
    try:
        policy.check_branch_name(branch, component="merge_request")
    except PolicyViolationError as exc:
        return f"the feature branch name is refused by the branch policy: {exc.message}"
    if story_id and not branch.startswith(f"{policy.branch_prefix}{story_id}-"):
        return "the feature branch is not named after this workflow's story"
    return None


def raise_if_failed(failures: list[GateFailure], *, stage: str) -> None:
    """Raise one ``MergeRequestError`` (category of the first failure, all reasons in details)."""
    if not failures:
        return
    first = failures[0]
    raise MergeRequestError(
        first.category,
        "; ".join(f.message for f in failures),
        stage=stage,
        details={
            "reasons": [{"category": f.category.value, "message": f.message} for f in failures]
        },
    )
