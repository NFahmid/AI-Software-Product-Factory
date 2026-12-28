from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory, failed_result
from tests.agents.engineer.conftest import make_result, make_task


def test_valid_task_defaults() -> None:
    task = make_task()
    assert task.iteration == 1
    assert task.previous_review_feedback == []
    assert task.validation_commands == []
    assert task.repository_metadata is None
    assert task.context_manifest_id is None


def test_task_carries_repository_metadata_and_manifest_id() -> None:
    task = make_task(
        repository_metadata={"name": "demo", "base_branch": "main", "languages": ["Python"]},
        context_manifest_id="3f2a",
    )
    assert task.repository_metadata is not None
    assert task.repository_metadata.languages == ["Python"]
    assert task.context_manifest_id == "3f2a"


def test_task_requires_a_design_reference_and_acceptance_criteria() -> None:
    with pytest.raises(ValidationError, match="design_spec_ref"):
        make_task(design_spec_ref="")
    with pytest.raises(ValidationError, match="acceptance_criteria"):
        make_task(acceptance_criteria=[])


def test_task_has_no_place_for_credentials_or_embedded_design_text() -> None:
    for field in ("api_key", "design_spec", "repository_instructions", "env"):
        with pytest.raises(ValidationError):
            make_task(**{field: "x"})


@pytest.mark.parametrize("timeout", [0, -1])
def test_task_rejects_non_positive_timeout(timeout: int) -> None:
    with pytest.raises(ValidationError):
        make_task(timeout_seconds=timeout)


def test_task_rejects_zero_iteration_and_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        make_task(iteration=0)
    with pytest.raises(ValidationError):
        make_task(api_key="x")


def test_valid_success_result() -> None:
    result = make_result(changed_files=["a.py"], input_tokens=10, estimated_cost_usd=0.01)
    assert result.succeeded
    assert result.failure_category is None


def test_failure_requires_category() -> None:
    with pytest.raises(ValidationError, match="failure_category"):
        make_result(status=CodingStatus.FAILED)


def test_success_must_not_carry_failure_info() -> None:
    with pytest.raises(ValidationError):
        make_result(failure_category=FailureCategory.UNKNOWN)
    with pytest.raises(ValidationError):
        make_result(failure_reason="boom")


def test_status_and_category_must_agree():
    for status, category in [
        (CodingStatus.TIMEOUT, FailureCategory.MODEL_FAILURE),
        (CodingStatus.NO_CHANGES, FailureCategory.TIMEOUT),
        (CodingStatus.FAILED, FailureCategory.TIMEOUT),
        (CodingStatus.FAILED, FailureCategory.NO_CHANGES),
    ]:
        with pytest.raises(ValidationError):
            make_result(status=status, failure_category=category)


def test_failed_with_any_other_category_is_valid() -> None:
    for category in (
        FailureCategory.MODEL_FAILURE,
        FailureCategory.INVALID_RESULT,
        FailureCategory.DOCKER_FAILURE,
        FailureCategory.COMMAND_FAILURE,
        FailureCategory.UNKNOWN,
    ):
        assert make_result(status=CodingStatus.FAILED, failure_category=category).status is (
            CodingStatus.FAILED
        )


def test_result_rejects_negative_numbers_and_naive_or_reversed_times() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        make_result(duration_seconds=-1)
    with pytest.raises(ValidationError):
        make_result(input_tokens=-1)
    with pytest.raises(ValidationError):
        make_result(started_at=datetime(2026, 1, 1))  # naive
    with pytest.raises(ValidationError, match="ended_at"):
        make_result(started_at=now, ended_at=now - timedelta(seconds=1))


def test_failed_result_helper_uses_task_model_and_provider() -> None:
    task = make_task()
    result = failed_result(
        task,
        harness_name="h",
        status=CodingStatus.TIMEOUT,
        category=FailureCategory.TIMEOUT,
        reason="too slow",
        exit_code=124,
    )
    assert (result.model, result.provider) == ("some-model", "some-provider")
    assert result.exit_code == 124
    assert result.failure_reason == "too slow"
