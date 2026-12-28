"""Shared fakes for the self-improvement tests."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMUsage
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService


class CannedLLM(LLMProvider):
    """Returns the queued answers in order (the last one repeats); records every call."""

    def supports_structured_output(self) -> bool:
        return False

    def __init__(self, responses: list[str], cost: float | None = 0.01) -> None:
        self._responses = list(responses)
        self._cost = cost
        self.calls: list[list[LLMMessage]] = []

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls.append(messages)
        text = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return LLMResponse(
            content=text,
            model=model or "test-model",
            provider="openrouter",
            usage=LLMUsage(input_tokens=100, output_tokens=50),
            estimated_cost_usd=self._cost,
        )

    def stream(self, messages: list[LLMMessage], **kwargs: Any) -> Any:
        raise NotImplementedError


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    """A session inside a transaction that is rolled back after the test (throwaway DB only)."""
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


REQUEST = "Add a dark mode toggle to the header and remember the choice across visits."


def seed_workflow(db: Session, *, final_state: WorkflowState = WorkflowState.AWAITING_HUMAN_REVIEW):
    """A workflow with PM, design, two engineering attempts, CI, review, MR and audit events."""
    wf = Workflow(name="dark mode toggle", created_by="tests@example.invalid")
    db.add(wf)
    db.flush()
    arts = ArtefactService(db)
    audit = AuditService(db)
    wid = wf.workflow_id
    arts.create(wid, ArtefactType.RESEARCH, {"description": REQUEST}, produced_by="tests")
    arts.create(
        wid,
        ArtefactType.USER_STORY,
        {
            "title": "Dark mode toggle",
            "as_a": "reader",
            "i_want": "a dark mode toggle in the header",
            "so_that": "reading at night is easier",
            "acceptance_criteria": [
                "A toggle in the header switches the theme",
                "The toggle shows the current theme",
            ],
            "requirements": [
                {"id": "R1", "text": "Header toggle switches theme", "status": "covered",
                 "covered_by": [1, 2]},
                {"id": "R2", "text": "Remember the choice across visits", "status": "out_of_scope",
                 "reason": "persistence not needed"},
            ],
        },
        produced_by="pm",
    )  # fmt: skip
    arts.create(
        wid,
        ArtefactType.DESIGN,
        {"overview": "Add ThemeToggle to Header", "components": [{"name": "ThemeToggle"}]},
        produced_by="design",
    )
    run = arts.create(
        wid,
        ArtefactType.ENGINEERING_RUN,
        {"iteration": 1, "run_id": "run-1", "status": "FAILED", "failed_phase": "tests",
         "error_message": "tests failed", "changed_files": ["src/Header.jsx"]},
        produced_by="engineer",
    )  # fmt: skip
    arts.create(
        wid,
        ArtefactType.CODE_EXECUTION_RESULT,
        {"run_id": "run-1", "patch": "diff --git a/src/Header.jsx b/src/Header.jsx\n+toggle\n",
         "patch_truncated": False, "logs": {}},
        produced_by="engineer",
    )  # fmt: skip
    ci = arts.create(
        wid,
        ArtefactType.CI_RESULT,
        {"iteration": 1, "status": "failed", "counts": {"passed": 1, "total": 2},
         "failed_required_checks": ["unit tests"],
         "checks": [{"name": "unit tests", "status": "failed",
                     "failure_reason": "ThemeToggle is not defined",
                     "stderr": {"text": "ReferenceError: ThemeToggle is not defined"}}]},
        produced_by="validation",
    )  # fmt: skip
    arts.create_version(
        run.artefact_id,
        {"iteration": 2, "run_id": "run-2", "status": "SUCCEEDED", "branch": "ai-factory/dark",
         "commit_sha": "b" * 40, "base_sha_before": "a" * 40,
         "changed_files": ["src/Header.jsx", "src/ThemeToggle.jsx"]},
        produced_by="engineer",
    )  # fmt: skip
    arts.create(
        wid,
        ArtefactType.CODE_EXECUTION_RESULT,
        {"run_id": "run-2", "patch": "diff --git a/src/ThemeToggle.jsx b/src/ThemeToggle.jsx\n",
         "patch_truncated": False, "logs": {}},
        produced_by="engineer",
    )  # fmt: skip
    arts.create_version(
        ci.artefact_id,
        {"iteration": 2, "status": "passed", "counts": {"passed": 2, "total": 2},
         "failed_required_checks": [], "checks": [{"name": "unit tests", "status": "passed"}]},
        produced_by="validation",
    )  # fmt: skip
    arts.create(
        wid,
        ArtefactType.REVIEW_REPORT,
        {"iteration": 2, "decision": "pass", "summary": "Toggle works.",
         "criteria_results": [{"criterion_id": "AC1", "verdict": "met", "evidence": "ok"}],
         "blocking_issues": []},
        produced_by="reviewer",
    )  # fmt: skip
    arts.create(
        wid,
        ArtefactType.MERGE_REQUEST,
        {"mr_iid": 7, "mr_url": "https://gitlab.example.invalid/x/-/merge_requests/7"},
        produced_by="mr",
    )
    audit.record(
        wid,
        AuditEventType.STATE_TRANSITIONED,
        AuditActorType.SYSTEM,
        metadata={"from_state": "REVIEW_RUNNING", "to_state": "REVIEW_PASSED"},
    )
    audit.record(
        wid, AuditEventType.RETRY, AuditActorType.SYSTEM, metadata={"reason": "provider timeout"}
    )
    wf.current_state = final_state
    db.flush()
    return wf


def new_id() -> uuid.UUID:
    return uuid.uuid4()
