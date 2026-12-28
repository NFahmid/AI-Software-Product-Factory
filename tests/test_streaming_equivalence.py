"""A stage gives the same result whether or not a front-end watches it.

The PM and Design services are run twice on identical scripted answers (one invalid, one valid):
once as the API does (no ``ProgressSink``) and once streaming to a recording sink. The artefacts and
the ``AgentExecution`` rows must be identical, and the sink must have seen the answer of every
attempt, in order, and nothing else.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.design.agent import DesignAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.agents.pm.input import ProblemStatementInput
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import valid_design
from tests.test_design_agent_service import approve, make_story
from tests.test_design_agent_service import db as db  # noqa: F401
from tests.test_pm_agent_service import (
    invalid_pm_response_missing_field,
    make_problem_statement_artefact,
    make_workflow,
    valid_pm_response,
)

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Recorder(ProgressSink):
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def attempt_started(self, stage: str, attempt: int, max_attempts: int, model: str | None):
        self.events.append(("start", stage, attempt, max_attempts, model))

    def token(self, text: str) -> None:
        self.events.append(("token", text))

    def attempt_failed(self, stage: str, attempt: int, max_attempts: int, reason: str):
        self.events.append(("failed", stage, attempt, max_attempts, reason))

    def answer_of(self, attempt: int) -> str:
        """The text streamed while attempt ``attempt`` was the current one."""
        text, current = [], 0
        for event in self.events:
            if event[0] == "start":
                current = event[2]
            elif event[0] == "token" and current == attempt:
                text.append(event[1])
        return "".join(text)


def normalised(value: object) -> Any:
    """JSON-comparable form with every generated id replaced, so two workflows can be compared."""
    return json.loads(UUID.sub("<id>", json.dumps(value, default=str, sort_keys=True)))


def execution_rows(db: Session, workflow: Workflow) -> list[Any]:
    db.expire_all()
    rows = db.query(AgentExecution).filter_by(workflow_id=workflow.workflow_id).all()
    return [
        normalised(
            {
                "agent": r.agent_type,
                "model": r.model,
                "provider": r.provider,
                "status": r.status.value,
                "in": r.input_tokens,
                "out": r.output_tokens,
                "cost": r.estimated_cost,
                "retries": r.retry_count,
                "meta": r.run_metadata,
                "error": r.error_message,
            }
        )
        for r in rows
    ]


def artefact_rows(db: Session, workflow: Workflow) -> list[Any]:
    rows = (
        db.query(Artefact)
        .filter_by(workflow_id=workflow.workflow_id)
        .order_by(Artefact.type, Artefact.version)
        .all()
    )
    return [
        normalised(
            {
                "type": r.type.value,
                "version": r.version,
                "content": r.content,
                "produced_by": r.produced_by,
                "model_provider": r.model_provider,
                "prompt_version": r.prompt_version,
            }
        )
        for r in rows
    ]


def event_types(db: Session, workflow: Workflow) -> list[str]:
    events = (
        db.query(AuditEvent)
        .filter_by(workflow_id=workflow.workflow_id)
        .order_by(AuditEvent.sequence)
        .all()
    )
    return [str(e.event_type) for e in events]


def fake(responses: list[str], *, streaming: bool) -> FakeLLMProvider:
    return FakeLLMProvider(
        responses=list(responses),
        estimated_cost_usd=0.002,
        stream_chunk_size=7 if streaming else None,
    )


def run_pm(db: Session, progress: ProgressSink | None, provider: FakeLLMProvider) -> tuple:
    artefacts = ArtefactService(db)
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service = PMAgentService(
        db,
        PMAgent(provider),
        config=Settings(pm_max_validation_retries=2),
        sleep=lambda _s: None,
        progress=progress,
    )
    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(
            title="Users miss reading sessions",
            description="Users report losing streak progress after a missed session.",
        ),
        research_artefact_id=research.artefact_id,
    )
    return workflow, result


PM_ANSWERS = [invalid_pm_response_missing_field(), valid_pm_response()]


def test_pm_run_is_identical_with_and_without_a_progress_sink(db: Session) -> None:
    plain_llm = fake(PM_ANSWERS, streaming=False)
    plain_wf, plain = run_pm(db, None, plain_llm)

    sink = Recorder()
    live_llm = fake(PM_ANSWERS, streaming=True)
    live_wf, live = run_pm(db, sink, live_llm)

    assert plain_llm.stream_calls == 0  # the API path never streams
    assert live_llm.stream_calls == 2 and len(live_llm.calls) == 2
    assert plain.attempts == live.attempts == 2
    assert normalised(plain.user_story_artefact.content) == normalised(
        live.user_story_artefact.content
    )
    assert artefact_rows(db, plain_wf) == artefact_rows(db, live_wf)
    assert execution_rows(db, plain_wf) == execution_rows(db, live_wf)
    assert event_types(db, plain_wf) == event_types(db, live_wf)
    assert plain_wf.current_state == live_wf.current_state
    assert live_wf.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL
    # The messages the model saw are the same too.
    assert [[m.content for m in c] for c in plain_llm.calls] == [
        [m.content for m in c] for c in live_llm.calls
    ]


def test_pm_sink_sees_each_attempt_and_its_whole_answer_in_order(db: Session) -> None:
    sink = Recorder()
    run_pm(db, sink, fake(PM_ANSWERS, streaming=True))

    kinds = [e[0] for e in sink.events]
    starts = [e for e in sink.events if e[0] == "start"]
    assert [(e[1], e[2], e[3]) for e in starts] == [("pm", 1, 3), ("pm", 2, 3)]
    (failed,) = [e for e in sink.events if e[0] == "failed"]
    assert failed[2] == 1 and "acceptance_criteria" in failed[4]
    # Each attempt's streamed text is exactly that attempt's answer, never a mix.
    assert sink.answer_of(1) == PM_ANSWERS[0]
    assert sink.answer_of(2) == PM_ANSWERS[1]
    second_start = [i for i, k in enumerate(kinds) if k == "start"][1]
    assert kinds.index("failed") < second_start


def test_pm_failed_validation_reports_the_final_attempt_too(db: Session) -> None:
    sink = Recorder()
    bad = invalid_pm_response_missing_field()
    with pytest.raises(PMGenerationFailedError):
        run_pm(db, sink, fake([bad, bad, bad], streaming=True))
    assert [e[2] for e in sink.events if e[0] == "failed"] == [1, 2, 3]


def run_design(db: Session, progress: ProgressSink | None, provider: FakeLLMProvider) -> tuple:
    workflow = Workflow(name="Design equivalence", created_by="human")
    db.add(workflow)
    db.flush()
    workflow.current_state = WorkflowState.APPROVED_FOR_DESIGN
    db.flush()
    approve(workflow, db)
    story = make_story(db, workflow)
    service = DesignAgentService(
        db,
        DesignAgent(provider),
        config=Settings(design_max_validation_retries=2),
        sleep=lambda _s: None,
        progress=progress,
    )
    return workflow, service.run(workflow.workflow_id, story.artefact_id)


def test_design_run_is_identical_with_and_without_a_progress_sink(db: Session) -> None:
    answers = ["this is not json at all", json.dumps(valid_design())]
    plain_wf, plain = run_design(db, None, fake(answers, streaming=False))
    sink = Recorder()
    live_wf, live = run_design(db, sink, fake(answers, streaming=True))

    assert plain.attempts == live.attempts == 2
    assert normalised(plain.markdown) == normalised(live.markdown)
    assert artefact_rows(db, plain_wf) == artefact_rows(db, live_wf)
    assert execution_rows(db, plain_wf) == execution_rows(db, live_wf)
    assert event_types(db, plain_wf) == event_types(db, live_wf)
    assert sink.answer_of(1) == answers[0] and sink.answer_of(2) == answers[1]
    stored = {a.type for a in ArtefactService(db).get_for_workflow(live_wf.workflow_id)}
    assert ArtefactType.DESIGN in stored
