"""The CLI shows the newest engineering run, not whichever lineage happens to be listed first.

A workflow whose run was recorded as interrupted and then resumed had two lineages of
ENGINEERING_RUN for the same iteration, both at version 2: the old failed one, and the interrupted
record that the resumed (successful) run continued. The lookup compared versions only, so the tie
went to the old failed run: the screen said "Engineering FAILED" and listed an integrity failure
while the workflow had moved on to CI.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from gtaf_factory.cli.stages import engineering_run, engineering_runs, failure_report
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

T0 = datetime(2026, 10, 28, 4, 0, tzinfo=UTC)


def content(run_id: str, status: str, iteration: int = 1) -> dict[str, object]:
    return {"run_id": run_id, "iteration": iteration, "status": status}


def make_workflow(db: Session) -> Workflow:
    workflow = Workflow(name="resumed after a crash", created_by="t")
    db.add(workflow)
    db.flush()
    return workflow


def two_lineages(db: Session, workflow: Workflow):  # type: ignore[no-untyped-def]
    """Old failed lineage (v1, v2) first; then the interrupted record and its resumed success."""
    service = ArtefactService(db)
    wf, kind = workflow.workflow_id, ArtefactType.ENGINEERING_RUN
    old1 = service.create(wf, kind, content("eng-old-1", "FAILED"), produced_by="engineer")
    old2 = service.create_version(
        old1.artefact_id, content("eng-old-2", "FAILED"), produced_by="engineer"
    )
    interrupted = service.create(
        wf, kind, content("eng-interrupted", "FAILED"), produced_by="engineering_resume"
    )
    resumed = service.create_version(
        interrupted.artefact_id, content("eng-resumed", "SUCCEEDED"), produced_by="engineer"
    )
    for step, artefact in enumerate((old1, old2, interrupted, resumed)):
        artefact.created_at = T0 + timedelta(minutes=10 * step)  # each was its own transaction
    db.flush()
    return service


def test_the_resumed_run_wins_over_an_older_lineage_at_the_same_version(db: Session) -> None:
    workflow = make_workflow(db)
    two_lineages(db, workflow)

    run = engineering_run(db, workflow.workflow_id, 1)

    assert run is not None and run["run_id"] == "eng-resumed" and run["status"] == "SUCCEEDED"


def test_the_latest_run_of_the_iteration_is_the_resumed_one(db: Session) -> None:
    workflow = make_workflow(db)
    two_lineages(db, workflow)

    ((artefact, run),) = engineering_runs(db, workflow.workflow_id)  # one iteration, one run

    assert run["run_id"] == "eng-resumed"
    assert artefact.version == 2


def test_a_workflow_that_moved_on_has_no_failure_to_report(db: Session) -> None:
    """/failure and the failure card read the same lookup: no stale failure for a good run."""
    workflow = make_workflow(db)
    two_lineages(db, workflow)

    assert failure_report(db, workflow.workflow_id) is None


def test_the_newest_failed_run_is_still_reported_as_failed(db: Session) -> None:
    workflow = make_workflow(db)
    service = two_lineages(db, workflow)
    later = service.create(
        workflow.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        content("eng-latest", "FAILED"),
        produced_by="engineer",
    )
    later.created_at = T0 + timedelta(hours=2)
    db.flush()

    run = engineering_run(db, workflow.workflow_id, 1)

    assert run is not None and run["run_id"] == "eng-latest"
    report = failure_report(db, workflow.workflow_id)
    assert report is not None and report["run_id"] == "eng-latest"
