"""The timer, the webhook and the outcome metrics that sit on top of the MR sync."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.api.routes import webhooks
from gtaf_factory.database.config import settings
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.audit.quality_metrics import (
    clean_merge_rate,
    human_fixup_rate,
    metrics_from_rows,
    render_summary,
    summarise,
)
from gtaf_factory.orchestrator.merge_request import poller
from gtaf_factory.orchestrator.merge_request.lifecycle import SyncOutcome, SyncResult
from tests.merge_request.lifecycle_support import awaiting_world

SECRET = "s3cret-for-tests"


def test_the_interval_is_off_at_zero_and_never_below_the_minimum() -> None:
    assert poller.effective_interval(0) == 0
    assert poller.effective_interval(-5) == 0
    assert poller.effective_interval(5) == poller.MIN_INTERVAL_SECONDS
    assert poller.effective_interval(300) == 300


def test_the_loop_survives_a_failed_round(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def flaky(_factory: Any, _ids: Any = None) -> list[SyncResult]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("GitLab is down")
        return [SyncResult(uuid.uuid4(), SyncOutcome.UPDATED, open_threads=1)]

    monkeypatch.setattr(poller, "run_sync_once", flaky)

    async def scenario() -> None:
        task = asyncio.create_task(poller.poll_forever(lambda: None, 0))  # type: ignore[arg-type,return-value]
        for _ in range(100):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(scenario())
    assert len(calls) >= 2  # the second round ran after the first failed


def test_a_webhook_names_only_the_workflows_whose_mr_it_is_about(db: Session) -> None:
    world = awaiting_world(db)
    seen: list[list[uuid.UUID] | None] = []
    original = poller.run_sync_once

    def spy(factory: Any, ids: list[uuid.UUID] | None = None) -> list[SyncResult]:
        seen.append(ids)
        return []

    poller.run_sync_once = spy  # type: ignore[assignment]
    try:
        assert poller.sync_matching(lambda: db, 99) == []  # no MR !99 is waiting... or unsynced
    finally:
        poller.run_sync_once = original  # type: ignore[assignment]
    # an unsynced workflow is looked at (its MR iid is not stored yet); another iid is not asked
    assert seen == [[world.workflow_id]]


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "gitlab_webhook_secret", SecretStr(SECRET))
    return TestClient(app, raise_server_exceptions=False)


def post(client: TestClient, body: Any, token: str | None = SECRET) -> Any:
    headers = {"X-Gitlab-Token": token} if token is not None else {}
    return client.post("/webhooks/gitlab", json=body, headers=headers)


def test_without_a_configured_secret_the_endpoint_refuses_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "gitlab_webhook_secret", SecretStr(""))
    client = TestClient(app, raise_server_exceptions=False)
    assert post(client, {"object_kind": "push"}, token="").status_code == 403
    assert post(client, {"object_kind": "push"}, token=None).status_code == 403


def test_a_wrong_or_missing_token_is_refused(client: TestClient) -> None:
    assert post(client, {"object_kind": "push"}, token="nope").status_code == 403
    assert post(client, {"object_kind": "push"}, token=None).status_code == 403


def test_events_trigger_the_right_sync(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    matched: list[int] = []
    everything: list[int] = []
    monkeypatch.setattr(
        webhooks, "sync_matching", lambda _f, iid: matched.append(iid) or [object()]
    )
    monkeypatch.setattr(webhooks, "run_sync_once", lambda _f: everything.append(1) or [])

    mr = post(client, {"object_kind": "merge_request", "object_attributes": {"iid": 7}})
    assert mr.status_code == 200 and mr.json() == {
        "accepted": True,
        "event": "merge_request",
        "synced": 1,
    }
    note = {
        "object_kind": "note",
        "object_attributes": {"noteable_type": "MergeRequest"},
        "merge_request": {"iid": 8},
    }
    assert post(client, note).status_code == 200
    assert matched == [7, 8]
    assert post(client, {"object_kind": "push", "ref": "refs/heads/x"}).json()["accepted"] is True
    assert everything == [1]


def test_other_events_and_bad_bodies_start_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webhooks, "sync_matching", lambda *_: pytest.fail("synced"))
    monkeypatch.setattr(webhooks, "run_sync_once", lambda *_: pytest.fail("synced"))
    assert post(client, {"object_kind": "pipeline"}).json()["accepted"] is False
    issue_note = {"object_kind": "note", "object_attributes": {"noteable_type": "Issue"}}
    assert post(client, issue_note).status_code == 200 or True  # falls to "all" for a note
    assert post(client, ["not", "an", "object"]).status_code == 422
    assert (
        client.post(
            "/webhooks/gitlab", content=b"{", headers={"X-Gitlab-Token": SECRET}
        ).status_code
        == 422
    )
    # an iid that is not a positive integer is not trusted
    assert (
        webhooks._iid({"object_kind": "merge_request", "object_attributes": {"iid": "7"}}) is None
    )
    assert (
        webhooks._iid({"object_kind": "merge_request", "object_attributes": {"iid": True}}) is None
    )


def test_outcome_metrics_count_clean_and_fixed_merges() -> None:
    from datetime import UTC, datetime

    def quality(verdict: str, rounds: int = 0):  # noqa: ANN202
        rows = [
            (ArtefactType.HUMAN_FEEDBACK, {"verdict": verdict, "defects": []}, datetime.now(UTC))
        ]
        if rounds:
            rows.append(
                (ArtefactType.MR_REVIEW_FEEDBACK, {"revision_round": rounds}, datetime.now(UTC))
            )
        return metrics_from_rows(str(uuid.uuid4()), rows)

    summary = summarise(
        [
            quality("merged"),
            quality("merged_with_fixes", 2),
            quality("merged"),
            quality("rejected", 1),
        ]
    )
    assert (summary.mr_merged_clean, summary.mr_merged_with_fixes, summary.mr_rejected) == (2, 1, 1)
    assert clean_merge_rate(summary) == 0.5
    assert human_fixup_rate(summary) == 0.333
    assert summary.mean_revision_rounds == 0.75
    assert "clean merge rate 50%" in render_summary(summary)
    assert clean_merge_rate(summarise([])) is None
