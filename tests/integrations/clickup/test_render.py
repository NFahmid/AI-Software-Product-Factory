"""What the ClickUp description says, for a reader who does not follow the project."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.clickup.render import build_snapshot
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from tests.local_copies.conftest import make_workflow


def _add(db: Session, wf: Any, kind: ArtefactType, *versions: dict[str, Any]) -> None:
    """One record that was rewritten once per attempt (as the factory does for checks and reviews)."""
    service = ArtefactService(db)
    first = service.create(wf.workflow_id, kind, versions[0], produced_by="test")
    for content in versions[1:]:
        service.create_version(first.artefact_id, content, produced_by="test")
    db.commit()


def _run(db: Session, wf: Any, n: int, files: int) -> None:
    _add(
        db,
        wf,
        ArtefactType.ENGINEERING_RUN,
        {
            "iteration": n,
            "run_id": f"eng-{n}",
            "status": "SUCCEEDED",
            "diff_files": [{"additions": 10, "deletions": 1}] * files,
        },
    )


def _check(name: str, status: str, required: bool = True) -> dict[str, Any]:
    return {"name": name, "status": status, "required": required}


def three_attempt_workflow(db: Session) -> Any:
    wf = make_workflow(
        db,
        name="Notes on events",
        created_by="alex",
        current_state=WorkflowState.AWAITING_HUMAN_REVIEW,
    )
    db.commit()
    _add(
        db,
        wf,
        ArtefactType.USER_STORY,
        {
            "story_id": "US-001",
            "title": "Add personal notes to events",
            "as_a": "reader",
            "i_want": "to write a note",
            "so_that": "I can keep my thoughts",
            "acceptance_criteria": ["A note box is shown"],
        },
    )
    _add(
        db,
        wf,
        ArtefactType.MERGE_REQUEST,
        {"mr_url": "https://gitlab.example.com/g/r/-/merge_requests/63", "mr_iid": 63},
    )
    for n in (1, 2, 3):
        _run(db, wf, n, files=n)
    _add(
        db,
        wf,
        ArtefactType.CI_RESULT,
        {"iteration": 1, "status": "failed", "checks": [_check("analyze", "failed")]},
        {"iteration": 2, "status": "passed", "checks": [_check("analyze", "passed")]},
        {
            "iteration": 3,
            "status": "passed",
            "checks": [_check("analyze", "passed"), _check("build", "failed", required=False)],
        },
    )
    _add(
        db,
        wf,
        ArtefactType.REVIEW_REPORT,
        {"iteration": 2, "decision": "changes_required", "summary": "AC1 has no test."},
        {"iteration": 3, "decision": "passed", "summary": "All good."},
    )
    return wf


def test_every_attempt_shows_its_own_check_and_review_result(db: Session) -> None:
    text = build_snapshot(db, three_attempt_workflow(db).workflow_id).description
    one, two, three = (line for line in text.splitlines() if line.startswith("- **Attempt"))
    assert "automatic checks failed (analyze)" in one
    assert "review not reached" in one
    assert "the reviewer asked for changes" in two
    assert "review passed" in three
    assert "required checks passed; optional check failed (build)" in three
    assert "reviewer: AC1 has no test." in text
    assert "not run" not in text


def test_the_top_of_the_card_says_where_it_stands_and_what_is_needed(db: Session) -> None:
    text = build_snapshot(db, three_attempt_workflow(db).workflow_id).description
    top = text.split("## Links")[0]
    assert "**Where it stands:** Waiting for a person to review the merge request" in top
    assert "**Needs from you:** Review merge request !63" in top
    assert "merge_requests/63" in top
    assert "3 attempts" in top
    assert "**Started by:** alex" in top
    assert "AWAITING_HUMAN_REVIEW" not in top


def test_technical_details_come_last_and_the_timeline_uses_plain_words(db: Session) -> None:
    wf = three_attempt_workflow(db)
    text = build_snapshot(db, wf.workflow_id).description
    assert text.index("## Technical details") > text.index("## What was asked for")
    assert str(wf.workflow_id) in text.split("## Technical details")[1]
    assert "→" not in text
    assert "review page" not in text.lower()  # no public review URL is configured


def test_the_task_is_named_after_the_user_story(db: Session) -> None:
    wf = three_attempt_workflow(db)
    snap = build_snapshot(db, wf.workflow_id)
    assert snap.task_name == f"Add personal notes to events [wf-{str(wf.workflow_id)[:8]}]"


def test_a_long_request_is_cut_at_a_word_when_it_becomes_the_name(db: Session) -> None:
    wf = make_workflow(
        db,
        name="On the 404 page, show a button labelled Go back home that takes the visitor to the "
        "home page and nowhere else",
        created_by="x",
        current_state=WorkflowState.PM_RUNNING,
    )
    db.commit()
    name = build_snapshot(db, wf.workflow_id).task_name
    assert name.endswith(f"... [wf-{str(wf.workflow_id)[:8]}]")
    assert "visitor t..." not in name
