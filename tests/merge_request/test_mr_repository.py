"""The MR is read from the workflow's own repository, and another repository's merge request with
the same number is never taken for it."""

from __future__ import annotations

import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.mr_sync import MrSyncState
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.secret_store import MemorySecretStore, SecretKind
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.merge_request import gitlab_factory
from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService, SyncOutcome
from gtaf_factory.orchestrator.repo_connections.service import MissingCredentialsError
from tests.merge_request.lifecycle_support import FakeMrGitLab, awaiting_world

OTHER_URL = "https://gitlab.example.com/other/project/-/merge_requests/7"


@pytest.mark.parametrize(
    ("web_url", "branch"),
    [(OTHER_URL, None), (None, "ai-factory/US-999-1")],
    ids=["another project", "another branch"],
)
def test_a_merge_request_that_is_not_ours_changes_nothing(
    db: Session, web_url: str | None, branch: str | None
) -> None:
    world = awaiting_world(db)
    gl = FakeMrGitLab()
    gl.state = "merged"  # believing it would end the workflow
    gl.web_url = web_url
    gl.source_branch = branch or gl.source_branch
    result = MrLifecycleService(db, lambda _wid: gl).sync(world.workflow_id)
    assert result.outcome is SyncOutcome.ERROR and "not the one" in result.detail
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW
    assert not [
        a
        for a in ArtefactService(db).get_for_workflow(world.workflow_id)
        if a.type is ArtefactType.HUMAN_FEEDBACK
    ]
    state = db.get(MrSyncState, world.workflow_id)
    assert state.mr_state is None and "not the one" in state.last_error


def test_unusable_repository_settings_are_stored_as_the_reason(db: Session) -> None:
    world = awaiting_world(db)

    def broken(_wid):  # noqa: ANN001, ANN202
        raise MissingCredentialsError("no saved gitlab read token for 'other'")

    result = MrLifecycleService(db, broken).sync(world.workflow_id)
    assert result.outcome is SyncOutcome.ERROR and "no saved gitlab read token" in result.detail
    assert "repository settings" in db.get(MrSyncState, world.workflow_id).last_error


def connect(db: Session) -> RepoConnection:
    row = RepoConnection(
        label="second",
        gitlab_url="https://gitlab.example.com",
        project_path="other/project",
        base_branch="dev",
        bot_name="bot",
        bot_email="bot@example.com",
        created_by="tests@example.com",
    )
    db.add(row)
    db.flush()
    return row


def test_a_workflow_is_read_with_its_own_connection_and_tokens(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = awaiting_world(db)
    connection = connect(db)
    world.workflow.repo_connection_id = connection.connection_id
    db.flush()
    store = MemorySecretStore()
    monkeypatch.setattr(gitlab_factory, "_store", lambda: store)
    # no tokens saved: an error, never another repository's settings
    with pytest.raises(MissingCredentialsError):
        gitlab_factory.workflow_settings(db, world.workflow_id)
    for kind in (SecretKind.GITLAB_READ, SecretKind.GITLAB_WRITE, SecretKind.GITLAB_MR):
        store.set(connection.connection_id, kind, SecretStr(f"made-up-{kind.value}"))
    settings = gitlab_factory.workflow_settings(db, world.workflow_id)
    assert settings.gitlab_target_project == "other/project"
    assert (
        settings.gitlab_read_token.get_secret_value() == f"made-up-{SecretKind.GITLAB_READ.value}"
    )


def test_a_workflow_without_a_connection_uses_env(db: Session) -> None:
    from gtaf_factory.integrations.gitlab.config import GitLabSettings

    world = awaiting_world(db)
    settings = gitlab_factory.workflow_settings(db, world.workflow_id)
    assert settings.gitlab_target_project == GitLabSettings().gitlab_target_project
