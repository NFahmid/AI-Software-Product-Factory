"""What the viewer shows about a workflow, read from what is stored (LC-32, LC-33, NFR-LC-8)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopy, LocalCopyVersion
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.review_viewer.backend import NotFound
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.local_copies.readmodel import fingerprint, workflow_summary
from tests.local_copies.conftest import make_workflow

HOST = "test-host"
SECRET = "glpat-" + "viewer-leak-0123456789"


def add(db: Session, workflow: Workflow, kind: ArtefactType, content: dict[str, Any]) -> Artefact:
    return ArtefactService(db).create(workflow.workflow_id, kind, content, produced_by="test")


def story(db: Session, workflow: Workflow) -> None:
    add(
        db,
        workflow,
        ArtefactType.USER_STORY,
        {
            "story_id": "US-001",
            "title": "Reschedule a missed session",
            "as_a": "reader",
            "i_want": "to move a session",
            "so_that": "I keep my streak",
            "acceptance_criteria": ["AC one", "AC two"],
        },
    )


def run(iteration: int, sha: str, status: str = "SUCCEEDED", files: int = 2) -> dict[str, Any]:
    return {
        "run_id": f"eng-{iteration}",
        "iteration": iteration,
        "status": status,
        "branch": "ai-factory/US-001-x",
        "commit_sha": sha,
        "pushed": True,
        "base_sha_before": "b" * 40,
        "diff_files": [
            {"path": f"f{i}.py", "status": "added", "additions": 3, "deletions": 1}
            for i in range(files)
        ],
        "failed_phase": None,
        "error_category": None,
        "error_message": None,
    }


def ci(iteration: int, status: str) -> dict[str, Any]:
    failing = status == "failed"
    return {
        "iteration": iteration,
        "status": status,
        "counts": {"passed": 1, "failed": 1 if failing else 0, "skipped": 0, "total": 2},
        "checks": [
            {"name": "lint", "status": "passed", "required": True, "exit_code": 0},
            {
                "name": "test",
                "status": "failed" if failing else "passed",
                "required": True,
                "exit_code": 1 if failing else 0,
                "duration_seconds": 2.5,
                "stdout": {"text": "\n".join(f"line {i}" for i in range(100))},
                "stderr": {"text": "AssertionError: boom"},
            },
        ],
    }


def review(iteration: int, decision: str) -> dict[str, Any]:
    return {
        "iteration": iteration,
        "review_id": f"REV-00{iteration}",
        "decision": decision,
        "summary": "Looks fine." if decision == "passed" else "B1 is wrong.",
        "criteria_results": [{"criterion_id": "AC1", "verdict": "met", "evidence": "app.py:3"}],
        "blocking_issues": [] if decision == "passed" else [{"id": "B1", "description": "bug"}],
        "non_blocking_issues": [],
        "test_gaps": [],
        "security_concerns": [],
        "independence": {"reviewer_model": "x"},
    }


@pytest.fixture
def world(db: Session) -> Workflow:
    wf = make_workflow(db)
    story(db, wf)
    add(db, wf, ArtefactType.ENGINEERING_RUN, run(1, "1" * 40))
    add(db, wf, ArtefactType.CI_RESULT, ci(1, "failed"))
    add(db, wf, ArtefactType.REVIEW_REPORT, review(1, "changes_required"))
    add(db, wf, ArtefactType.ENGINEERING_RUN, run(2, "2" * 40, files=3))
    add(db, wf, ArtefactType.CI_RESULT, ci(2, "passed"))
    add(db, wf, ArtefactType.REVIEW_REPORT, review(2, "passed"))
    add(
        db,
        wf,
        ArtefactType.MERGE_REQUEST,
        {
            "mr_url": "https://gitlab.example.com/g/p/-/merge_requests/7",
            "mr_iid": 7,
            "title": "Draft: x",
        },
    )
    return wf


def summary(db: Session, wf: Workflow) -> dict[str, Any]:
    return workflow_summary(db, wf.workflow_id, HOST)


def test_the_summary_carries_the_story_each_iteration_ci_review_and_the_mr(
    db: Session, world: Workflow
) -> None:
    data = summary(db, world)
    assert data["story"]["id"] == "US-001" and data["story"]["criteria"] == ["AC one", "AC two"]
    assert [i["iteration"] for i in data["iterations"]] == [1, 2]
    first, second = data["iterations"]
    assert first["commit_sha"] == "1" * 40 and first["files"] == 2 and first["additions"] == 6
    assert second["files"] == 3 and second["pushed"] is True and second["error"] is None
    assert first["ci"]["status"] == "failed" and second["ci"]["status"] == "passed"
    assert first["review"]["decision"] == "changes_required"
    assert second["review"]["decision"] == "passed"
    assert second["review"]["criteria_results"][0]["verdict"] == "met"
    assert data["mr"]["url"].endswith("/merge_requests/7") and data["mr"]["iid"] == 7
    assert data["workflow"]["id"] == str(world.workflow_id)
    assert data["panels"]["screenshots"] and data["panels"]["app"]
    json.dumps(data)  # JSON-ready


def test_a_failing_check_shows_the_tail_of_its_output_and_a_passing_one_none(
    db: Session, world: Workflow
) -> None:
    checks = {c["name"]: c for c in summary(db, world)["iterations"][0]["ci"]["checks"]}
    assert checks["lint"]["output_tail"] == ""
    tail = checks["test"]["output_tail"]
    assert "AssertionError: boom" in tail and "line 99" in tail and "line 0\n" not in tail
    assert tail.count(chr(10)) < 60


def test_a_failed_engineering_run_shows_its_error(db: Session) -> None:
    wf = make_workflow(db)
    failed = run(1, "1" * 40, status="FAILED")
    failed.update(
        failed_phase="agent", error_category="TIMEOUT", error_message="took too long", pushed=False
    )
    add(db, wf, ArtefactType.ENGINEERING_RUN, failed)
    (only,) = summary(db, wf)["iterations"]
    assert only["error"] == {"phase": "agent", "category": "TIMEOUT", "message": "took too long"}
    assert only["ci"] is None and only["review"] is None and only["pushed"] is False


def test_a_workflow_with_no_engineering_run_has_no_iterations(db: Session) -> None:
    wf = make_workflow(db)
    story(db, wf)
    data = summary(db, wf)
    assert data["iterations"] == [] and data["mr"] is None
    assert data["local_copy"] is None and data["version"] is None


def test_an_unknown_workflow_is_not_found(db: Session) -> None:
    with pytest.raises(NotFound):
        workflow_summary(db, uuid.uuid4(), HOST)
    with pytest.raises(NotFound):
        fingerprint(db, uuid.uuid4())


def test_the_newest_version_of_an_artefact_wins(db: Session, world: Workflow) -> None:
    service = ArtefactService(db)
    ref = next(
        a
        for a in service.get_for_workflow(world.workflow_id)
        if a.type is ArtefactType.REVIEW_REPORT
        and service.get_latest_version(a.artefact_id).content["iteration"] == 1
    )
    service.create_version(ref.artefact_id, {**review(1, "passed")}, produced_by="test")
    assert summary(db, world)["iterations"][0]["review"]["decision"] == "passed"


def test_the_local_copy_and_version_are_shown_for_this_host_only(
    db: Session, world: Workflow
) -> None:
    copy = LocalCopy(
        host=HOST,
        gitlab_url="http://x",
        project_path="g/p",
        base_branch="main",
        folder="p--main-0a1b2c3d",
        base_commit_sha="b" * 40,
    )
    db.add(copy)
    db.flush()
    db.add(
        LocalCopyVersion(
            copy_id=copy.copy_id,
            workflow_id=world.workflow_id,
            story_id="US-001",
            story_title="t",
            branch="b",
            final_sha="2" * 40,
        )
    )
    db.flush()
    data = summary(db, world)
    assert (
        data["local_copy"]["folder"] == "p--main-0a1b2c3d"
        and data["local_copy"]["status"] == "ACTIVE"
    )
    assert data["version"]["status"] == "IN_PROGRESS" and data["version"]["final_sha"] == "2" * 40
    elsewhere = workflow_summary(db, world.workflow_id, "another-host")
    assert elsewhere["local_copy"] is None  # a folder on another machine is not shown


# ----- the fingerprint (LC-33) ----------------------------------------------------------------


def test_the_fingerprint_is_stable_until_something_changes(db: Session, world: Workflow) -> None:
    before = fingerprint(db, world.workflow_id)
    assert fingerprint(db, world.workflow_id) == before
    assert summary(db, world)["etag"] == before
    add(db, world, ArtefactType.CI_RESULT, ci(3, "passed"))
    after = fingerprint(db, world.workflow_id)
    assert after != before
    assert fingerprint(db, world.workflow_id) == after


def test_the_fingerprint_changes_when_the_version_does(db: Session, world: Workflow) -> None:
    copy = LocalCopy(
        host=HOST, gitlab_url="http://x", project_path="g/p", base_branch="main", folder="f"
    )
    db.add(copy)
    db.flush()
    version = LocalCopyVersion(
        copy_id=copy.copy_id,
        workflow_id=world.workflow_id,
        story_id="US-001",
        story_title="t",
        branch="b",
    )
    db.add(version)
    db.flush()
    before = fingerprint(db, world.workflow_id)
    version.iterations = [{"iteration": 1, "commit_sha": "1" * 40}]
    version.final_sha = "1" * 40
    db.flush()
    assert fingerprint(db, world.workflow_id) != before


# ----- redaction ------------------------------------------------------------------------------


def test_secrets_planted_in_stored_text_never_reach_the_page(db: Session) -> None:
    wf = make_workflow(db)
    leaked = review(1, "passed")
    leaked["summary"] = f"clone with https://oauth2:{SECRET}@gitlab.example.com/g/p.git"
    # written straight to the table, past the artefact service that scrubs on the way in
    db.add(
        Artefact(
            workflow_id=wf.workflow_id,
            type=ArtefactType.REVIEW_REPORT,
            version=1,
            content=leaked,
            status=ArtefactStatus.DRAFT,
            produced_by="test",
            content_hash="0" * 64,
        )
    )
    db.add(
        Artefact(
            workflow_id=wf.workflow_id,
            type=ArtefactType.ENGINEERING_RUN,
            version=1,
            content={**run(1, "1" * 40), "error_message": f"token {SECRET} rejected"},
            status=ArtefactStatus.DRAFT,
            produced_by="test",
            content_hash="1" * 64,
        )
    )
    db.flush()
    text = json.dumps(summary(db, wf))
    assert SECRET not in text and "viewer-leak" not in text


def test_each_iteration_carries_what_the_screenshot_capture_came_to(
    db: Session, world: Workflow
) -> None:
    copy = LocalCopy(
        host=HOST, gitlab_url="http://x", project_path="g/p", base_branch="main", folder="f"
    )
    db.add(copy)
    db.flush()
    db.add(
        LocalCopyVersion(
            copy_id=copy.copy_id,
            workflow_id=world.workflow_id,
            story_id="US-001",
            story_title="t",
            branch="b",
            iterations=[
                {
                    "iteration": 1,
                    "commit_sha": "1" * 40,
                    "shots": {"status": "done", "captured": 2},
                },
                {"iteration": 2, "commit_sha": "2" * 40},
            ],
        )
    )
    db.flush()
    first, second = summary(db, world)["iterations"]
    assert first["shots"] == {"status": "done", "captured": 2}
    assert second["shots"] is None  # not captured (yet)
