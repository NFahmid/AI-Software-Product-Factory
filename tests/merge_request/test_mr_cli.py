"""``factory mr address`` reports the round it started (found live: it crashed after committing)."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from gtaf_factory.cli import mr_cmd
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService
from tests.merge_request.lifecycle_support import FakeMrGitLab, awaiting_world, discussion, note


def test_address_prints_the_round_after_its_session_closed(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = awaiting_world(db)
    gl = FakeMrGitLab()
    gl.discussions = [discussion("aaaaaaaa", note(1, "Rename this"))]
    MrLifecycleService(db, lambda _wid: gl).sync(world.workflow_id)
    workflow_id = world.workflow_id

    @contextmanager
    def session():  # noqa: ANN202 - like default_session: closed (objects detached) on exit
        try:
            yield db
        finally:
            db.expunge_all()

    monkeypatch.setattr(mr_cmd, "default_session", session)
    result = CliRunner().invoke(
        mr_cmd.mr_app, ["address", str(workflow_id), "--actor", "dana@example.com"]
    )
    assert result.exit_code == 0, result.output
    assert "Revision round 1 started" in result.output and str(workflow_id)[:8] in result.output
    from gtaf_factory.database.models.workflow import Workflow

    assert db.get(Workflow, workflow_id).current_state is WorkflowState.CHANGES_REQUIRED
