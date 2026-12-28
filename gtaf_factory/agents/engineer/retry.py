"""One generic retry executor for the engineering steps.

``run_with_retry`` runs a step, classifies every failure with ``failures.classify`` and retries
only what the classification marks as eligible *and* the retry policy allows: the attempt
limit comes from ``policies/retry_policy.yaml`` (via a ``SpecProvider``), the backoff is
exponential with jitter, and one ``RetryBudget`` caps the retries of all steps together so a
run cannot start a retry storm. Unknown failures are never retried.

A failure that a lost connection can cause (GitLab unreachable, a timeout, a model call that
failed, an install that stalled) is first checked against the network: when the machine is
offline, ``network_wait`` blocks until it is online again and the step is simply run again. That
attempt is not counted, and it uses neither the attempt limit nor the retry budget, because the
network was at fault, not the step. When the machine is online the failure is handled as below.

Before each retry an optional ``reset`` puts the world back into a known state (discard the
failed attempt's partial changes, remove leftover containers). If it cannot do that safely,
retrying stops and the failure is escalated to a human rather than risking a half-written
state. Sleeping and randomness are injectable, so tests never wait.

Retries are not correction iterations: nothing here touches ``iteration_count``; the Reviewer
loop owns that counter.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

from gtaf_factory.agents.engineer.failures import (
    AttemptRecord,
    EngineeringFailure,
    RecommendedAction,
    Scrubber,
    classify,
    could_be_network,
)
from gtaf_factory.factory_common.redaction import redact_secrets

T = TypeVar("T")


class RetrySpecLike(Protocol):
    """The part of ``policy_engine.RetrySpec`` the executor needs."""

    max_attempts: int
    honor_retry_after: bool

    def delay(self, attempt: int, rng: float = 1.0) -> float: ...


# (failure, step) -> the spec for the failure's retry key, or None for "never retry".
SpecProvider = Callable[[EngineeringFailure, str], RetrySpecLike | None]
ResetFn = Callable[[EngineeringFailure], bool]
AttemptListener = Callable[[AttemptRecord], None]
# (step, failure) -> True when the machine was offline and is online again (run the step again).
NetworkWait = Callable[[str, EngineeringFailure], bool]


@dataclass
class RetryBudget:
    """Retries still allowed across *all* steps of one run (a global cap)."""

    limit: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def try_consume(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


@dataclass
class RetryLog:
    """Every attempt of every retryable step of a run, in order."""

    attempts: list[AttemptRecord] = field(default_factory=list)

    @property
    def retries(self) -> int:
        """How many attempts were retries (attempt number above 1)."""
        return sum(1 for a in self.attempts if a.attempt > 1)

    def for_step(self, step: str) -> list[AttemptRecord]:
        return [a for a in self.attempts if a.step == step]


@dataclass(frozen=True)
class _Decision:
    retry: bool
    spec: RetrySpecLike | None = None
    why_not: str = ""
    exhausted: bool = False
    unsafe_reset: bool = False


_UNSAFE_RESET = _Decision(
    False, why_not="a clean state for a retry was not possible", unsafe_reset=True
)


def run_with_retry(
    step: str,
    fn: Callable[[], T],
    *,
    specs: SpecProvider,
    budget: RetryBudget,
    log: RetryLog,
    reset: ResetFn | None = None,
    on_attempt: AttemptListener | None = None,
    network_wait: NetworkWait | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    scrub: Scrubber = redact_secrets,
) -> T:
    """Run ``fn``; retry what is eligible; raise ``EngineeringFailure`` when it cannot succeed.

    ``fn`` may raise any ``Exception``, or raise ``EngineeringFailure`` itself (for example for a
    failed harness result converted with ``classify``). ``KeyboardInterrupt`` and ``SystemExit``
    are never caught here.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - classified; interrupts are BaseException
            failure = classify(exc, step, scrub=scrub)
            # Ask about the network first: it only waits (and says True) when the machine really
            # was offline, so a failure with any other cause reaches the normal handling untouched
            # and the reset below is never run twice for one failure.
            network_back = (
                network_wait is not None
                and could_be_network(failure)
                and network_wait(step, failure)
            )
            if network_back and (reset is None or _reset_is_safe(reset, failure)):
                attempt -= 1  # the network's fault: this attempt does not count
                continue
            if network_back:
                decision = _UNSAFE_RESET
            else:
                decision = _decide(failure, step, attempt, specs, budget)
                if decision.retry and reset is not None and not _reset_is_safe(reset, failure):
                    decision = _UNSAFE_RESET
            delay = _delay(decision, failure, attempt, rng) if decision.retry else 0.0
            _emit(
                log,
                on_attempt,
                AttemptRecord(
                    step=step,
                    attempt=attempt,
                    outcome="failed",
                    category=failure.category.value,
                    reason=failure.reason.value,
                    retryable=failure.retryable,
                    delay_seconds=delay,
                    message=failure.message[:300],
                    will_retry=decision.retry,
                ),
            )
            if not decision.retry:
                # Keep the original exception as the cause: the failure report stores the traceback
                # (redacted) and, with ``from None``, an unclassified failure showed only this
                # wrapper, so nobody could tell what had actually gone wrong.
                raise _terminal(failure, log, step, decision) from exc
            sleep(delay)
            continue
        _emit(log, on_attempt, AttemptRecord(step=step, attempt=attempt, outcome="succeeded"))
        return result


def _decide(
    failure: EngineeringFailure,
    step: str,
    attempt: int,
    specs: SpecProvider,
    budget: RetryBudget,
) -> _Decision:
    if not failure.retryable or failure.retry_key is None:
        return _Decision(False, why_not="this kind of failure is not retried")
    spec = specs(failure, step)
    if spec is None or spec.max_attempts <= 1:
        return _Decision(False, why_not="the retry policy allows no retry for this failure")
    if attempt >= spec.max_attempts:
        return _Decision(False, why_not="the retry policy's attempts are used up", exhausted=True)
    if not budget.try_consume():
        return _Decision(False, why_not="the run's global retry budget is used up", exhausted=True)
    return _Decision(True, spec=spec)


def _reset_is_safe(reset: ResetFn, failure: EngineeringFailure) -> bool:
    try:
        return bool(reset(failure))
    except Exception:  # noqa: BLE001 - a reset that fails is a reset that is not safe
        return False


def _delay(
    decision: _Decision, failure: EngineeringFailure, attempt: int, rng: Callable[[], float]
) -> float:
    spec = decision.spec
    assert spec is not None
    hinted = failure.diagnostics.get("retry_after_seconds")
    if spec.honor_retry_after and isinstance(hinted, int | float) and hinted > 0:
        return float(hinted)
    return float(spec.delay(attempt - 1, rng()))


def _terminal(
    failure: EngineeringFailure, log: RetryLog, step: str, decision: _Decision
) -> EngineeringFailure:
    escalated = failure.escalated(
        exhausted=decision.exhausted,
        attempts=log.for_step(step),
        action=RecommendedAction.HUMAN_INTERVENTION if decision.unsafe_reset else None,
    )
    if decision.why_not:
        escalated.diagnostics["retry_stopped"] = decision.why_not
    return escalated


def _emit(log: RetryLog, listener: AttemptListener | None, record: AttemptRecord) -> None:
    log.attempts.append(record)
    if listener is not None:
        try:
            listener(record)
        except Exception:  # noqa: BLE001 - observing an attempt must never change its outcome
            pass
