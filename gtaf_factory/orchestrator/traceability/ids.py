"""Orchestrator-assigned work-item ids (``US-007``, ``DS-007``).

The PM and Design agents used to write ``story_id`` and ``design_id`` themselves. They copied the
prompt's example, so every workflow on a project was ``US-001``: in MR titles, branch names and
commit subjects (audit of six Flutter merge requests). The orchestrator now owns these ids:

* a new story gets the next number of its project (``allocate``: one counter per project and kind,
  incremented under a row lock, so two workflows never get the same number);
* a revision of a story keeps the id its lineage already has;
* the design takes the story's number (``US-014`` -> ``DS-014``), so the two read as a pair.

Whatever the model wrote is overwritten before validation. The project is the repository the
workflow is pinned to (its repo profile, else its saved connection), so the numbering is per target
repository, not global.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.work_item_sequence import WorkItemSequence
from gtaf_factory.database.models.workflow import Workflow

STORY_KIND = "US"
DESIGN_KIND = "DS"
DEFAULT_PROJECT_KEY = "default"
_ID_RE = re.compile(r"^(?P<kind>[A-Z]+)-(?P<number>\d{3,})$")


def format_id(kind: str, number: int) -> str:
    """``("US", 7)`` -> ``"US-007"``; numbers above 999 simply grow (``US-1234``)."""
    if number < 1:
        raise ValueError(f"work item numbers start at 1, got {number}")
    return f"{kind}-{number:03d}"


def id_number(value: object) -> int | None:
    """The number of an id such as ``"US-014"``; ``None`` for anything else."""
    if not isinstance(value, str):
        return None
    match = _ID_RE.match(value)
    return int(match["number"]) if match else None


def project_key_for(db: Session, workflow: Workflow) -> str:
    """The repository a workflow's numbering belongs to.

    The pinned repo profile names it exactly; a workflow bound to a saved connection but not yet
    profiled uses the connection's project; anything else shares one ``default`` counter.
    """
    if workflow.repo_profile_id is not None:
        profile = db.get(RepoProfile, workflow.repo_profile_id)
        if profile is not None and profile.project_path:
            return profile.project_path
    if workflow.repo_connection_id is not None:
        connection = db.get(RepoConnection, workflow.repo_connection_id)
        if connection is not None and connection.project_path:
            return connection.project_path
    return DEFAULT_PROJECT_KEY


def allocate(db: Session, project_key: str, kind: str) -> int:
    """Hand out the next number for ``(project_key, kind)``.

    The row is created on first use, then locked (``SELECT ... FOR UPDATE``) and incremented in the
    caller's transaction: concurrent workflows on the same project are serialised, and a rolled-back
    attempt gives its number back. Stories stored before this counter existed count too, so a
    project's first allocated number never repeats one its history already used.
    """
    db.execute(
        insert(WorkItemSequence)
        .values(project_key=project_key, kind=kind, last_value=0)
        .on_conflict_do_nothing(index_elements=["project_key", "kind"])
    )
    row = db.execute(
        select(WorkItemSequence)
        .where(WorkItemSequence.project_key == project_key, WorkItemSequence.kind == kind)
        .with_for_update()
    ).scalar_one()
    used = _highest_story_number(db, project_key) if kind == STORY_KIND else 0
    row.last_value = max(row.last_value, used) + 1
    db.flush()
    return row.last_value


def _highest_story_number(db: Session, project_key: str) -> int:
    """The highest story number stored for this project's workflows (0 when there are none)."""
    rows = db.execute(
        select(Workflow, Artefact.content["story_id"].astext)
        .join(Artefact, Artefact.workflow_id == Workflow.workflow_id)
        .where(Artefact.type == ArtefactType.USER_STORY)
    ).all()
    return max(
        (
            id_number(story_id) or 0
            for workflow, story_id in rows
            if project_key_for(db, workflow) == project_key
        ),
        default=0,
    )


def _lineage_value(db: Session, artefact_id: uuid.UUID, field: str) -> str | None:
    """``field`` of the latest version of an artefact lineage, if it is a well-formed id."""
    row = db.execute(
        select(Artefact)
        .where(Artefact.artefact_id == artefact_id)
        .order_by(Artefact.version.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None or not isinstance(row.content, dict):
        return None
    value = row.content.get(field)
    return value if id_number(value) is not None else None


def assign_story_id(
    db: Session, workflow: Workflow, previous_story_artefact_id: uuid.UUID | None
) -> str:
    """The story id for this PM run: kept on a revision, else the project's next ``US-``."""
    if previous_story_artefact_id is not None:
        kept = _lineage_value(db, previous_story_artefact_id, "story_id")
        if kept is not None:
            return kept
    return format_id(STORY_KIND, allocate(db, project_key_for(db, workflow), STORY_KIND))


def design_id_for(story_id: object) -> str | None:
    """``"US-014"`` -> ``"DS-014"``; ``None`` when the story id is not a well-formed id."""
    number = id_number(story_id)
    return None if number is None else format_id(DESIGN_KIND, number)
