"""Orchestrator-assigned work-item ids (orchestrator/traceability/ids.py)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.traceability.ids import (
    DEFAULT_PROJECT_KEY,
    allocate,
    assign_story_id,
    design_id_for,
    format_id,
    id_number,
    project_key_for,
)
from tests.review_loop.conftest import database_problem, db  # noqa: F401

pytestmark = pytest.mark.usefixtures("database_problem")


def _project() -> str:
    # Unique per test so the shared counter table never couples tests.
    return f"group/project-{uuid.uuid4().hex[:8]}"


def _workflow(db: Session, connection: RepoConnection | None = None) -> Workflow:  # noqa: F811
    workflow = Workflow(
        name="ids",
        created_by="tester",
        current_state=WorkflowState.NEW,
        repo_connection_id=None if connection is None else connection.connection_id,
    )
    db.add(workflow)
    db.flush()
    return workflow


def _connection(db: Session, project: str) -> RepoConnection:  # noqa: F811
    connection = RepoConnection(
        label=f"conn-{uuid.uuid4().hex[:6]}",
        gitlab_url="https://gitlab.example.com",
        project_path=project,
        base_branch="main",
        bot_name="bot",
        bot_email="bot@example.com",
        created_by="tester",
    )
    db.add(connection)
    db.flush()
    return connection


# -- pure helpers --------------------------------------------------------------------------------


def test_format_and_parse_ids() -> None:
    assert format_id("US", 7) == "US-007"
    assert format_id("US", 1234) == "US-1234"
    assert id_number("US-014") == 14
    assert id_number("US-14") is None
    assert id_number("story") is None
    assert id_number(None) is None
    with pytest.raises(ValueError):
        format_id("US", 0)


def test_design_id_pairs_with_the_story_number() -> None:
    assert design_id_for("US-014") == "DS-014"
    assert design_id_for("not-an-id") is None


# -- allocation ----------------------------------------------------------------------------------


def test_allocate_counts_per_project_and_kind(db: Session) -> None:  # noqa: F811
    first, second = _project(), _project()
    assert allocate(db, first, "US") == 1
    assert allocate(db, first, "US") == 2
    assert allocate(db, second, "US") == 1  # another project starts its own count
    assert allocate(db, first, "DS") == 1  # another kind too
    assert allocate(db, first, "US") == 3


def test_a_rolled_back_allocation_gives_its_number_back(db: Session) -> None:  # noqa: F811
    project = _project()
    assert allocate(db, project, "US") == 1
    savepoint = db.begin_nested()
    assert allocate(db, project, "US") == 2
    savepoint.rollback()
    assert allocate(db, project, "US") == 2


def test_project_key_prefers_the_saved_connection_then_default(db: Session) -> None:  # noqa: F811
    project = _project()
    bound = _workflow(db, _connection(db, project))
    loose = _workflow(db)
    assert project_key_for(db, bound) == project
    assert project_key_for(db, loose) == DEFAULT_PROJECT_KEY


def test_two_workflows_on_one_project_get_different_story_ids(db: Session) -> None:  # noqa: F811
    connection = _connection(db, _project())
    first = assign_story_id(db, _workflow(db, connection), None)
    second = assign_story_id(db, _workflow(db, connection), None)
    assert (first, second) == ("US-001", "US-002")


def test_a_revision_keeps_its_lineage_id(db: Session) -> None:  # noqa: F811
    connection = _connection(db, _project())
    workflow = _workflow(db, connection)
    story_id = assign_story_id(db, workflow, None)
    story = ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"story_id": story_id, "title": "t"},
        produced_by="pm_agent",
    )
    assert assign_story_id(db, workflow, story.artefact_id) == story_id
    # The counter did not move for the revision.
    assert assign_story_id(db, _workflow(db, connection), None) == "US-002"


def test_the_counter_starts_above_the_stories_the_project_already_has(
    db: Session,  # noqa: F811
) -> None:
    """Regression: a project with history got US-001 again, and the same title then gave the
    branch of an open merge request."""
    connection = _connection(db, _project())
    ArtefactService(db).create(
        workflow_id=_workflow(db, connection).workflow_id,
        type=ArtefactType.USER_STORY,
        content={"story_id": "US-007", "title": "t"},
        produced_by="pm_agent",
    )
    other = _connection(db, _project())

    assert assign_story_id(db, _workflow(db, connection), None) == "US-008"
    assert assign_story_id(db, _workflow(db, other), None) == "US-001"  # another repository
