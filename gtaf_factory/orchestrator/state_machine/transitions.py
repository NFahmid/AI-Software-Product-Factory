"""The single authoritative workflow-state transition map.

Every allowed transition in the system is declared here, and nowhere else.
`gtaf_factory.orchestrator.state_machine.machine.WorkflowStateMachine` is the only piece
of code that reads this map to decide validity; no other module should
duplicate or re-derive these rules.

Design notes:

- ``FAILED`` is reachable only from the states where the pipeline is
  actively doing system/agent-driven work that can fail for technical
  reasons (PM_RUNNING, DESIGN_RUNNING, ENGINEERING_RUNNING, CI_RUNNING,
  REVIEW_RUNNING), plus CHANGES_REQUIRED and HUMAN_INTERVENTION_REQUIRED (the
  latter is a human's "mark failed" decision, see below). ``FAILED`` has no
  outgoing transitions — recovery of a failed engineering step is the separate,
  audited ``restore_from_failed`` operation below, not a transition.
- ``CANCELLED`` is reachable only from explicitly listed active,
  non-terminal states (every state prior to AWAITING_HUMAN_REVIEW that a
  human could plausibly cancel from) rather than a wildcard "any state ->
  CANCELLED" rule, so cancellation stays explicit and testable.
- ``PRODUCT_REJECTED`` is terminal: no re-entry transition is specified.
  ``AWAITING_HUMAN_REVIEW`` (the Draft MR is open) leaves only through the
  merge-request lifecycle: ``MR_MERGED``, ``MR_CLOSED`` or, for a review-comment
  revision round, ``CHANGES_REQUIRED``.
- ``CI_RUNNING -> CHANGES_REQUIRED``: a correctable CI failure (a required check
  failed, so the code is at fault) goes straight back to Engineering without a review. It does
  not weaken the gate: ``REVIEW_RUNNING`` and ``REVIEW_PASSED`` are additionally guarded in
  ``WorkflowStateMachine.transition`` (see ``gtaf_factory.orchestrator.ci.gate_guard``) and cannot be entered
  unless the CI gate passes for the current iteration. Added with the project owner's approval.
- ``HUMAN_INTERVENTION_REQUIRED`` is the loop's deliberate hand-off to a human
  and is not terminal. Entries: ``CHANGES_REQUIRED -> HUMAN_INTERVENTION_REQUIRED`` (the
  iteration limit is reached) and ``REVIEW_RUNNING -> HUMAN_INTERVENTION_REQUIRED`` (the
  Reviewer's decision is ``failed``). Exits: ``-> CHANGES_REQUIRED`` (a human granted extra
  iterations; the engineering step then makes the normal ``CHANGES_REQUIRED ->
  ENGINEERING_RUNNING`` transition, which the limit guard checks again), ``-> CANCELLED`` and
  ``-> FAILED``. The table only says the edges exist: whether one may be taken is decided by the
  guards in ``gtaf_factory.orchestrator.state_machine.intervention`` (limit reached / decision ``failed`` on
  the way in, a verified, unused human resolution on the way out), and
  ``CHANGES_REQUIRED -> ENGINEERING_RUNNING`` is refused once the iteration limit is reached.
- ``AWAITING_PRODUCT_APPROVAL -> PM_RUNNING`` is the human
  "request revision" path: a human can send the PM Agent's output back
  for another attempt without that counting as either an approval or a
  rejection. Unlike ``PRODUCT_REJECTED``, this is explicitly *not*
  terminal — the whole point is that the workflow keeps going, back
  through the PM Agent.
- ``DESIGN_COMPLETE -> DESIGN_RUNNING`` is the same path for the optional design gate: a human can
  send the Design Agent's output back with a comment (``WorkflowService.request_design_revision``).
  Rejecting the design reuses the existing ``DESIGN_COMPLETE -> CANCELLED`` edge. The gate is a
  front-end choice: nothing in the table requires it, and a workflow that skips it takes
  ``DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION`` exactly as before.
"""

from gtaf_factory.orchestrator.state_machine.states import WorkflowState

ALLOWED_TRANSITIONS: dict[WorkflowState, frozenset[WorkflowState]] = {
    WorkflowState.NEW: frozenset(
        {
            WorkflowState.PM_RUNNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.PM_RUNNING: frozenset(
        {
            WorkflowState.AWAITING_PRODUCT_APPROVAL,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.AWAITING_PRODUCT_APPROVAL: frozenset(
        {
            WorkflowState.APPROVED_FOR_DESIGN,
            WorkflowState.PRODUCT_REJECTED,
            WorkflowState.PM_RUNNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.PRODUCT_REJECTED: frozenset(),
    WorkflowState.APPROVED_FOR_DESIGN: frozenset(
        {
            WorkflowState.DESIGN_RUNNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.DESIGN_RUNNING: frozenset(
        {
            WorkflowState.DESIGN_COMPLETE,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.DESIGN_COMPLETE: frozenset(
        {
            WorkflowState.READY_FOR_IMPLEMENTATION,
            WorkflowState.DESIGN_RUNNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.READY_FOR_IMPLEMENTATION: frozenset(
        {
            WorkflowState.ENGINEERING_RUNNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.ENGINEERING_RUNNING: frozenset(
        {
            WorkflowState.CI_RUNNING,
            WorkflowState.AWAITING_CHANGE_APPROVAL,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    # A pushed change set that needs a person before CI runs (``engineering.risky_changes``).
    # Left only through a person's CHANGE_SET_APPROVAL (``WorkflowService.decide_change_set``).
    WorkflowState.AWAITING_CHANGE_APPROVAL: frozenset(
        {
            WorkflowState.CI_RUNNING,
            WorkflowState.CHANGES_REQUIRED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.CI_RUNNING: frozenset(
        {
            WorkflowState.REVIEW_RUNNING,
            WorkflowState.CHANGES_REQUIRED,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.REVIEW_RUNNING: frozenset(
        {
            WorkflowState.CHANGES_REQUIRED,
            WorkflowState.REVIEW_PASSED,
            WorkflowState.HUMAN_INTERVENTION_REQUIRED,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.CHANGES_REQUIRED: frozenset(
        {
            WorkflowState.ENGINEERING_RUNNING,
            WorkflowState.HUMAN_INTERVENTION_REQUIRED,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.HUMAN_INTERVENTION_REQUIRED: frozenset(
        {
            WorkflowState.CHANGES_REQUIRED,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.REVIEW_PASSED: frozenset(
        {
            WorkflowState.DRAFT_MR_CREATED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.DRAFT_MR_CREATED: frozenset(
        {
            WorkflowState.AWAITING_HUMAN_REVIEW,
            WorkflowState.CANCELLED,
        }
    ),
    # Left by the MR lifecycle (``orchestrator.merge_request.lifecycle``): the MR was merged or
    # closed on GitLab, or a human asked for a revision round (guarded by their approval).
    WorkflowState.AWAITING_HUMAN_REVIEW: frozenset(
        {
            WorkflowState.CHANGES_REQUIRED,
            WorkflowState.MR_MERGED,
            WorkflowState.MR_CLOSED,
        }
    ),
    WorkflowState.MR_MERGED: frozenset(),
    WorkflowState.MR_CLOSED: frozenset(),
    WorkflowState.FAILED: frozenset(),
    WorkflowState.CANCELLED: frozenset(),
}


# NOT part of ALLOWED_TRANSITIONS, which stays exactly as it was: FAILED still has no outgoing
# edge. These are the only states a FAILED workflow may be *restored* to, and only by
# ``WorkflowStateMachine.restore_from_failed`` with the state of the workflow's latest VALID
# checkpoint (resuming the engineering step after a failure). Restoring is a
# separate, audited operation, not a transition, so no transition rule is loosened.
RESTORABLE_FROM_FAILED: frozenset[WorkflowState] = frozenset(
    {
        WorkflowState.READY_FOR_IMPLEMENTATION,
        WorkflowState.CHANGES_REQUIRED,
    }
)


# Like RESTORABLE_FROM_FAILED, NOT part of ALLOWED_TRANSITIONS: the states a FAILED workflow may
# be returned to so the stage that failed runs again (``gtaf_factory.orchestrator.stage_resume``),
# only by ``WorkflowStateMachine.restore_for_stage_resume``. A review that could not fetch its diff
# resumes at the review, not at a new engineering run.
STAGE_RESUME_TARGETS: frozenset[WorkflowState] = frozenset(
    {
        WorkflowState.REVIEW_RUNNING,
        WorkflowState.PM_RUNNING,
        WorkflowState.DESIGN_RUNNING,
    }
)


def get_allowed_targets(current_state: WorkflowState) -> frozenset[WorkflowState]:
    """Return the set of states reachable in one transition from ``current_state``."""
    return ALLOWED_TRANSITIONS.get(current_state, frozenset())
