"""The retry executor: policy-driven attempts, exponential backoff with jitter, a global cap, safe
resets, and no waiting in tests (the sleep and the random source are injected)."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from typing import Any

import pytest

from gtaf_factory.agents.engineer import retry as retry_module
from gtaf_factory.agents.engineer.failures import (
    AttemptRecord,
    EngineeringCategory,
    EngineeringFailure,
    RecommendedAction,
    classify,
)
from gtaf_factory.agents.engineer.retry import RetryBudget, RetryLog, run_with_retry
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitConflictError,
    NetworkError,
    RateLimitedError,
)
from gtaf_factory.policy_engine.models import RetrySpec


def spec(
    attempts: int = 3,
    *,
    base: float = 1.0,
    cap: float = 60.0,
    jitter: bool = False,
    after: bool = False,
) -> RetrySpec:
    return RetrySpec(
        max_attempts=attempts,
        backoff_base_seconds=base,
        backoff_factor=2.0,
        backoff_max_seconds=cap,
        jitter=jitter,
        honor_retry_after=after,
    )


class Harness:
    """Collects sleeps and attempts; ``flaky`` fails the first ``n`` calls with ``exc``."""

    def __init__(self, specs: RetrySpec | None = None, budget: int = 6) -> None:
        self.spec = specs
        self.sleeps: list[float] = []
        self.budget = RetryBudget(budget)
        self.log = RetryLog()
        self.seen: list[AttemptRecord] = []
        self.rng_value = 1.0

    def run(self, step: str, fn: Callable[[], Any], **kwargs: Any) -> Any:
        return run_with_retry(
            step,
            fn,
            specs=lambda failure, _step: self.spec if failure.retry_key else None,
            budget=self.budget,
            log=self.log,
            on_attempt=self.seen.append,
            sleep=self.sleeps.append,
            rng=lambda: self.rng_value,
            **kwargs,
        )


def flaky(times: int, exc: Callable[[], BaseException], result: Any = "ok") -> Callable[[], Any]:
    state = {"calls": 0}

    def fn() -> Any:
        state["calls"] += 1
        if state["calls"] <= times:
            raise exc()
        return result

    fn.state = state  # type: ignore[attr-defined]
    return fn


def test_success_on_the_first_attempt_does_not_sleep() -> None:
    h = Harness(spec())
    assert h.run("clone", lambda: 42) == 42
    assert h.sleeps == [] and h.log.retries == 0
    assert [a.outcome for a in h.log.attempts] == ["succeeded"]


def test_transient_failures_are_retried_until_the_fault_clears() -> None:
    h = Harness(spec(attempts=4))
    fn = flaky(2, lambda: RateLimitedError("slow down"))
    assert h.run("clone", fn) == "ok"
    assert fn.state["calls"] == 3  # type: ignore[attr-defined]
    assert h.sleeps == [1.0, 2.0]  # exponential: base 1, factor 2
    assert h.log.retries == 2 and h.budget.used == 2
    assert [(a.attempt, a.outcome) for a in h.log.attempts] == [
        (1, "failed"),
        (2, "failed"),
        (3, "succeeded"),
    ]
    failed = h.log.attempts[0]
    assert failed.category == EngineeringCategory.GITLAB_UNAVAILABLE.value
    assert failed.retryable and failed.will_retry and failed.delay_seconds == 1.0
    assert [a.outcome for a in h.seen] == ["failed", "failed", "succeeded"]  # observer saw all


def test_stops_at_max_attempts_and_escalates_with_the_full_history() -> None:
    h = Harness(spec(attempts=3))
    with pytest.raises(EngineeringFailure) as caught:
        h.run("clone", flaky(99, lambda: NetworkError("reset")))
    failure = caught.value
    assert failure.retries_exhausted and failure.needs_human_intervention
    assert failure.recommended_action is RecommendedAction.HUMAN_INTERVENTION
    assert [a.attempt for a in failure.attempts] == [1, 2, 3]
    assert failure.diagnostics["retry_stopped"].startswith("the retry policy's attempts")
    assert h.sleeps == [1.0, 2.0]  # no sleep after the last attempt


def test_backoff_is_capped() -> None:
    h = Harness(spec(attempts=6, cap=4.0), budget=10)
    with pytest.raises(EngineeringFailure):
        h.run("clone", flaky(99, lambda: NetworkError("x")))
    assert h.sleeps == [1.0, 2.0, 4.0, 4.0, 4.0]


def test_jitter_scales_the_delay_within_half_and_full() -> None:
    low = Harness(spec(attempts=3, jitter=True))
    low.rng_value = 0.0
    with pytest.raises(EngineeringFailure):
        low.run("clone", flaky(99, lambda: NetworkError("x")))
    assert low.sleeps == [0.5, 1.0]
    high = Harness(spec(attempts=3, jitter=True))
    high.rng_value = 1.0
    with pytest.raises(EngineeringFailure):
        high.run("clone", flaky(99, lambda: NetworkError("x")))
    assert high.sleeps == [1.0, 2.0]


def test_retry_after_is_honoured_when_the_policy_says_so() -> None:
    h = Harness(spec(attempts=3, after=True))
    assert h.run("clone", flaky(1, lambda: RateLimitedError("wait", retry_after=7))) == "ok"
    assert h.sleeps == [7.0]
    ignoring = Harness(spec(attempts=3, after=False))
    ignoring.run("clone", flaky(1, lambda: RateLimitedError("wait", retry_after=7)))
    assert ignoring.sleeps == [1.0]


@pytest.mark.parametrize(
    "exc",
    [
        lambda: AuthenticationFailedError("401"),  # auth: fix the config
        lambda: GitConflictError("non-fast-forward"),  # a rejected push is never retried
        lambda: RuntimeError("nobody planned for this"),  # unknown: never retried silently
    ],
)
def test_non_retryable_failures_stop_immediately(exc: Callable[[], BaseException]) -> None:
    h = Harness(spec(attempts=5))
    fn = flaky(99, exc)
    with pytest.raises(EngineeringFailure) as caught:
        h.run("push", fn)
    assert fn.state["calls"] == 1  # type: ignore[attr-defined]
    assert h.sleeps == [] and not caught.value.retries_exhausted
    assert len(caught.value.attempts) == 1 and caught.value.attempts[0].will_retry is False


def test_a_policy_with_one_attempt_means_no_retry_even_for_an_eligible_failure() -> None:
    h = Harness(spec(attempts=1))
    fn = flaky(99, lambda: NetworkError("x"))
    with pytest.raises(EngineeringFailure):
        h.run("clone", fn)
    assert fn.state["calls"] == 1  # type: ignore[attr-defined]


def test_no_spec_means_no_retry() -> None:
    h = Harness(None)
    with pytest.raises(EngineeringFailure):
        h.run("clone", flaky(99, lambda: NetworkError("x")))
    assert h.sleeps == []


def test_the_global_budget_is_shared_across_steps() -> None:
    h = Harness(spec(attempts=5), budget=3)
    h.run("clone", flaky(2, lambda: NetworkError("x")))  # uses 2 of 3
    assert h.budget.remaining == 1
    with pytest.raises(EngineeringFailure) as caught:
        h.run("push", flaky(99, lambda: NetworkError("x")))  # one more retry, then the cap
    assert caught.value.retries_exhausted
    assert "global retry budget" in caught.value.diagnostics["retry_stopped"]
    assert h.budget.used == 3 and h.log.retries == 3


def test_an_empty_budget_allows_no_retry_at_all() -> None:
    h = Harness(spec(attempts=5), budget=0)
    fn = flaky(99, lambda: NetworkError("x"))
    with pytest.raises(EngineeringFailure):
        h.run("clone", fn)
    assert fn.state["calls"] == 1  # type: ignore[attr-defined]


def test_the_workspace_is_reset_before_every_retry() -> None:
    h = Harness(spec(attempts=4))
    order: list[str] = []
    state = {"n": 0}

    def fn() -> str:
        state["n"] += 1
        order.append(f"attempt{state['n']}")
        if state["n"] < 3:
            raise NetworkError("x")
        return "ok"

    def reset(failure: EngineeringFailure) -> bool:
        order.append("reset")
        return True

    assert h.run("harness", fn, reset=reset) == "ok"
    assert order == ["attempt1", "reset", "attempt2", "reset", "attempt3"]


@pytest.mark.parametrize("reset", [lambda f: False, lambda f: 1 / 0], ids=["unsafe", "raises"])
def test_an_unsafe_reset_stops_retrying_and_calls_a_human(reset: Callable[..., Any]) -> None:
    h = Harness(spec(attempts=4))
    fn = flaky(99, lambda: NetworkError("x"))
    with pytest.raises(EngineeringFailure) as caught:
        h.run("harness", fn, reset=reset)
    assert fn.state["calls"] == 1  # type: ignore[attr-defined]
    assert caught.value.recommended_action is RecommendedAction.HUMAN_INTERVENTION
    assert caught.value.needs_human_intervention
    assert "clean state" in caught.value.diagnostics["retry_stopped"]
    assert h.sleeps == []


def test_reset_is_not_called_when_nothing_is_retried() -> None:
    h = Harness(spec(attempts=3))
    calls: list[int] = []

    def reset(failure: EngineeringFailure) -> bool:
        calls.append(1)
        return True

    with pytest.raises(EngineeringFailure):
        h.run("push", flaky(99, lambda: AuthenticationFailedError("x")), reset=reset)
    assert calls == []


def test_a_failure_raised_by_the_step_itself_is_classified_the_same_way() -> None:
    h = Harness(spec(attempts=3))

    def fn() -> None:
        raise classify(NetworkError("x"), "harness")  # e.g. a failed CodingResult, converted

    with pytest.raises(EngineeringFailure) as caught:
        h.run("harness", fn)
    assert caught.value.retries_exhausted and len(caught.value.attempts) == 3


def test_interrupts_are_never_caught() -> None:
    h = Harness(spec(attempts=5))
    with pytest.raises(KeyboardInterrupt):
        h.run("clone", flaky(99, lambda: KeyboardInterrupt()))
    assert h.sleeps == [] and h.log.attempts == []


def test_a_broken_observer_cannot_change_the_outcome() -> None:
    h = Harness(spec(attempts=3))

    def boom(record: AttemptRecord) -> None:
        raise RuntimeError("observer bug")

    result = run_with_retry(
        "clone",
        flaky(1, lambda: NetworkError("x")),
        specs=lambda f, s: h.spec,
        budget=h.budget,
        log=h.log,
        on_attempt=boom,
        sleep=h.sleeps.append,
        rng=lambda: 1.0,
    )
    assert result == "ok" and h.log.retries == 1


def test_retries_are_not_correction_iterations() -> None:
    """The executor knows nothing about the workflow's ``iteration_count``."""
    tree = ast.parse(inspect.getsource(retry_module))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "iteration_count" not in names and "Workflow" not in names
