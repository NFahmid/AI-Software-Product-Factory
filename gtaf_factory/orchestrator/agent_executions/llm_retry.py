"""Bounded retry of one LLM call, shared by the PM and Design services (FR-19).

Provider failures are retried unless a retry cannot cure them: a rate limit, a timeout, a 5xx, a
connection error, an empty completion or an error of unknown kind. The attempts and the backoff
come from ``policies/retry_policy.yaml`` through the policy engine under the names
``RATE_LIMITED``, ``TIMEOUT`` and ``LLM_API_ERROR``. A rejected key (``LLMAuthenticationError``)
or a request the provider refuses (``LLMRequestRejectedError``) is never retried. A rate limit
with a ``Retry-After`` hint waits that long when the policy honours it; a hint above the policy's
longest backoff is not worth waiting for and ends the retries.

Each retry is recorded on the agent execution (``retry_count`` and a ``RETRY`` audit event naming
the category and attempt). The original exception is re-raised when the retries are used up, so
the caller decides how the run fails.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestRejectedError,
    LLMTimeoutError,
)
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.policy_engine import PolicyEngine

T = TypeVar("T")

#: Failures a retry cannot cure: a rejected key, and a request the provider refuses.
NOT_CURABLE = (LLMAuthenticationError, LLMRequestRejectedError)


def is_transient(exc: BaseException) -> bool:
    """Everything else (rate limit, timeout, 5xx, connection error, empty or unreadable answer,
    an error of unknown kind) is worth a bounded retry."""
    return not isinstance(exc, NOT_CURABLE)


def llm_failure_category(exc: BaseException) -> str:
    """The retry-policy name of a provider failure."""
    if isinstance(exc, LLMRateLimitError):
        return "RATE_LIMITED"
    if isinstance(exc, LLMTimeoutError):
        return "TIMEOUT"
    return "LLM_API_ERROR"


@dataclass
class LLMCallOutcome:
    """What the retries of one call came to (kept by the caller for its failure record)."""

    attempts: int = 0
    category: str | None = None
    retries_exhausted: bool = False


def call_with_retry(
    call: Callable[[], T],
    *,
    executions: AgentExecutionService,
    execution: AgentExecution,
    outcome: LLMCallOutcome,
    policy: PolicyEngine | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
) -> T:
    engine = policy or default_policy()
    failures = 0
    while True:
        outcome.attempts += 1
        try:
            return call()
        except LLMProviderError as exc:
            outcome.category = llm_failure_category(exc)
            if not is_transient(exc):
                raise
            spec = engine.retry_for(outcome.category)
            failures += 1
            delay = spec.delay(failures - 1, rng())
            if isinstance(exc, LLMRateLimitError) and exc.retry_after is not None:
                if spec.honor_retry_after:
                    if exc.retry_after > spec.backoff_max_seconds:
                        raise
                    delay = exc.retry_after
            if failures >= spec.max_attempts:
                outcome.retries_exhausted = True
                raise
            executions.record_retry(
                execution,
                attempt=failures,
                reason=f"{outcome.category}: {scrub(str(exc))}",
                details={
                    "category": outcome.category,
                    "max_attempts": spec.max_attempts,
                    "delay_seconds": delay,
                    "retry_after_seconds": getattr(exc, "retry_after", None),
                },
            )
            sleep(delay)
