"""One classifier and one retry plan for temporary failures (``gtaf_factory.orchestrator.transient``)."""

from __future__ import annotations

import pytest

from gtaf_factory.orchestrator.transient import (
    DEFAULT_STAGE_RETRY,
    FailureKind,
    TransientRetry,
    classify,
    is_transient,
    stage_retry_spec,
)
from gtaf_factory.policy_engine import PolicyEngine


@pytest.mark.parametrize(
    ("category", "kind"),
    [
        ("NETWORK_ERROR", FailureKind.TRANSIENT),
        ("TIMEOUT", FailureKind.TRANSIENT),
        ("RATE_LIMITED", FailureKind.TRANSIENT),
        ("LLM_API_ERROR", FailureKind.TRANSIENT),
        ("DOCKER_UNAVAILABLE", FailureKind.TRANSIENT),
        ("TRANSIENT", FailureKind.TRANSIENT),
        ("GITLAB_AUTH_FAILURE", FailureKind.INFRASTRUCTURE),
        ("PERMISSION_DENIED", FailureKind.INFRASTRUCTURE),
        ("REPOSITORY_NOT_FOUND", FailureKind.INFRASTRUCTURE),
        ("IMAGE_NOT_FOUND", FailureKind.INFRASTRUCTURE),
        ("POLICY_VIOLATION", FailureKind.POLICY),
        ("HEAD_MISMATCH", FailureKind.POLICY),
        ("CI_GATE_NOT_PASSED", FailureKind.POLICY),
        ("SCHEMA_VALIDATION", FailureKind.AGENT),
        ("INVALID_OUTPUT", FailureKind.AGENT),
        ("NO_CHANGES", FailureKind.AGENT),
        (None, FailureKind.AGENT),
    ],
)
def test_each_category_has_one_kind(category: str | None, kind: FailureKind) -> None:
    assert classify(category) is kind


def test_the_callers_own_verdict_wins_over_the_name() -> None:
    # A provider error for a rejected key is not temporary, one for a 503 is.
    assert classify("LLM_API_ERROR", transient=False) is FailureKind.INFRASTRUCTURE
    assert classify("GIT_COMMAND_FAILED", transient=True) is FailureKind.TRANSIENT
    assert is_transient("ReviewFailureCategory.TIMEOUT")  # enum reprs are understood


def test_the_policy_lists_the_stage_plan(policy: PolicyEngine) -> None:
    spec = stage_retry_spec(policy)

    assert spec.max_attempts == 4
    assert (spec.backoff_base_seconds, spec.backoff_factor) == (10.0, 3.0)
    assert spec.backoff_max_seconds == 120.0


def test_a_policy_without_the_entry_gets_the_built_in_plan() -> None:
    class OldPolicy:
        class retry:  # noqa: N801 - mimics the attribute path of the real model
            class retries:  # noqa: N801
                by_category: dict = {}

    assert stage_retry_spec(OldPolicy()) == DEFAULT_STAGE_RETRY


def test_the_plan_waits_longer_each_time_then_says_stop() -> None:
    plan = TransientRetry(DEFAULT_STAGE_RETRY, rng=lambda: 1.0)

    delays = [plan.next_delay(n) for n in range(1, 5)]

    assert delays == [10.0, 30.0, 90.0, None]


def test_waiting_asks_for_the_network_first_and_never_fails_on_it() -> None:
    calls: list[str] = []
    slept: list[float] = []

    def broken_wait(what: str) -> bool:
        calls.append(what)
        raise RuntimeError("probe crashed")

    plan = TransientRetry(DEFAULT_STAGE_RETRY, sleep=slept.append, network_wait=broken_wait)
    plan.wait(12.5, "the diff download")

    assert calls == ["the diff download"] and slept == [12.5]


@pytest.fixture(scope="module")
def policy() -> PolicyEngine:
    return PolicyEngine.from_directory()
