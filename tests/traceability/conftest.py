"""Fixtures for the traceability tests.

``completed`` runs a whole workflow once per module through the real correction loop (a real git
remote on disk, a fake coding harness, fake Reviewer model and CI sandbox, a mocked GitLab for the
merge request) and keeps it in a module-scoped transaction that is rolled back at the end, so the
read-only tests that follow share it instead of paying for it each time. Nothing here reaches a
real GitLab project.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.database.session import engine, get_db
from gtaf_factory.engineering.local_remote import LOCAL_PROJECT
from gtaf_factory.orchestrator.merge_request import DraftMergeRequestService, MergeRequestResult
from gtaf_factory.sandbox.models import SandboxStatus
from tests.merge_request.support import MockGitLab, repository
from tests.policy_support import make_engine
from tests.review_loop.conftest import database_problem, db
from tests.review_loop.support import (
    LoopEnv,
    SequencedHarness,
    attempt_files,
    fixed_files,
    make_loop_env,
    review_changes_required_again,
    review_passed,
)
from tests.validation_engine.support import FakeSandbox, sandbox_result

__all__ = ["CompletedWorkflow", "client", "completed", "database_problem", "db", "shared_db"]

HEADERS = {"X-Actor-Id": "dana.reviewer@example.com"}


@pytest.fixture(scope="module")
def shared_db(database_problem: str | None) -> Generator[Session, None, None]:
    if database_problem:
        pytest.skip(database_problem)
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


@dataclass
class CompletedWorkflow:
    env: LoopEnv
    db: Session
    mr_result: MergeRequestResult
    gitlab: MockGitLab

    @property
    def workflow_id(self):  # type: ignore[no-untyped-def]
        return self.env.workflow_id


@pytest.fixture(scope="module")
def completed(shared_db: Session, tmp_path_factory: pytest.TempPathFactory) -> CompletedWorkflow:
    """Three engineering iterations, then a Draft MR.

    Iteration 1 fails CI (a correctable check), so iteration 2 is a *CI-triggered* correction
    with no review behind it. Iteration 2 passes CI and is reviewed ``changes_required``;
    iteration 3 is the review-triggered correction and passes.
    """
    sandbox = FakeSandbox(
        {
            "pytest -q": sandbox_result(
                SandboxStatus.FAILED, exit_code=1, stderr="FAIL test_app.py::test_x - boom"
            )
        }
    )

    def second_attempt(repo: Path) -> dict[str, str]:
        sandbox.outcomes.clear()  # the correction fixes what CI complained about
        return {"app.py": fixed_files(repo)["app.py"] + "\n# fixed after CI\n"}

    env = make_loop_env(
        tmp_path_factory.mktemp("trace-world"),
        shared_db,
        review_answers=[review_changes_required_again(2), review_passed()],
        harness=SequencedHarness([fixed_files, second_attempt, attempt_files(3)]),
        ci_sandbox=sandbox,
    )
    env.run_graph()
    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED

    last_run = max(
        env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.content["iteration"]
    )
    gitlab = MockGitLab(head_sha=last_run.content["commit_sha"])
    service = DraftMergeRequestService(
        shared_db,
        gitlab,
        repository=repository("main", name=LOCAL_PROJECT),
        policy=make_engine(),
    )
    result = service.create(env.workflow_id)
    assert result.to_state is WorkflowState.AWAITING_HUMAN_REVIEW
    return CompletedWorkflow(env, shared_db, result, gitlab)


@pytest.fixture()
def client(shared_db: Session) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield shared_db

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
