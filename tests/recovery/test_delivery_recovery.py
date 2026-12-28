"""Re-running a delivery stage after a hard kill in ``CI_RUNNING`` or ``REVIEW_RUNNING``.

The killed process is a real subprocess that exited with ``os._exit(137)`` (see
``tests/recovery/killable.py``). A fresh orchestrator then runs the interrupted step again
(the delivery steps are re-entrant: a finished result is reused, never regenerated). Verified with
a fake coding harness, CI sandbox and Reviewer model and a local git remote; real PostgreSQL, real
git.

What is *not* covered here is the API's ``POST /resume`` on a stale ``CI_RUNNING`` or
``REVIEW_RUNNING``: today it records the resume and does nothing else (the dead execution stays
``RUNNING``, nothing is detected or claimed). That needs a decision, see ``RECOVERY_REPORT.md``
section 6; ``test_resume_endpoint_gap`` pins the current behaviour so the gap cannot go unnoticed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.traceability import TraceabilityService
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from tests.engineering.run_support import heads
from tests.policy_support import make_engine
from tests.recovery.support import (
    KILLED,
    artefact_hashes,
    executions,
    run_killable,
    state_of,
)
from tests.recovery.test_engineering_recovery import BRANCH, fresh_orchestrator


@pytest.fixture()
def killed_in_ci(recovery_db_url: Any, tmp_path: Path):  # type: ignore[no-untyped-def]
    killed = run_killable(recovery_db_url, tmp_path, "ci")
    assert killed.returncode == KILLED, killed.stdout
    return killed


@pytest.fixture()
def killed_in_review(recovery_db_url: Any, tmp_path: Path):  # type: ignore[no-untyped-def]
    killed = run_killable(recovery_db_url, tmp_path, "review")
    assert killed.returncode == KILLED, killed.stdout
    return killed


# ----- CI_RUNNING -----


def test_ci_interrupted_is_redone_on_the_same_commit_without_a_new_engineering_run(
    rdb: Session, tmp_path: Path, killed_in_ci: Any
) -> None:
    wf = killed_in_ci.workflow_id
    assert state_of(rdb, wf) == "CI_RUNNING"
    before = artefact_hashes(rdb, wf)
    commit_before = heads(killed_in_ci.bare)[BRANCH]
    env = fresh_orchestrator(tmp_path, rdb, killed_in_ci)

    env.run_graph(start="ci")

    assert state_of(rdb, wf) == "REVIEW_PASSED"
    # only CI (and what follows it) ran: no engineering attempt, one review call
    assert len(env.harness.calls) == 0
    assert len(env.llm.calls) == 1
    assert env.ci_sandbox.commands == ["ruff check .", "pytest -q"]  # each check once
    # the code is the commit that was pushed before the kill: nothing pushed, no second branch
    assert heads(killed_in_ci.bare)[BRANCH] == commit_before
    assert set(heads(killed_in_ci.bare)) == {"main", BRANCH}
    # nothing valid before the kill changed; one engineering run, one CI result, one review
    after = artefact_hashes(rdb, wf)
    assert {key: after[key] for key in before} == before
    assert len(env.artefacts(ArtefactType.ENGINEERING_RUN)) == 1
    assert len(env.history(ArtefactType.CI_RESULT)) == 1
    ci = env.history(ArtefactType.CI_RESULT)[0]
    run = env.artefacts(ArtefactType.ENGINEERING_RUN)[0]
    assert ci.content["source_engineering_run_id"] == str(run.artefact_id)
    assert len(env.artefacts(ArtefactType.REVIEW_REPORT)) == 1
    # counters stay where they were, and the whole chain still traces
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None and workflow.iteration_count == 0
    assert TraceabilityService(rdb).validate_workflow(wf) == []


# ----- REVIEW_RUNNING -----


def test_review_interrupted_is_redone_with_one_review_call_and_no_new_ci_or_engineering(
    rdb: Session, tmp_path: Path, killed_in_review: Any
) -> None:
    wf = killed_in_review.workflow_id
    assert state_of(rdb, wf) == "REVIEW_RUNNING"
    before = artefact_hashes(rdb, wf)
    commit_before = heads(killed_in_review.bare)[BRANCH]
    env = fresh_orchestrator(tmp_path, rdb, killed_in_review)

    env.run_graph(start="review")

    assert state_of(rdb, wf) == "REVIEW_PASSED"
    assert len(env.harness.calls) == 0  # no new engineering attempt
    assert env.ci_sandbox.commands == []  # CI was not run again: its result is reused
    assert len(env.llm.calls) == 1  # exactly the interrupted stage: one review call
    after = artefact_hashes(rdb, wf)
    assert {key: after[key] for key in before} == before
    assert len(env.history(ArtefactType.CI_RESULT)) == 1
    assert len(env.artefacts(ArtefactType.REVIEW_REPORT)) == 1  # one review, no duplicate
    assert heads(killed_in_review.bare)[BRANCH] == commit_before
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None and workflow.iteration_count == 0  # not reset, not advanced
    assert TraceabilityService(rdb).validate_workflow(wf) == []


# ----- the gap that needs a decision -----


@pytest.mark.parametrize("killed_fixture", ["killed_in_ci", "killed_in_review"])
def test_resume_endpoint_gap(
    request: pytest.FixtureRequest, rdb: Session, killed_fixture: str
) -> None:
    """Today ``resume_workflow`` on a hard-killed CI or review stage succeeds and changes nothing:
    the dead execution stays RUNNING, no staleness is detected, no cleanup is logged, and a
    second resume succeeds too. Asserted as it is, so a change in either direction is noticed."""
    killed = request.getfixturevalue(killed_fixture)
    service = WorkflowService(rdb)
    state = state_of(rdb, killed.workflow_id)

    first = service.resume_workflow(killed.workflow_id, policy=make_engine())
    rdb.commit()
    second = service.resume_workflow(killed.workflow_id, policy=make_engine())
    rdb.commit()

    assert first.workflow.current_state == second.workflow.current_state
    assert state_of(rdb, killed.workflow_id) == state  # nothing was reconciled
    dead = [e for e in executions(rdb, killed.workflow_id) if str(e.status) == "RUNNING"]
    assert len(dead) == (1 if killed_fixture == "killed_in_review" else 0)  # left RUNNING for good
