"""The engineering failure taxonomy and the one classifier that applies it (FR-19, section 18).

Everything that can go wrong in an engineering run ends up as one ``EngineeringFailure``:
a category, a sub-reason, whether a retry is eligible, where it happened, a scrubbed message,
size-limited diagnostics and what a human or the orchestrator should do next.

All the mapping rules live in this module, in two tables:

* ``RULES``: one row per ``category.reason`` (eligibility for retry, recommended action and the
  key under which ``policies/retry_policy.yaml`` gives the attempt numbers and backoff);
* ``_SOURCE_CATEGORY_RULE`` and the ``_*_PATTERNS`` tables: how an exception, a harness result
  or a test run is mapped onto a row of ``RULES``.

Adding a category later is a row in ``RULES`` and, if needed, a row in a mapping table. The
module is pure (no database, no GitLab, no Docker imports): it dispatches on the category
strings and class names those layers already expose, so the agent layer stays free of them.

Eligibility here says *whether* a retry makes sense (a rate limit does, an invalid API key or
an OOM kill does not); the retry policy says *how often*. Anything unmatched is ``UNKNOWN``,
not retryable, escalated to a human: unknown failures are never retried silently.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from gtaf_factory.agents.engineer.models import CodingResult, CodingStatus
from gtaf_factory.factory_common.redaction import redact_secrets

Scrubber = Callable[[str], str]

MAX_MESSAGE_CHARS = 1000
MAX_TAIL_CHARS = 2000
MAX_DETAIL_ITEMS = 20


class EngineeringCategory(enum.StrEnum):
    TIMEOUT = "TIMEOUT"
    MODEL_FAILURE = "MODEL_FAILURE"
    INVALID_RESULT = "INVALID_RESULT"
    DOCKER_FAILURE = "DOCKER_FAILURE"
    GIT_CONFLICT = "GIT_CONFLICT"
    GITLAB_AUTH = "GITLAB_AUTH"
    GITLAB_UNAVAILABLE = "GITLAB_UNAVAILABLE"
    NO_CHANGES = "NO_CHANGES"
    COMMAND_FAILURE = "COMMAND_FAILURE"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    INVALID_STATE = "INVALID_STATE"
    INVALID_INPUT = "INVALID_INPUT"
    INTERRUPTED = "INTERRUPTED"
    UNKNOWN = "UNKNOWN"


class FailureReason(enum.StrEnum):
    # MODEL_FAILURE
    RATE_LIMIT = "RATE_LIMIT"
    AUTH = "AUTH"
    MISSING_API_KEY = "MISSING_API_KEY"
    INVALID_MODEL = "INVALID_MODEL"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    # DOCKER_FAILURE
    DAEMON_UNAVAILABLE = "DAEMON_UNAVAILABLE"
    IMAGE_MISSING = "IMAGE_MISSING"
    CONTAINER_CRASHED = "CONTAINER_CRASHED"
    OOM_KILLED = "OOM_KILLED"
    CLEANUP_FAILED = "CLEANUP_FAILED"
    # GIT_CONFLICT
    BRANCH_EXISTS = "BRANCH_EXISTS"
    PUSH_REJECTED = "PUSH_REJECTED"
    CLONE_FAILED = "CLONE_FAILED"
    DIRTY_WORKSPACE = "DIRTY_WORKSPACE"
    # GITLAB_AUTH / GITLAB_UNAVAILABLE
    TOKEN_INVALID = "TOKEN_INVALID"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
    GITLAB_RATE_LIMITED = "GITLAB_RATE_LIMITED"
    NETWORK = "NETWORK"
    # COMMAND_FAILURE
    SETUP_FAILING = "SETUP_FAILING"
    BASELINE_FAILING = "BASELINE_FAILING"
    BASELINE_DIRTY = "BASELINE_DIRTY"
    POST_RUN_TESTS_FAILING = "POST_RUN_TESTS_FAILING"
    HARNESS_COMMAND_FAILING = "HARNESS_COMMAND_FAILING"
    GIT_COMMAND = "GIT_COMMAND"
    # INVALID_RESULT
    INCONSISTENT_RESULT = "INCONSISTENT_RESULT"
    MALFORMED_RESULT = "MALFORMED_RESULT"
    # POLICY_VIOLATION
    FORBIDDEN_PATH = "FORBIDDEN_PATH"
    PROTECTED_BRANCH = "PROTECTED_BRANCH"
    INTEGRITY = "INTEGRITY"
    SECURITY = "SECURITY"
    # everything else
    HARNESS_TIMEOUT = "HARNESS_TIMEOUT"
    STEP_TIMEOUT = "STEP_TIMEOUT"
    RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"
    UNSPECIFIED = "UNSPECIFIED"


class RecommendedAction(enum.StrEnum):
    RETRY = "RETRY"
    FIX_CONFIG = "FIX_CONFIG"
    HUMAN_INTERVENTION = "HUMAN_INTERVENTION"
    ABORT = "ABORT"


@dataclass(frozen=True, slots=True)
class Rule:
    category: EngineeringCategory
    reason: FailureReason
    # Whether a retry can help at all; the retry policy decides how many attempts.
    retry_eligible: bool
    action: RecommendedAction
    # Key into policies/retry_policy.yaml (``PolicyEngine.retry_for``); None = never retried.
    retry_key: str | None
    summary: str

    @property
    def rule_id(self) -> str:
        return f"{self.category.value}.{self.reason.value}"


C, R, A = EngineeringCategory, FailureReason, RecommendedAction


def _rule(
    category: EngineeringCategory,
    reason: FailureReason,
    action: RecommendedAction,
    summary: str,
    *,
    retry: str | None = None,
) -> Rule:
    return Rule(category, reason, retry is not None, action, retry, summary)


# Retryable by default (section 18): rate limits, temporary provider errors, network timeouts,
# temporary GitLab API errors, the Docker daemon being momentarily unavailable. Everything else
# stops at once: auth, missing repository, invalid model, policy and security violations,
# invalid state, forbidden paths, a failing baseline.
RULES: dict[str, Rule] = {
    r.rule_id: r
    for r in (
        # -- model ------------------------------------------------------------------------
        _rule(C.MODEL_FAILURE, R.RATE_LIMIT, A.RETRY, "provider rate limit", retry="RATE_LIMITED"),
        _rule(
            C.MODEL_FAILURE,
            R.PROVIDER_UNAVAILABLE,
            A.RETRY,
            "provider error or unavailable",
            retry="LLM_API_ERROR",
        ),
        _rule(C.MODEL_FAILURE, R.AUTH, A.FIX_CONFIG, "model API key rejected"),
        _rule(C.MODEL_FAILURE, R.MISSING_API_KEY, A.FIX_CONFIG, "no model API key configured"),
        _rule(C.MODEL_FAILURE, R.INVALID_MODEL, A.FIX_CONFIG, "model name not accepted"),
        _rule(
            C.MODEL_FAILURE, R.QUOTA_EXHAUSTED, A.FIX_CONFIG, "provider quota or budget exhausted"
        ),
        _rule(C.MODEL_FAILURE, R.UNSPECIFIED, A.HUMAN_INTERVENTION, "unclassified model error"),
        # -- timeouts ---------------------------------------------------------------------
        _rule(
            C.TIMEOUT, R.HARNESS_TIMEOUT, A.RETRY, "the coding harness timed out", retry="TIMEOUT"
        ),
        _rule(C.TIMEOUT, R.STEP_TIMEOUT, A.RETRY, "a run step timed out", retry="TIMEOUT"),
        # -- invalid results --------------------------------------------------------------
        _rule(
            C.INVALID_RESULT,
            R.INCONSISTENT_RESULT,
            A.HUMAN_INTERVENTION,
            "harness result disagrees with itself or with git",
            retry="INVALID_RESULT",
        ),
        _rule(
            C.INVALID_RESULT,
            R.MALFORMED_RESULT,
            A.HUMAN_INTERVENTION,
            "harness output could not be parsed",
            retry="INVALID_RESULT",
        ),
        # -- docker -----------------------------------------------------------------------
        _rule(
            C.DOCKER_FAILURE,
            R.DAEMON_UNAVAILABLE,
            A.RETRY,
            "the Docker daemon is unavailable",
            retry="DOCKER_UNAVAILABLE",
        ),
        _rule(C.DOCKER_FAILURE, R.IMAGE_MISSING, A.FIX_CONFIG, "the sandbox image is missing"),
        _rule(
            C.DOCKER_FAILURE,
            R.CONTAINER_CRASHED,
            A.RETRY,
            "the container failed or exited unexpectedly",
            retry="DOCKER_FAILURE",
        ),
        _rule(C.DOCKER_FAILURE, R.OOM_KILLED, A.FIX_CONFIG, "the container ran out of memory"),
        _rule(
            C.DOCKER_FAILURE,
            R.CLEANUP_FAILED,
            A.HUMAN_INTERVENTION,
            "a container could not be removed",
        ),
        # -- git and GitLab ---------------------------------------------------------------
        _rule(
            C.GIT_CONFLICT,
            R.BRANCH_EXISTS,
            A.HUMAN_INTERVENTION,
            "the feature branch already exists",
        ),
        _rule(C.GIT_CONFLICT, R.PUSH_REJECTED, A.HUMAN_INTERVENTION, "the push was rejected"),
        _rule(C.GIT_CONFLICT, R.CLONE_FAILED, A.HUMAN_INTERVENTION, "clone or checkout failed"),
        _rule(
            C.GIT_CONFLICT, R.DIRTY_WORKSPACE, A.HUMAN_INTERVENTION, "the workspace is not clean"
        ),
        _rule(C.GITLAB_AUTH, R.TOKEN_INVALID, A.FIX_CONFIG, "GitLab rejected the credential"),
        _rule(C.GITLAB_AUTH, R.PERMISSION_DENIED, A.FIX_CONFIG, "GitLab denied the operation"),
        _rule(C.GITLAB_AUTH, R.PROJECT_NOT_FOUND, A.FIX_CONFIG, "the GitLab project was not found"),
        _rule(
            C.GITLAB_UNAVAILABLE,
            R.GITLAB_RATE_LIMITED,
            A.RETRY,
            "GitLab rate limit",
            retry="RATE_LIMITED",
        ),
        _rule(
            C.GITLAB_UNAVAILABLE, R.NETWORK, A.RETRY, "GitLab unreachable", retry="NETWORK_ERROR"
        ),
        # -- the work itself --------------------------------------------------------------
        _rule(C.NO_CHANGES, R.UNSPECIFIED, A.HUMAN_INTERVENTION, "the agent changed nothing"),
        _rule(
            C.COMMAND_FAILURE,
            R.SETUP_FAILING,
            A.FIX_CONFIG,
            "installing the repository's dependencies failed",
        ),
        _rule(
            C.COMMAND_FAILURE,
            R.BASELINE_FAILING,
            A.FIX_CONFIG,
            "the repository's own tests fail before the agent runs",
        ),
        _rule(C.COMMAND_FAILURE, R.BASELINE_DIRTY, A.FIX_CONFIG, "the baseline run modified files"),
        _rule(
            C.COMMAND_FAILURE,
            R.POST_RUN_TESTS_FAILING,
            A.HUMAN_INTERVENTION,
            "the tests fail after the agent's change",
        ),
        _rule(
            C.COMMAND_FAILURE,
            R.HARNESS_COMMAND_FAILING,
            A.HUMAN_INTERVENTION,
            "the coding command failed",
        ),
        _rule(C.COMMAND_FAILURE, R.GIT_COMMAND, A.HUMAN_INTERVENTION, "a git command failed"),
        # -- policy, state, input ---------------------------------------------------------
        _rule(C.POLICY_VIOLATION, R.FORBIDDEN_PATH, A.ABORT, "a forbidden path was changed"),
        _rule(C.POLICY_VIOLATION, R.PROTECTED_BRANCH, A.ABORT, "a protected branch was targeted"),
        _rule(C.POLICY_VIOLATION, R.INTEGRITY, A.ABORT, "the workspace failed the integrity check"),
        _rule(C.POLICY_VIOLATION, R.SECURITY, A.ABORT, "a policy or security rule was violated"),
        _rule(C.INVALID_STATE, R.UNSPECIFIED, A.ABORT, "the workflow state does not allow this"),
        _rule(C.INVALID_INPUT, R.UNSPECIFIED, A.FIX_CONFIG, "an input or configuration is invalid"),
        # -- the rest ---------------------------------------------------------------------
        _rule(C.INTERRUPTED, R.UNSPECIFIED, A.RETRY, "the run was interrupted"),
        _rule(C.UNKNOWN, R.UNSPECIFIED, A.HUMAN_INTERVENTION, "unclassified failure"),
    )
}
UNKNOWN_RULE = RULES["UNKNOWN.UNSPECIFIED"]


#: Failures a lost connection can cause, however the failing layer worded them: GitLab or the model
#: provider unreachable, a call or a step that timed out, an install that could not download. The
#: retry executor checks the network for these (and only these) before it decides anything.
_NETWORK_SUSPECTS = frozenset(
    {
        EngineeringCategory.GITLAB_UNAVAILABLE,
        EngineeringCategory.TIMEOUT,
        EngineeringCategory.MODEL_FAILURE,
        EngineeringCategory.INVALID_RESULT,
    }
)


def could_be_network(failure: EngineeringFailure) -> bool:
    """True when a lost connection could be what caused ``failure`` (the caller still has to
    check that the machine really is offline: this only rules out failures it cannot explain)."""
    if failure.category in _NETWORK_SUSPECTS:
        return True
    return (
        failure.category is EngineeringCategory.COMMAND_FAILURE
        and failure.reason is FailureReason.SETUP_FAILING
    )


# ----- how sources map onto rules -----------------------------------------------------------

# Category strings used by the GitLab module, the sandbox runner, the harness and the run itself.
# ``step`` refines a few of them in ``_rule_for_category``.
_SOURCE_CATEGORY_RULE: dict[str, str] = {
    "INVALID_INPUT": "INVALID_INPUT.UNSPECIFIED",
    "GITLAB_AUTH_FAILURE": "GITLAB_AUTH.TOKEN_INVALID",
    "PERMISSION_DENIED": "GITLAB_AUTH.PERMISSION_DENIED",
    "REPOSITORY_NOT_FOUND": "GITLAB_AUTH.PROJECT_NOT_FOUND",
    "POLICY_VIOLATION": "POLICY_VIOLATION.SECURITY",
    "BRANCH_ALREADY_EXISTS": "GIT_CONFLICT.BRANCH_EXISTS",
    "NO_CHANGES": "NO_CHANGES.UNSPECIFIED",
    "GIT_CONFLICT": "GIT_CONFLICT.PUSH_REJECTED",
    "GIT_COMMAND_FAILED": "COMMAND_FAILURE.GIT_COMMAND",
    "RATE_LIMITED": "GITLAB_UNAVAILABLE.GITLAB_RATE_LIMITED",
    "NETWORK_ERROR": "GITLAB_UNAVAILABLE.NETWORK",
    "TIMEOUT": "TIMEOUT.STEP_TIMEOUT",
    "DOCKER_UNAVAILABLE": "DOCKER_FAILURE.DAEMON_UNAVAILABLE",
    "IMAGE_NOT_FOUND": "DOCKER_FAILURE.IMAGE_MISSING",
    "DOCKER_FAILURE": "DOCKER_FAILURE.CONTAINER_CRASHED",
    "VALIDATION_FAILED": "COMMAND_FAILURE.POST_RUN_TESTS_FAILING",
    "COMMAND_FAILED": "COMMAND_FAILURE.HARNESS_COMMAND_FAILING",
    "COMMAND_FAILURE": "COMMAND_FAILURE.HARNESS_COMMAND_FAILING",
    "MODEL_FAILURE": "MODEL_FAILURE.UNSPECIFIED",
    "INVALID_RESULT": "INVALID_RESULT.MALFORMED_RESULT",
    "INTERRUPTED": "INTERRUPTED.UNSPECIFIED",
    "INVALID_STATE": "INVALID_STATE.UNSPECIFIED",
    "UNKNOWN": "UNKNOWN.UNSPECIFIED",
    "INTERNAL_ERROR": "UNKNOWN.UNSPECIFIED",
}

# Ordered; the first match wins. Matched against the redacted failure text of a harness result.
_MODEL_PATTERNS: tuple[tuple[re.Pattern[str], FailureReason], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), reason)
    for pattern, reason in (
        (r"no model api key|missing api key|api key (is )?(not set|missing)", R.MISSING_API_KEY),
        (
            r"quota|budget|insufficient (credit|funds)|payment required|\bHTTP 402\b|\b402\b",
            R.QUOTA_EXHAUSTED,
        ),
        (r"rate[ _-]?limit|too many requests|\bHTTP 429\b|\b429\b", R.RATE_LIMIT),
        (
            r"model[ _-]?not[ _-]?found|unknown model|invalid model|no such model|"
            r"providermodelnotfound|does not exist.*model|model.*does not exist",
            R.INVALID_MODEL,
        ),
        (
            r"unauthori[sz]ed|invalid[ _-]?api[ _-]?key|incorrect api key|authentication|forbidden|"
            r"\bHTTP 40[13]\b|\b40[13]\b",
            R.AUTH,
        ),
        (
            r"\bHTTP 5\d\d\b|\b50[0-4]\b|overloaded|unavailable|temporar|timed? ?out|econnreset|"
            r"connection (reset|refused|closed)|unexpected server error|type validation failed|"
            r"bad gateway|service error|network",
            R.PROVIDER_UNAVAILABLE,
        ),
    )
)
_OOM_PATTERN = re.compile(r"oom[_ -]?kill|out of memory|sandbox status: OOM", re.IGNORECASE)
OOM_EXIT_CODE = 137  # 128 + SIGKILL: what the kernel's OOM killer leaves behind
_SANDBOX_TAG = re.compile(r"sandbox \[(?P<category>[A-Z_]+)\]")
_FORBIDDEN_PATH_RULES = ("forbidden", "change_path", "changed_path")


# ----- the failure value --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """One attempt of a retryable step (kept in the run record and audited)."""

    step: str
    attempt: int
    outcome: str  # "succeeded" | "failed"
    category: str | None = None
    reason: str | None = None
    retryable: bool = False
    delay_seconds: float = 0.0
    message: str = ""
    # True when another attempt of the same step follows this failed one.
    will_retry: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "attempt": self.attempt,
            "outcome": self.outcome,
            "category": self.category,
            "reason": self.reason,
            "retryable": self.retryable,
            "delay_seconds": round(self.delay_seconds, 3),
            "will_retry": self.will_retry,
            "message": self.message,
        }


@dataclass(eq=False)  # exceptions must stay hashable and compared by identity
class EngineeringFailure(Exception):  # noqa: N818 - the name states what it is
    category: EngineeringCategory
    reason: FailureReason
    retryable: bool
    step: str
    message: str
    recommended_action: RecommendedAction
    # Redacted; sizes are limited. Never holds credentials, headers or full environments.
    diagnostics: dict[str, Any] = field(default_factory=dict)
    # The original exception's type name (or the kind of result), nothing else.
    cause: str | None = None
    retry_key: str | None = None
    rule_id: str | None = None
    # The category string the failing layer used (``GIT_CONFLICT``, ``VALIDATION_FAILED``, ...).
    source_category: str | None = None
    attempts: list[AttemptRecord] = field(default_factory=list)
    retries_exhausted: bool = False

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)

    def __str__(self) -> str:
        return self.message

    @property
    def needs_human_intervention(self) -> bool:
        """True when nothing automatic will fix this (non-retryable, or retries ran out)."""
        return self.recommended_action is not RecommendedAction.RETRY or self.retries_exhausted

    @property
    def full_rule_id(self) -> str:
        return f"{self.category.value}.{self.reason.value}"

    def escalated(
        self,
        *,
        exhausted: bool,
        attempts: list[AttemptRecord],
        action: RecommendedAction | None = None,
    ) -> EngineeringFailure:
        """The same failure after the retry executor stopped: escalate to a human."""
        if action is None:
            action = (
                RecommendedAction.HUMAN_INTERVENTION
                if exhausted and self.recommended_action is RecommendedAction.RETRY
                else self.recommended_action
            )
        return EngineeringFailure(
            category=self.category,
            reason=self.reason,
            retryable=self.retryable,
            step=self.step,
            message=self.message,
            recommended_action=action,
            diagnostics=dict(self.diagnostics),
            cause=self.cause,
            retry_key=self.retry_key,
            rule_id=self.rule_id,
            source_category=self.source_category,
            attempts=attempts,
            retries_exhausted=exhausted,
        )

    def summary(self) -> dict[str, Any]:
        """JSON-safe description for records (no cause chain, no traceback)."""
        return {
            "category": self.category.value,
            "reason": self.reason.value,
            "retryable": self.retryable,
            "step": self.step,
            "message": self.message,
            "recommended_action": self.recommended_action.value,
            "needs_human_intervention": self.needs_human_intervention,
            "retries_exhausted": self.retries_exhausted,
            "cause": self.cause,
            "rule_id": self.rule_id,
            "source_category": self.source_category,
            "diagnostics": self.diagnostics,
            "attempts": [a.as_dict() for a in self.attempts],
        }


# ----- classification -----------------------------------------------------------------------


def classify(
    subject: BaseException | CodingResult | EngineeringFailure,
    step: str,
    *,
    scrub: Scrubber = redact_secrets,
) -> EngineeringFailure:
    """Map an exception or a failed harness result onto the taxonomy. Pure and total."""
    if isinstance(subject, EngineeringFailure):
        return subject
    if isinstance(subject, CodingResult):
        return _from_result(subject, step, scrub)
    return _from_exception(subject, step, scrub)


def _build(
    rule: Rule,
    step: str,
    message: str,
    scrub: Scrubber,
    *,
    cause: str | None,
    source_category: str | None,
    diagnostics: Mapping[str, Any] | None = None,
    rule_id: str | None = None,
) -> EngineeringFailure:
    return EngineeringFailure(
        category=rule.category,
        reason=rule.reason,
        retryable=rule.retry_eligible,
        step=step,
        message=_clip(scrub(message), MAX_MESSAGE_CHARS),
        recommended_action=rule.action,
        diagnostics=_clean_details(diagnostics or {}, scrub),
        cause=cause,
        retry_key=rule.retry_key,
        rule_id=rule_id,
        source_category=source_category,
    )


def _from_exception(exc: BaseException, step: str, scrub: Scrubber) -> EngineeringFailure:
    kind = type(exc).__name__
    if isinstance(exc, KeyboardInterrupt | SystemExit):
        return _build(
            RULES["INTERRUPTED.UNSPECIFIED"],
            step,
            "the run was interrupted",
            scrub,
            cause=kind,
            source_category="INTERRUPTED",
        )
    if kind == "InvalidWorkflowTransitionError":
        return _build(
            RULES["INVALID_STATE.UNSPECIFIED"], step, str(exc), scrub, cause=kind,
            source_category="INVALID_STATE",
        )  # fmt: skip

    category = _category_string(exc)
    details = _details(exc)
    message = _message(exc)
    rule_id = _rule_id(exc, details)
    if kind == "PolicyViolationError" and category is None:  # the policy engine's own error
        category = "POLICY_VIOLATION"
    if category is None:
        return _build(
            UNKNOWN_RULE,
            step,
            f"unexpected {kind}",
            scrub,
            cause=kind,
            source_category=None,
            rule_id=rule_id,
        )
    rule = _rule_for_category(category, step, message, details, rule_id)
    return _build(
        rule,
        step,
        message,
        scrub,
        cause=kind,
        source_category=category,
        diagnostics=details,
        rule_id=rule_id,
    )


def _from_result(result: CodingResult, step: str, scrub: Scrubber) -> EngineeringFailure:
    """A harness result that did not succeed (or whose success cannot be believed)."""
    text = "\n".join(
        part for part in (result.failure_reason or "", result.stderr[-MAX_TAIL_CHARS:]) if part
    )
    category = result.failure_category.value if result.failure_category else "UNKNOWN"
    if result.status is CodingStatus.TIMEOUT:
        category = "TIMEOUT"
    elif result.status is CodingStatus.NO_CHANGES:
        category = "NO_CHANGES"
    rule = _rule_for_result_category(category, text, result)
    diagnostics: dict[str, Any] = {
        "harness_status": result.status.value,
        "harness_category": category,
        "exit_code": result.exit_code,
        "duration_seconds": round(result.duration_seconds, 3),
        "stdout_tail": result.stdout[-MAX_TAIL_CHARS:],
        "stderr_tail": result.stderr[-MAX_TAIL_CHARS:],
    }
    return _build(
        rule,
        step,
        f"the coding harness ended with {result.status.value}: {result.failure_reason}",
        scrub,
        cause="CodingResult",
        source_category=category,
        diagnostics=diagnostics,
    )


def _rule_for_result_category(category: str, text: str, result: CodingResult) -> Rule:
    if category == "TIMEOUT":
        return RULES["TIMEOUT.HARNESS_TIMEOUT"]
    if category == "MODEL_FAILURE":
        for pattern, reason in _MODEL_PATTERNS:
            if pattern.search(text):
                return RULES[f"MODEL_FAILURE.{reason.value}"]
        return RULES["MODEL_FAILURE.UNSPECIFIED"]
    if category in ("DOCKER_FAILURE", "COMMAND_FAILURE") and (
        _OOM_PATTERN.search(text) or result.exit_code == OOM_EXIT_CODE
    ):
        return RULES["DOCKER_FAILURE.OOM_KILLED"]
    if category == "DOCKER_FAILURE":
        tag = _SANDBOX_TAG.search(text)
        if tag and tag.group("category") in ("DOCKER_UNAVAILABLE", "IMAGE_NOT_FOUND"):
            return RULES[_SOURCE_CATEGORY_RULE[tag.group("category")]]
        return RULES["DOCKER_FAILURE.CONTAINER_CRASHED"]
    if category == "COMMAND_FAILURE" and _SANDBOX_TAG.search(text):
        return RULES["COMMAND_FAILURE.HARNESS_COMMAND_FAILING"]
    return RULES.get(_SOURCE_CATEGORY_RULE.get(category, ""), UNKNOWN_RULE)


def _rule_for_category(
    category: str, step: str, message: str, details: Mapping[str, Any], rule_id: str | None
) -> Rule:
    """Refine the source category with the step and the failing layer's own details."""
    if category == "INVALID_INPUT" and rule_id == "engineering.wrong_state":
        return RULES["INVALID_STATE.UNSPECIFIED"]
    if category == "VALIDATION_FAILED":
        if step == "setup":
            return RULES["COMMAND_FAILURE.SETUP_FAILING"]
        if step == "baseline":
            reason = "BASELINE_DIRTY" if "BASELINE_DIRTY" in message else "BASELINE_FAILING"
            return RULES[f"COMMAND_FAILURE.{reason}"]
        return RULES["COMMAND_FAILURE.POST_RUN_TESTS_FAILING"]
    if category == "GIT_COMMAND_FAILED" and step in ("clone", "branch"):
        return RULES["GIT_CONFLICT.CLONE_FAILED"]
    if category == "GIT_CONFLICT" and step not in ("push", "commit"):
        return RULES["GIT_CONFLICT.DIRTY_WORKSPACE"]
    if category == "TIMEOUT" and step == "harness":
        return RULES["TIMEOUT.HARNESS_TIMEOUT"]
    if category == "POLICY_VIOLATION":
        rid = rule_id or ""
        if any(token in rid for token in _FORBIDDEN_PATH_RULES) or "violations" in details:
            return RULES["POLICY_VIOLATION.FORBIDDEN_PATH"]
        if (
            "branch" in rid
            or "protected" in rid
            or (step == "push" and "branch" in message.lower())
        ):
            return RULES["POLICY_VIOLATION.PROTECTED_BRANCH"]
        if "integrity" in rid or "head_moved" in rid or "attachment_committed" in rid:
            return RULES["POLICY_VIOLATION.INTEGRITY"]
    return RULES.get(_SOURCE_CATEGORY_RULE.get(category, ""), UNKNOWN_RULE)


# ----- result consistency (the git state is the source of truth) -------------------------------


def check_result_consistency(
    result: CodingResult, git_changed: set[str] | frozenset[str], *, step: str = "harness"
) -> EngineeringFailure | None:
    """``INVALID_RESULT`` when a harness result contradicts itself or git; otherwise ``None``.

    Applies to results that claim success: a success with a non-zero exit code, or a
    changed-files list that differs from what git (the digest of the workspace) shows.
    """
    if result.status is not CodingStatus.SUCCESS:
        return None
    problems: list[str] = []
    diagnostics: dict[str, Any] = {}
    if result.exit_code not in (0, None):
        problems.append(f"the harness reported success with exit code {result.exit_code}")
        diagnostics["reported_exit_code"] = result.exit_code
    reported = {path.replace("\\", "/") for path in result.changed_files}
    git = {path.replace("\\", "/") for path in git_changed}
    if reported != git:
        missing = sorted(git - reported)[:MAX_DETAIL_ITEMS]
        extra = sorted(reported - git)[:MAX_DETAIL_ITEMS]
        problems.append(
            f"the reported changed files disagree with git (only in git: {missing}; "
            f"only reported: {extra})"
        )
        diagnostics["only_in_git"] = missing
        diagnostics["only_reported"] = extra
    if not problems:
        return None
    diagnostics["problems"] = problems
    return EngineeringFailure(
        category=EngineeringCategory.INVALID_RESULT,
        reason=FailureReason.INCONSISTENT_RESULT,
        retryable=True,
        step=step,
        message="; ".join(problems),
        recommended_action=RecommendedAction.HUMAN_INTERVENTION,
        diagnostics=diagnostics,
        cause="CodingResult",
        retry_key="INVALID_RESULT",
        source_category="INVALID_RESULT",
    )


# ----- helpers --------------------------------------------------------------------------------


def _category_string(exc: BaseException) -> str | None:
    value = getattr(exc, "category", None)
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _details(exc: BaseException) -> Mapping[str, Any]:
    details = getattr(exc, "details", None)
    return details if isinstance(details, Mapping) else {}


def _message(exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    return str(message) if isinstance(message, str) and message else str(exc)


def _rule_id(exc: BaseException, details: Mapping[str, Any]) -> str | None:
    value = getattr(exc, "rule_id", None) or details.get("rule_id")
    return str(value) if value else None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _clean_details(details: Mapping[str, Any], scrub: Scrubber) -> dict[str, Any]:
    """Redacted, JSON-safe, size-limited copy of ``details``."""

    def clean(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return _clip(scrub(value), MAX_TAIL_CHARS)
        if isinstance(value, bool | int | float) or value is None:
            return value
        if depth >= 3:
            return _clip(scrub(str(value)), 200)
        if isinstance(value, Mapping):
            return {str(k): clean(v, depth + 1) for k, v in list(value.items())[:MAX_DETAIL_ITEMS]}
        if isinstance(value, list | tuple | set | frozenset):
            return [clean(v, depth + 1) for v in list(value)[:MAX_DETAIL_ITEMS]]
        return _clip(scrub(str(value)), 200)

    return {str(k): clean(v) for k, v in list(details.items())[:MAX_DETAIL_ITEMS]}
