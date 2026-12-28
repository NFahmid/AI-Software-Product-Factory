"""Policy engine wiring for the control API.

The engine is built once (``get_policy_engine``) and the offline self-check
runs at application start-up (``startup_policy_check``); a failure stops the
application from starting. There is no fallback policy.
"""

from __future__ import annotations

from functools import lru_cache

from fastapi import HTTPException, status

from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.integrations.gitlab.errors import RETRYABLE_CATEGORIES, FailureCategory
from gtaf_factory.orchestrator.workflows import decisions
from gtaf_factory.policy_engine import (
    PolicyEngine,
    PolicyViolationError,
    assert_selfcheck_ok,
    run_selfcheck,
)
from gtaf_factory.policy_engine import rules as policy_rules
from gtaf_factory.sandbox.errors import RETRYABLE_CATEGORIES as SANDBOX_RETRYABLE
from gtaf_factory.sandbox.errors import SandboxFailureCategory

# The approval endpoints are human-only: ``gtaf_factory.api.dependencies.get_human_actor_id`` is
# the boundary that asserts the caller is a human. The rule itself (and the actor type the
# policy receives) lives in ``gtaf_factory.orchestrator.workflows.decisions``, shared with the CLI.
HUMAN_ACTOR_TYPE = decisions.HUMAN_ACTOR_TYPE
PRODUCT_GATE = decisions.PRODUCT_GATE


@lru_cache(maxsize=1)
def get_policy_engine() -> PolicyEngine:
    """The process-wide policy engine (raises ``PolicyLoadError`` if the policy is invalid)."""
    return PolicyEngine.from_directory()


def known_failure_categories() -> dict[str, bool]:
    """Every failure category the code knows, with the code's own retryable flag."""
    categories = {c.value: c in RETRYABLE_CATEGORIES for c in FailureCategory}
    categories.update({c.value: c in SANDBOX_RETRYABLE for c in SandboxFailureCategory})
    return categories


def startup_policy_check() -> PolicyEngine:
    """Load the policy and run the offline self-check; raise if anything fails."""
    engine = get_policy_engine()
    report = run_selfcheck(
        engine,
        known_categories=known_failure_categories(),
        legacy_settings={
            "PM_MAX_VALIDATION_RETRIES": app_settings.pm_max_validation_retries,
            "DESIGN_MAX_VALIDATION_RETRIES": app_settings.design_max_validation_retries,
            # None (the default) means "use the policy", so there is nothing to drift from.
            **(
                {"REVIEW_MAX_VALIDATION_RETRIES": app_settings.review_max_validation_retries}
                if app_settings.review_max_validation_retries is not None
                else {}
            ),
        },
    )
    assert_selfcheck_ok(report)
    return engine


def check_product_decision(
    engine: PolicyEngine, decision: str, comment: str | None, workflow_id: str
) -> None:
    """Enforce the approval policy before any decision is recorded (HTTP mapping of the shared
    ``gtaf_factory.orchestrator.workflows.decisions.enforce_product_decision``)."""
    try:
        decisions.enforce_product_decision(
            engine, decision, comment, workflow_id, actor_type=HUMAN_ACTOR_TYPE
        )
    except PolicyViolationError as exc:
        code = (
            status.HTTP_403_FORBIDDEN
            if exc.rule_id == policy_rules.APPROVAL_AI_ACTOR
            else 422  # unprocessable content
        )
        raise HTTPException(
            status_code=code, detail={"rule_id": exc.rule_id, "message": exc.message}
        ) from None
