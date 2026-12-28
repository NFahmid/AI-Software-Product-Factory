"""The Engineering context assembler builds the correction task from a stored review of either
schema version (the pure builder is tested in tests/agents/engineer/context/)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from tests.agents.engineer.context.test_feedback_review2 import store, v1_review, v2_review
from tests.test_engineer_context_assembler import World


@pytest.mark.parametrize("version", ["review/1", "review/2"])
def test_the_assembler_builds_the_correction_task_from_either_review_version(
    db: Session, tmp_path: Path, version: str
) -> None:
    world = World(db, WorkflowState.CHANGES_REQUIRED)
    store(world, v2_review() if version == "review/2" else v1_review())

    assembled = world.assembler()(world.workflow_id, 2, tmp_path)

    items = assembled.task.previous_review_feedback
    if version == "review/2":
        assert [i.split("]")[0] for i in items] == [
            "[criterion",
            "[blocking",
            "[test_gap",
            "[security",
        ]
        assert (
            "Review REV-001, iteration 1: decision changes_required." in assembled.task.instructions
        )
    else:
        assert items[0] == "[blocking] Missing null check on the reschedule date input."
    assert assembled.manifest.review is not None  # the manifest names the review it used
    assert assembled.manifest.template_version == "engineer-task-v13"
    assert not any("PRIVATE-REASONING" in i for i in items)
