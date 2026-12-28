"""The words of a workflow's story and of the request it came from.

Checks that ask what a change is *about* (the helper-bypass check, the investigation) read these
words. Empty when they cannot be read: such a check then has less to go on, it never fails.
"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import attachment_words

logger = get_logger(__name__)


def request_text(db: Session, workflow_id: uuid.UUID) -> str:
    """The latest story's title, wants and criteria, the request's title and description, and
    what its attached files say."""
    parts: list[str] = []
    try:
        artefacts = ArtefactService(db)
        stories = [
            a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.USER_STORY
        ]
        for ref in stories[-1:]:
            story = artefacts.get_latest_version(ref.artefact_id).content
            parts += [str(story.get(k) or "") for k in ("title", "i_want", "so_that")]
            parts += [str(c) for c in story.get("acceptance_criteria") or []]
            for research_id in (story.get("source_research_ids") or [])[:1]:
                try:
                    research = artefacts.get_latest_version(uuid.UUID(str(research_id))).content
                except (ValueError, LookupError):
                    continue
                parts += [str(research.get(k) or "") for k in ("title", "description", "problem")]
        parts += attachment_words(db, workflow_id)
    except Exception:  # noqa: BLE001 - callers degrade to "no text", never fail
        logger.warning("could not read the story and request text", exc_info=True)
    return "\n".join(p for p in parts if p)


__all__ = ["request_text"]
