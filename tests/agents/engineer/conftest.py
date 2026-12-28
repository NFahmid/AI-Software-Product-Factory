from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gtaf_factory.agents.engineer.models import CodingResult, CodingStatus, CodingTask


def make_task(**overrides: Any) -> CodingTask:
    fields: dict[str, Any] = {
        "task_id": "task-1",
        "workflow_id": "wf-1",
        "story_id": "US-001",
        "design_id": "DES-001",
        "instructions": "Implement the story.",
        "acceptance_criteria": ["It works."],
        "design_spec_ref": "artefact:00000000-0000-0000-0000-000000000001@v1",
        "model": "some-model",
        "provider": "some-provider",
        "timeout_seconds": 60,
    }
    fields.update(overrides)
    return CodingTask(**fields)


def make_result(**overrides: Any) -> CodingResult:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "status": CodingStatus.SUCCESS,
        "started_at": now - timedelta(seconds=2),
        "ended_at": now,
        "duration_seconds": 2.0,
        "model": "some-model",
        "provider": "some-provider",
        "harness_name": "test",
    }
    fields.update(overrides)
    return CodingResult(**fields)


@pytest.fixture
def task() -> CodingTask:
    return make_task()
