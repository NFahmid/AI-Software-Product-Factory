"""The classifier: every representative failure maps to the right category, sub-reason, retry
eligibility and recommended action, and anything unknown is not retried."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gtaf_factory.agents.engineer.failures import (
    RULES,
    EngineeringFailure,
    check_result_consistency,
    classify,
)
from gtaf_factory.agents.engineer.failures import (
    EngineeringCategory as C,
)
from gtaf_factory.agents.engineer.failures import (
    FailureReason as R,
)
from gtaf_factory.agents.engineer.failures import (
    RecommendedAction as A,
)
from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory, failed_result
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    BranchAlreadyExistsError,
    GitCommandFailedError,
    GitConflictError,
    GitLabTimeoutError,
    NetworkError,
    NoChangesError,
    PermissionDeniedError,
    RateLimitedError,
    RepositoryNotFoundError,
)
from gtaf_factory.orchestrator.engineer.run_context import RunFailure
from gtaf_factory.orchestrator.state_machine import InvalidWorkflowTransitionError, WorkflowState
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.agents.engineer.conftest import make_result, make_task

Make = Callable[[], Any]


def harness_result(
    reason: str,
    category: FailureCategory = FailureCategory.MODEL_FAILURE,
    *,
    status: CodingStatus = CodingStatus.FAILED,
    **fields: Any,
) -> Any:
    return failed_result(
        make_task(), harness_name="t", category=category, reason=reason, status=status, **fields
    )


def sandbox(category: SandboxFailureCategory) -> Make:
    return lambda: SandboxError(category, "docker said no")


CASES: list[tuple[str, Make, str, C, R, bool, A]] = [
    # -- GitLab
    (
        "auth",
        lambda: AuthenticationFailedError("401"),
        "preflight",
        C.GITLAB_AUTH,
        R.TOKEN_INVALID,
        False,
        A.FIX_CONFIG,
    ),
    (
        "permission",
        lambda: PermissionDeniedError("403"),
        "push",
        C.GITLAB_AUTH,
        R.PERMISSION_DENIED,
        False,
        A.FIX_CONFIG,
    ),
    (
        "not found",
        lambda: RepositoryNotFoundError("404"),
        "preflight",
        C.GITLAB_AUTH,
        R.PROJECT_NOT_FOUND,
        False,
        A.FIX_CONFIG,
    ),
    (
        "gitlab rate limit",
        lambda: RateLimitedError("429"),
        "clone",
        C.GITLAB_UNAVAILABLE,
        R.GITLAB_RATE_LIMITED,
        True,
        A.RETRY,
    ),
    (
        "gitlab network",
        lambda: NetworkError("reset"),
        "clone",
        C.GITLAB_UNAVAILABLE,
        R.NETWORK,
        True,
        A.RETRY,
    ),
    (
        "gitlab timeout",
        lambda: GitLabTimeoutError("slow"),
        "push",
        C.TIMEOUT,
        R.STEP_TIMEOUT,
        True,
        A.RETRY,
    ),
    (
        "push rejected",
        lambda: GitConflictError("non-fast-forward"),
        "push",
        C.GIT_CONFLICT,
        R.PUSH_REJECTED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "branch exists",
        lambda: BranchAlreadyExistsError("exists"),
        "preflight",
        C.GIT_CONFLICT,
        R.BRANCH_EXISTS,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "clone failed",
        lambda: GitCommandFailedError("clone"),
        "clone",
        C.GIT_CONFLICT,
        R.CLONE_FAILED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "checkout failed",
        lambda: GitCommandFailedError("checkout"),
        "branch",
        C.GIT_CONFLICT,
        R.CLONE_FAILED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "git command",
        lambda: GitCommandFailedError("commit"),
        "commit",
        C.COMMAND_FAILURE,
        R.GIT_COMMAND,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "no changes (git)",
        lambda: NoChangesError("nothing"),
        "commit",
        C.NO_CHANGES,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    # -- Docker / sandbox
    (
        "daemon down",
        sandbox(SandboxFailureCategory.DOCKER_UNAVAILABLE),
        "baseline",
        C.DOCKER_FAILURE,
        R.DAEMON_UNAVAILABLE,
        True,
        A.RETRY,
    ),
    (
        "image missing",
        sandbox(SandboxFailureCategory.IMAGE_NOT_FOUND),
        "preflight",
        C.DOCKER_FAILURE,
        R.IMAGE_MISSING,
        False,
        A.FIX_CONFIG,
    ),
    (
        "container crashed",
        sandbox(SandboxFailureCategory.DOCKER_FAILURE),
        "baseline",
        C.DOCKER_FAILURE,
        R.CONTAINER_CRASHED,
        True,
        A.RETRY,
    ),
    (
        "sandbox timeout",
        sandbox(SandboxFailureCategory.TIMEOUT),
        "baseline",
        C.TIMEOUT,
        R.STEP_TIMEOUT,
        True,
        A.RETRY,
    ),
    (
        "sandbox policy",
        sandbox(SandboxFailureCategory.POLICY_VIOLATION),
        "baseline",
        C.POLICY_VIOLATION,
        R.SECURITY,
        False,
        A.ABORT,
    ),
    # -- the run's own failures
    (
        "baseline failing",
        lambda: RunFailure("VALIDATION_FAILED", "baseline", "BASELINE_FAILING: x"),
        "baseline",
        C.COMMAND_FAILURE,
        R.BASELINE_FAILING,
        False,
        A.FIX_CONFIG,
    ),
    (
        "baseline dirty",
        lambda: RunFailure("VALIDATION_FAILED", "baseline", "BASELINE_DIRTY: x"),
        "baseline",
        C.COMMAND_FAILURE,
        R.BASELINE_DIRTY,
        False,
        A.FIX_CONFIG,
    ),
    (
        "post-run tests",
        lambda: RunFailure("VALIDATION_FAILED", "post_run_tests", "tests failed"),
        "post_run_tests",
        C.COMMAND_FAILURE,
        R.POST_RUN_TESTS_FAILING,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "forbidden path",
        lambda: RunFailure(
            "POLICY_VIOLATION",
            "policy_check",
            "x",
            rule_id="sandbox.forbidden",
            details={"violations": [".env"]},
        ),
        "policy_check",
        C.POLICY_VIOLATION,
        R.FORBIDDEN_PATH,
        False,
        A.ABORT,
    ),
    (
        "integrity",
        lambda: RunFailure(
            "POLICY_VIOLATION", "policy_check", "x", rule_id="engineering.integrity"
        ),
        "policy_check",
        C.POLICY_VIOLATION,
        R.INTEGRITY,
        False,
        A.ABORT,
    ),
    (
        "protected branch",
        lambda: RunFailure("POLICY_VIOLATION", "push", "x", rule_id="branch.protected"),
        "push",
        C.POLICY_VIOLATION,
        R.PROTECTED_BRANCH,
        False,
        A.ABORT,
    ),
    (
        "other policy",
        lambda: RunFailure(
            "POLICY_VIOLATION", "preflight", "x", rule_id="engineering.allowlist_empty"
        ),
        "preflight",
        C.POLICY_VIOLATION,
        R.SECURITY,
        False,
        A.ABORT,
    ),
    (
        "wrong state",
        lambda: RunFailure("INVALID_INPUT", "preflight", "x", rule_id="engineering.wrong_state"),
        "preflight",
        C.INVALID_STATE,
        R.UNSPECIFIED,
        False,
        A.ABORT,
    ),
    (
        "invalid input",
        lambda: RunFailure("INVALID_INPUT", "preflight", "x"),
        "preflight",
        C.INVALID_INPUT,
        R.UNSPECIFIED,
        False,
        A.FIX_CONFIG,
    ),
    (
        "transition",
        lambda: InvalidWorkflowTransitionError(WorkflowState.FAILED, WorkflowState.CI_RUNNING),
        "state",
        C.INVALID_STATE,
        R.UNSPECIFIED,
        False,
        A.ABORT,
    ),
    (
        "interrupt",
        lambda: KeyboardInterrupt(),
        "harness",
        C.INTERRUPTED,
        R.UNSPECIFIED,
        False,
        A.RETRY,
    ),
    # -- the harness result
    (
        "harness timeout",
        lambda: harness_result("killed", FailureCategory.TIMEOUT, status=CodingStatus.TIMEOUT),
        "harness",
        C.TIMEOUT,
        R.HARNESS_TIMEOUT,
        True,
        A.RETRY,
    ),
    (
        "rate limit",
        lambda: harness_result("OpenCode exited 1: APIError (HTTP 429): slow down"),
        "harness",
        C.MODEL_FAILURE,
        R.RATE_LIMIT,
        True,
        A.RETRY,
    ),
    (
        "rate limit text",
        lambda: harness_result("Rate limit reached for model"),
        "harness",
        C.MODEL_FAILURE,
        R.RATE_LIMIT,
        True,
        A.RETRY,
    ),
    (
        "provider 5xx",
        lambda: harness_result("OpenCode exited 1: APIError (HTTP 503): overloaded"),
        "harness",
        C.MODEL_FAILURE,
        R.PROVIDER_UNAVAILABLE,
        True,
        A.RETRY,
    ),
    (
        "provider flake",
        lambda: harness_result("UnknownError: Type validation failed: Value: null."),
        "harness",
        C.MODEL_FAILURE,
        R.PROVIDER_UNAVAILABLE,
        True,
        A.RETRY,
    ),
    (
        "bad key",
        lambda: harness_result("OpenCode exited 1: APIError (HTTP 401): Invalid API key"),
        "harness",
        C.MODEL_FAILURE,
        R.AUTH,
        False,
        A.FIX_CONFIG,
    ),
    (
        "quota",
        lambda: harness_result(
            "OpenCode exited 1: APIError (HTTP 402): Budget pool quota has been exhausted"
        ),
        "harness",
        C.MODEL_FAILURE,
        R.QUOTA_EXHAUSTED,
        False,
        A.FIX_CONFIG,
    ),
    (
        "bad model",
        lambda: harness_result("ProviderModelNotFoundError: model not found"),
        "harness",
        C.MODEL_FAILURE,
        R.INVALID_MODEL,
        False,
        A.FIX_CONFIG,
    ),
    (
        "no key",
        lambda: harness_result("no model API key in the environment (OPENROUTER_API_KEY)"),
        "harness",
        C.MODEL_FAILURE,
        R.MISSING_API_KEY,
        False,
        A.FIX_CONFIG,
    ),
    (
        "unknown model error",
        lambda: harness_result("something odd happened"),
        "harness",
        C.MODEL_FAILURE,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "harness daemon down",
        lambda: harness_result(
            "sandbox [DOCKER_UNAVAILABLE]: cannot connect", FailureCategory.DOCKER_FAILURE
        ),
        "harness",
        C.DOCKER_FAILURE,
        R.DAEMON_UNAVAILABLE,
        True,
        A.RETRY,
    ),
    (
        "harness image",
        lambda: harness_result(
            "sandbox [IMAGE_NOT_FOUND]: no image", FailureCategory.DOCKER_FAILURE
        ),
        "harness",
        C.DOCKER_FAILURE,
        R.IMAGE_MISSING,
        False,
        A.FIX_CONFIG,
    ),
    (
        "harness container",
        lambda: harness_result("container exited", FailureCategory.DOCKER_FAILURE),
        "harness",
        C.DOCKER_FAILURE,
        R.CONTAINER_CRASHED,
        True,
        A.RETRY,
    ),
    (
        "oom by status",
        lambda: harness_result(
            "OpenCode exited 137",
            FailureCategory.COMMAND_FAILURE,
            stderr="sandbox status: OOM_KILLED",
        ),
        "harness",
        C.DOCKER_FAILURE,
        R.OOM_KILLED,
        False,
        A.FIX_CONFIG,
    ),
    (
        "oom by exit code",
        lambda: harness_result(
            "OpenCode exited 137", FailureCategory.COMMAND_FAILURE, exit_code=137
        ),
        "harness",
        C.DOCKER_FAILURE,
        R.OOM_KILLED,
        False,
        A.FIX_CONFIG,
    ),
    (
        "harness command",
        lambda: harness_result("OpenCode exited 2", FailureCategory.COMMAND_FAILURE, exit_code=2),
        "harness",
        C.COMMAND_FAILURE,
        R.HARNESS_COMMAND_FAILING,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "harness no changes",
        lambda: harness_result(
            "unchanged", FailureCategory.NO_CHANGES, status=CodingStatus.NO_CHANGES
        ),
        "harness",
        C.NO_CHANGES,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "harness invalid",
        lambda: harness_result("no events", FailureCategory.INVALID_RESULT),
        "harness",
        C.INVALID_RESULT,
        R.MALFORMED_RESULT,
        True,
        A.HUMAN_INTERVENTION,
    ),
    (
        "harness unknown",
        lambda: harness_result("???", FailureCategory.UNKNOWN),
        "harness",
        C.UNKNOWN,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    # -- unknown
    (
        "random exception",
        lambda: RuntimeError("boom"),
        "clone",
        C.UNKNOWN,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
    (
        "os error",
        lambda: OSError("disk full"),
        "workspace",
        C.UNKNOWN,
        R.UNSPECIFIED,
        False,
        A.HUMAN_INTERVENTION,
    ),
]


def test_classification_table() -> None:
    assert CASES
    for case_id, make, step, category, reason, retryable, action in CASES:
        failure = classify(make(), step)
        assert (failure.category, failure.reason) == (category, reason), case_id
        assert failure.retryable is retryable, case_id
        assert failure.recommended_action is action, case_id
        assert failure.step == step, case_id


def test_every_rule_is_consistent() -> None:
    for rule_id, rule in RULES.items():
        assert rule_id == f"{rule.category.value}.{rule.reason.value}"
        assert rule.retry_eligible == (rule.retry_key is not None)
        if rule.retry_eligible:
            assert rule.action in (A.RETRY, A.HUMAN_INTERVENTION)  # eligible, or escalated after
        else:
            assert rule.action is not A.RETRY or rule.category is C.INTERRUPTED


def test_unknown_is_never_retried_and_needs_a_human() -> None:
    failure = classify(RuntimeError("something nobody planned for"), "harness")
    assert failure.category is C.UNKNOWN and not failure.retryable
    assert failure.retry_key is None
    assert failure.needs_human_intervention


def test_classification_is_idempotent() -> None:
    failure = classify(RateLimitedError("x"), "clone")
    assert classify(failure, "other") is failure


def test_non_retryable_by_default_per_requirements_section_18() -> None:
    for make in (
        lambda: AuthenticationFailedError("x"),
        lambda: RepositoryNotFoundError("x"),
        lambda: harness_result("Invalid API key HTTP 401"),
        lambda: harness_result("model not found"),
        lambda: RunFailure(
            "POLICY_VIOLATION", "policy_check", "x", rule_id="engineering.integrity"
        ),
        lambda: RunFailure("INVALID_INPUT", "preflight", "x", rule_id="engineering.wrong_state"),
        lambda: RunFailure("VALIDATION_FAILED", "baseline", "BASELINE_FAILING"),
    ):
        assert classify(make(), "x").retryable is False


def test_messages_are_scrubbed_and_causes_carry_only_the_type_name() -> None:
    secret = "glpat-" + "ABCDEFGHIJ1234567890"
    failure = classify(
        PermissionDeniedError(f"denied for https://oauth2:{secret}@gitlab.example/x.git"),
        "push",
        scrub=lambda text: text.replace(secret, "[REDACTED]"),
    )
    assert secret not in failure.message and secret not in str(failure.summary())
    assert failure.cause == "PermissionDeniedError"
    unknown = classify(RuntimeError(f"token {secret}"), "clone")
    assert secret not in unknown.message  # unknown exceptions never echo their text


def test_diagnostics_are_size_limited_and_redacted() -> None:
    long_tail = "x" * 50_000 + " sk-or-v1-0123456789abcdef0123456789abcdef"
    failure = classify(harness_result("boom", stdout=long_tail, stderr=long_tail), "harness")
    diag = failure.diagnostics
    assert len(diag["stdout_tail"]) <= 2100 and "0123456789abcdef" not in diag["stdout_tail"]
    assert len(failure.message) <= 1100


def test_summary_is_json_safe_and_complete() -> None:
    import json

    summary = classify(RateLimitedError("x"), "clone").summary()
    json.dumps(summary)
    assert {"category", "reason", "retryable", "step", "recommended_action", "attempts"} <= set(
        summary
    )


def test_failures_are_hashable_exceptions() -> None:
    failure = classify(RuntimeError("x"), "clone")
    assert isinstance(failure, Exception) and {failure} and str(failure) == failure.message


# ----- result consistency -----------------------------------------------------------------------


def test_consistent_result_passes() -> None:
    result = make_result(changed_files=["a.py", "b.py"], exit_code=0)
    assert check_result_consistency(result, {"a.py", "b.py"}) is None


def test_success_with_a_failing_exit_code_is_invalid() -> None:
    problem = check_result_consistency(make_result(exit_code=3, changed_files=["a.py"]), {"a.py"})
    assert isinstance(problem, EngineeringFailure)
    assert (problem.category, problem.reason) == (C.INVALID_RESULT, R.INCONSISTENT_RESULT)
    assert problem.retryable and problem.retry_key == "INVALID_RESULT"
    assert "exit code 3" in problem.message


def test_changed_files_must_agree_with_git() -> None:
    problem = check_result_consistency(make_result(changed_files=["claimed.py"]), {"real.py"})
    assert problem is not None
    assert "claimed.py" in problem.message and "real.py" in problem.message


def test_path_separators_do_not_cause_false_mismatches() -> None:
    assert check_result_consistency(make_result(changed_files=["a\\b.py"]), {"a/b.py"}) is None


def test_only_successes_are_checked_for_consistency() -> None:
    failed = failed_result(
        make_task(), harness_name="t", category=FailureCategory.UNKNOWN, reason="x"
    )
    assert check_result_consistency(failed, {"anything.py"}) is None
