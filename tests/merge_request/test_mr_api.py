"""The merge request review endpoints: a person asks for a revision round, anyone reads the state."""

from __future__ import annotations

import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.database.session import get_db
from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService
from tests.merge_request.lifecycle_support import (
    FakeMrGitLab,
    awaiting_world,
    discussion,
    note,
)

PERSON = {"X-Actor-Id": "dana.reviewer@example.com"}


@pytest.fixture()
def client(db: Session) -> Generator[TestClient, None, None]:
    def override_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def test_the_threads_are_readable_after_a_sync_and_unsynced_says_so(
    client: TestClient, db: Session
) -> None:
    world = awaiting_world(db)
    url = f"/workflows/{world.workflow_id}/mr-threads"
    assert client.get(url).json()["synced"] is False
    gl = FakeMrGitLab()
    gl.discussions = [discussion("aaaaaaaa", note(1, "Rename this"))]
    MrLifecycleService(db, lambda _wid: gl).sync(world.workflow_id)
    body = client.get(url).json()
    assert body["synced"] is True and body["mr_iid"] == 7
    assert [t["discussion_id"] for t in body["threads"]] == ["aaaaaaaa"]
    assert client.get(f"/workflows/{uuid.uuid4()}/mr-threads").status_code == 404


def test_a_person_can_start_a_round_once_and_a_second_ask_is_a_conflict(
    client: TestClient, db: Session
) -> None:
    world = awaiting_world(db)
    gl = FakeMrGitLab()
    gl.discussions = [discussion("aaaaaaaa", note(1, "Rename this"))]
    MrLifecycleService(db, lambda _wid: gl).sync(world.workflow_id)
    url = f"/workflows/{world.workflow_id}/address-mr-comments"
    response = client.post(url, json={}, headers=PERSON)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["current_state"] == WorkflowState.CHANGES_REQUIRED.value
    assert body["revision_round"] == 1 and body["thread_ids"] == ["aaaaaaaa"]
    assert client.post(url, json={}, headers=PERSON).status_code == 409


def test_an_unsynced_mr_is_a_conflict_that_names_the_next_step(
    client: TestClient, db: Session
) -> None:
    world = awaiting_world(db)
    response = client.post(
        f"/workflows/{world.workflow_id}/address-mr-comments", json={}, headers=PERSON
    )
    assert response.status_code == 409 and "Sync it first" in response.json()["detail"]
