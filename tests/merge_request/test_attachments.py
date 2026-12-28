"""The merge request of a request with files: they are named, never quoted."""

from __future__ import annotations

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.schemas.visual_review import MOCKUP_PURPOSE
from tests.merge_request.support import make_service, review_world

SECRET_WORDS = "Quarterly revenue targets"
SPEC = PreparedAttachment(
    "spec.md",
    AttachmentKind.TEXT,
    AttachmentPurpose.REFERENCE,
    "text/markdown",
    SECRET_WORDS.encode(),
)
MOCKUP = PreparedAttachment(
    "home.png",
    AttachmentKind.IMAGE,
    AttachmentPurpose.MOCKUP,
    "image/png",
    b"mockup",
    notes=f"A screen titled {SECRET_WORDS}.",
)
NOT_COMPARED = "Not compared with the built screens: the attached mockup(s) home.png."


def description(
    db: Session, *files: PreparedAttachment, compared_in: int | None = None, ok: bool = True
) -> str:
    world = review_world(db)
    if files:
        AttachmentService(db).add(world.workflow_id, files)
    if compared_in is not None:
        executions = AgentExecutionService(db)
        row = executions.start(
            world.workflow_id,
            "visual_review",
            run_metadata={
                "purpose": MOCKUP_PURPOSE,
                "iteration": compared_in,
                "mockups": ["home.png"],
            },
        )
        if ok:
            executions.complete(row)
        else:
            executions.fail(row, "no answer")
    db.commit()
    service, gitlab = make_service(db)
    service.create(world.workflow_id)
    return gitlab.create_calls[0]["description"]


def plain(text: str) -> str:
    return text.replace("\\", "")


def test_the_files_are_named_with_purpose_and_hash_and_never_quoted(db: Session) -> None:
    text = description(db, SPEC, MOCKUP)

    section = text.split("## Attached files")[1].split("## ")[0]
    assert "spec.md" in section and "reference" in section and SPEC.sha256[:12] in section
    assert "home.png" in section and "mockup" in section
    assert SECRET_WORDS not in text
    assert (
        text.index("## Feature") < text.index("## Attached files") < text.index("## Requirements")
    )


def test_without_files_the_description_has_no_such_section(db: Session) -> None:
    text = description(db)

    assert "Attached files" not in text and "mockup" not in text.lower()


def test_a_mockup_compared_with_this_iterations_screens_is_not_listed(db: Session) -> None:
    assert NOT_COMPARED not in plain(description(db, MOCKUP, compared_in=1))


def test_a_mockup_nothing_compared_is_listed_as_not_verified(db: Session) -> None:
    assert NOT_COMPARED in plain(description(db, MOCKUP))


def test_an_earlier_iterations_comparison_does_not_count(db: Session) -> None:
    assert NOT_COMPARED in plain(description(db, MOCKUP, compared_in=0))


def test_a_failed_comparison_does_not_count(db: Session) -> None:
    assert NOT_COMPARED in plain(description(db, MOCKUP, compared_in=1, ok=False))
