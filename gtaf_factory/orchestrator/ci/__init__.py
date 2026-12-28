"""CI gate enforcement and the ``CI_RUNNING`` step.

* ``gate_guard``: read the stored CI result and decide, with the pure gate
  (``gtaf_factory.validation_engine.gate``), whether the workflow may enter review. Used by the state machine
  itself, so no code path can skip it, and by the Draft MR step through
  ``assert_ci_gate_passed``.
* ``step``: ``CiStepService``, the ``CI_RUNNING`` step: run validation, evaluate the gate, route
  the workflow, audit every decision.
"""

from gtaf_factory.orchestrator.ci.gate_guard import (
    CI_GATED_STATES,
    CiGateNotPassedError,
    assert_ci_gate_passed,
    current_engineering_run,
    evaluate_workflow_gate,
    gate_policy_from_engine,
)

__all__ = [
    "CI_GATED_STATES",
    "CiGateNotPassedError",
    "assert_ci_gate_passed",
    "current_engineering_run",
    "evaluate_workflow_gate",
    "gate_policy_from_engine",
]
