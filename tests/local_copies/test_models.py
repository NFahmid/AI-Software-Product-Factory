"""The ``local_copies`` and ``local_copy_versions`` tables (LC-70, LC-71)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    AuditActorType,
    AuditEvent,
    AuditEventType,
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
    RepoConnection,
)
from tests.local_copies.conftest import make_workflow

HOST = "test-host"


def make_copy(db: Session, **overrides: object) -> LocalCopy:
    values: dict[str, object] = {
        "host": HOST,
        "gitlab_url": "https://gitlab.example.com",
        "project_path": "group/proj",
        "base_branch": "main",
        "folder": "proj--main-0a1b2c3d",
    }
    values.update(overrides)
    copy = LocalCopy(**values)
    db.add(copy)
    db.flush()
    return copy


def make_version(db: Session, copy: LocalCopy, workflow_id: uuid.UUID) -> LocalCopyVersion:
    version = LocalCopyVersion(
        copy_id=copy.copy_id,
        workflow_id=workflow_id,
        story_id="US-001",
        story_title="Reading schedule",
        branch="ai-factory/US-001-reading-schedule",
    )
    db.add(version)
    db.flush()
    return version


def test_a_copy_and_its_version_round_trip(db: Session) -> None:
    workflow = make_workflow(db)
    copy = make_copy(db)
    version = make_version(db, copy, workflow.workflow_id)
    db.refresh(copy)
    db.refresh(version)
    assert copy.status is LocalCopyStatus.ACTIVE
    assert copy.created_at is not None and copy.last_used_at is not None
    assert copy.deleted_at is None and copy.repo_connection_id is None
    assert version.status is LocalVersionStatus.IN_PROGRESS
    assert version.iterations == []
    assert version.decided_at is None and version.final_sha is None


def test_iterations_persist_as_json(db: Session) -> None:
    copy = make_copy(db)
    version = make_version(db, copy, make_workflow(db).workflow_id)
    entry = {"iteration": 1, "commit_sha": "a" * 40, "ref": "refs/factory/x/iter-1", "run_id": "r1"}
    version.iterations = [entry]
    db.flush()
    db.refresh(version)
    assert version.iterations == [entry]


def test_a_workflow_has_one_version(db: Session) -> None:
    workflow = make_workflow(db)
    copy = make_copy(db)
    make_version(db, copy, workflow.workflow_id)
    with pytest.raises(IntegrityError):
        make_version(db, copy, workflow.workflow_id)


def test_a_copy_is_unique_per_host_repository_and_branch(db: Session) -> None:
    make_copy(db)
    with pytest.raises(IntegrityError):
        make_copy(db, folder="another-folder")


def test_the_same_repository_can_have_a_copy_on_another_host_or_branch(db: Session) -> None:
    make_copy(db)
    make_copy(db, host="other-host")
    make_copy(db, base_branch="develop", folder="proj--develop-0a1b2c3d")


def test_a_folder_is_unique_per_host(db: Session) -> None:
    make_copy(db)
    with pytest.raises(IntegrityError):
        make_copy(db, base_branch="develop")


def test_a_version_needs_an_existing_copy_and_workflow(db: Session) -> None:
    workflow = make_workflow(db)
    with pytest.raises(IntegrityError):
        db.add(
            LocalCopyVersion(
                copy_id=uuid.uuid4(),
                workflow_id=workflow.workflow_id,
                story_id="US-001",
                story_title="t",
                branch="b",
            )
        )
        db.flush()


def test_deleting_the_connection_keeps_the_copy(db: Session) -> None:
    connection = RepoConnection(
        label="demo",
        gitlab_url="https://gitlab.example.com",
        project_path="group/proj",
        base_branch="main",
        bot_name="bot",
        bot_email="bot@example.invalid",
        created_by="tester",
    )
    db.add(connection)
    db.flush()
    copy = make_copy(db, repo_connection_id=connection.connection_id)
    db.delete(connection)
    db.flush()
    db.refresh(copy)
    assert copy.repo_connection_id is None  # ON DELETE SET NULL


@pytest.mark.parametrize(
    "event_type",
    [
        AuditEventType.LOCAL_COPY_SYNCED,
        AuditEventType.LOCAL_VERSION_SAVED,
        AuditEventType.LOCAL_VERSION_DISCARDED,
        AuditEventType.LOCAL_VERSION_DELETED,
    ],
)
def test_the_audit_event_types_can_be_recorded(db: Session, event_type: AuditEventType) -> None:
    workflow = make_workflow(db)
    db.add(
        AuditEvent(
            workflow_id=workflow.workflow_id,
            event_type=event_type,
            actor_type=AuditActorType.SYSTEM,
            event_metadata={"version": "x"},
        )
    )
    db.flush()
