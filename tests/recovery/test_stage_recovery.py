"""Resume of the stages that do not need a hard-killed process (rows of ``RECOVERY_REPORT.md``).

PM, Design, the wait for approval, the readiness gate and the Draft MR. A kill is simulated at the
point the stage had reached: ``SimulatedKill`` is a ``BaseException`` (no ``except Exception``
handler of the code can swallow it, like a real kill) and the session is rolled back afterwards,
which discards exactly what the stage had not committed. Then a fresh orchestrator (new service
objects, a new graph checkpointer) takes over. The "crash" variant raises an ordinary exception
inside the stage. Verified with a fake LLM and a mocked GitLab; real PostgreSQL.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.agents.pm.input import PMRevisionContext, ProblemStatementInput
from gtaf_factory.api.main import app
from gtaf_factory.database.models import Approval
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.graph.checkpointer import get_graph_checkpointer
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from tests.failure_paths.conftest import HUMAN, audit_of, new_workflow, state_of
from tests.fakes.llm_provider import FakeLLMProvider

# a PM answer and a Design answer that fit each other (one acceptance criterion, covered)
from tests.test_graph_api_integration import valid_design_response, valid_pm_response


class SimulatedKill(BaseException):
    """The process dies here (not an Exception: nothing in the code under test can catch it)."""


def dies_on_call(fake: FakeLLMProvider, error: BaseException, *, call: int = 1) -> None:
    """Make the n-th model call of ``fake`` raise ``error`` (the others answer as scripted)."""
    original = fake.complete
    seen = {"n": 0}

    def complete(*args: Any, **kwargs: Any) -> Any:
        seen["n"] += 1
        if seen["n"] == call:
            raise error
        return original(*args, **kwargs)

    fake.complete = complete  # type: ignore[method-assign]


def process_died(db: Session) -> None:
    """What the database does when the connection of a dead process goes away: whatever the
    stage had not committed is gone."""
    db.rollback()
    db.expire_all()


def run_pm_like_the_node(db: Session, fake: FakeLLMProvider, workflow_id: uuid.UUID) -> Any:
    """What the graph's ``run_pm`` node does, without the HTTP layer."""
    context = WorkflowService(db).get_pm_run_context(workflow_id)
    revision = None
    if context.is_revision:
        revision = PMRevisionContext(
            previous_opportunity=context.previous_opportunity_content or {},
            previous_user_story=context.previous_user_story_content or {},
            revision_comment=context.revision_comment or "",
        )
    return PMAgentService(db, PMAgent(fake), sleep=lambda _s: None).run(
        workflow_id,
        ProblemStatementInput(title=context.problem_title, description=context.problem_description),
        context.research_artefact_id,
        revision=revision,
        previous_opportunity_artefact_id=context.previous_opportunity_artefact_id,
        previous_user_story_artefact_id=context.previous_user_story_artefact_id,
    )


def hashes(db: Session, workflow_id: str) -> dict[tuple[str, int], str]:
    db.expire_all()
    rows = db.scalars(select(Artefact).where(Artefact.workflow_id == uuid.UUID(workflow_id)))
    return {(str(a.artefact_id), a.version): str(a.content_hash) for a in rows}


def kinds(db: Session, workflow_id: str) -> list[str]:
    return sorted(str(a.type) for a in _rows(db, workflow_id))


def _rows(db: Session, workflow_id: str) -> list[Artefact]:
    return list(db.scalars(select(Artefact).where(Artefact.workflow_id == uuid.UUID(workflow_id))))


def approvals(db: Session, workflow_id: str) -> list[str]:
    rows = db.scalars(select(Approval).where(Approval.workflow_id == uuid.UUID(workflow_id)))
    return sorted(str(a.decision) for a in rows)


def fresh_api_process() -> None:
    """The API restarted: its in-memory graph checkpointer is new and knows no thread."""
    saver = InMemorySaver()  # one new saver for every request of the new process
    app.dependency_overrides[get_graph_checkpointer] = lambda: saver


@pytest.fixture(autouse=True)
def _restore_overrides() -> Any:
    yield
    app.dependency_overrides.pop(get_graph_checkpointer, None)


KILLS = {"hard kill": SimulatedKill("killed"), "crash": RuntimeError("unhandled error in stage")}


# ----- PM_RUNNING, first run -----


@pytest.mark.parametrize("how", sorted(KILLS))
def test_pm_interrupted_in_its_first_run_leaves_nothing_and_resumes_with_one_pm_call(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, how: str
) -> None:
    workflow_id = new_workflow(client)
    db.commit()  # the creation request committed
    before = hashes(db, workflow_id)
    fake_llm.responses = [valid_pm_response()]
    dies_on_call(fake_llm, KILLS[how])

    with pytest.raises((SimulatedKill, RuntimeError)):
        run_pm_like_the_node(db, fake_llm, uuid.UUID(workflow_id))
    process_died(db)

    # nothing of the attempt survived: no state change, no execution, no story, no audit
    assert state_of(db, workflow_id) == "NEW"
    assert hashes(db, workflow_id) == before
    assert kinds(db, workflow_id) == ["RESEARCH"]
    assert not [e for e in audit_of(db, workflow_id) if "AGENT_EXECUTION" in str(e.event_type)]
    assert client.get(f"/workflows/{workflow_id}").json()["cost_summary"]["run_count"] == 0

    # resume: the endpoint accepts it (nothing is stale), then the PM runs once
    assert client.post(f"/workflows/{workflow_id}/resume").status_code == 200
    calls_before = len(fake_llm.calls)
    fake_llm.complete = FakeLLMProvider.complete.__get__(fake_llm)  # type: ignore[method-assign]
    fake_llm.responses = [valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200

    assert len(fake_llm.calls) - calls_before == 1  # one PM call: only the stage redone
    after = hashes(db, workflow_id)
    assert {k: after[k] for k in before} == before  # the problem statement is untouched
    assert kinds(db, workflow_id) == [
        "PRODUCT_OPPORTUNITY",
        "RESEARCH",
        "USER_STORY",
    ]  # no duplicate
    assert state_of(db, workflow_id) == "AWAITING_PRODUCT_APPROVAL"


# ----- PM_RUNNING, revision -----


@pytest.mark.parametrize("how", sorted(KILLS))
def test_pm_interrupted_in_a_revision_keeps_v1_and_the_revision_request_and_redoes_only_v2(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, how: str
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200
    client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "smaller, please"},
        headers=HUMAN,
    )
    db.commit()
    before = hashes(db, workflow_id)
    assert state_of(db, workflow_id) == "PM_RUNNING"  # committed by the revision request
    dies_on_call(fake_llm, KILLS[how])

    with pytest.raises((SimulatedKill, RuntimeError)):
        run_pm_like_the_node(db, fake_llm, uuid.UUID(workflow_id))
    process_died(db)

    assert state_of(db, workflow_id) == "PM_RUNNING"
    assert hashes(db, workflow_id) == before  # v1 untouched, no half-written v2
    assert approvals(db, workflow_id) == ["REVISION_REQUESTED"]

    assert client.post(f"/workflows/{workflow_id}/resume").status_code == 200
    fake_llm.complete = FakeLLMProvider.complete.__get__(fake_llm)  # type: ignore[method-assign]
    fake_llm.responses = [valid_pm_response()]
    calls_before = len(fake_llm.calls)
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200

    assert len(fake_llm.calls) - calls_before == 1
    after = hashes(db, workflow_id)
    assert {k: after[k] for k in before} == before
    assert sorted(v for (_, v) in after) == [1, 1, 1, 2, 2]  # opportunity and story v1 + v2
    assert approvals(db, workflow_id) == ["REVISION_REQUESTED"]  # not asked or recorded twice
    assert state_of(db, workflow_id) == "AWAITING_PRODUCT_APPROVAL"


# ----- AWAITING_PRODUCT_APPROVAL: the API restarts -----


def test_a_restart_while_waiting_for_approval_re_runs_nothing_and_the_approval_still_works(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200
    db.commit()
    before, calls = hashes(db, workflow_id), len(fake_llm.calls)

    fresh_api_process()  # the API process restarted: its graph threads are gone

    body = client.get(f"/workflows/{workflow_id}").json()
    assert body["current_state"] == "AWAITING_PRODUCT_APPROVAL"  # still waiting
    assert len(fake_llm.calls) == calls and hashes(db, workflow_id) == before  # nothing re-run
    # the human decision and the design that follows it work in the new process
    fake_llm.responses = [valid_design_response()]
    approve = client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=HUMAN)
    assert approve.status_code == 200
    design = client.post(f"/workflows/{workflow_id}/run-design")
    assert design.status_code == 200, design.text
    assert design.json()["current_state"] == "READY_FOR_IMPLEMENTATION"
    assert len(fake_llm.calls) - calls == 1  # exactly the Design call


# ----- DESIGN_RUNNING -----


def ready_for_design(client: TestClient, db: Session, fake: FakeLLMProvider) -> str:
    workflow_id = new_workflow(client)
    fake.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=HUMAN)
    db.commit()
    return workflow_id


@pytest.mark.parametrize("how", sorted(KILLS))
def test_design_interrupted_leaves_the_approved_state_and_resumes_with_one_design_call(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, how: str
) -> None:
    workflow_id = ready_for_design(client, db, fake_llm)
    before = hashes(db, workflow_id)
    fake_llm.responses = [valid_design_response()]
    dies_on_call(fake_llm, KILLS[how])
    fresh_api_process()

    if how == "crash":
        response = client.post(f"/workflows/{workflow_id}/run-design")
        assert response.status_code == 500  # an unhandled error is an opaque 500
    else:
        design_service = _design_service(db, fake_llm)
        context = WorkflowService(db).get_design_run_context(uuid.UUID(workflow_id))
        with pytest.raises(SimulatedKill):
            design_service.run(uuid.UUID(workflow_id), context.user_story_artefact_id)
    process_died(db)

    assert state_of(db, workflow_id) == "APPROVED_FOR_DESIGN"  # never committed past it
    assert hashes(db, workflow_id) == before
    assert approvals(db, workflow_id) == ["APPROVED"]

    fresh_api_process()
    fake_llm.complete = FakeLLMProvider.complete.__get__(fake_llm)  # type: ignore[method-assign]
    fake_llm.responses = [valid_design_response()]
    calls_before = len(fake_llm.calls)
    response = client.post(f"/workflows/{workflow_id}/run-design")

    assert response.status_code == 200, response.text
    assert len(fake_llm.calls) - calls_before == 1  # only the Design call is redone
    after = hashes(db, workflow_id)
    assert {k: after[k] for k in before} == before
    assert kinds(db, workflow_id).count("DESIGN") == 1  # no duplicate design
    assert approvals(db, workflow_id) == ["APPROVED"]  # the approval was not asked for again
    assert state_of(db, workflow_id) == "READY_FOR_IMPLEMENTATION"


def _design_service(db: Session, fake: FakeLLMProvider) -> Any:
    from gtaf_factory.agents.design.agent import DesignAgent
    from gtaf_factory.orchestrator.design.service import DesignAgentService

    return DesignAgentService(db, DesignAgent(fake), sleep=lambda _s: None)


# ----- DESIGN_COMPLETE: killed between the two commits of run-design -----


@pytest.mark.parametrize("how", sorted(KILLS))
def test_a_workflow_stranded_at_design_complete_reaches_ready_without_a_new_design(
    client: TestClient,
    db: Session,
    fake_llm: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    from gtaf_factory.orchestrator.design.readiness import DesignReadinessService

    workflow_id = ready_for_design(client, db, fake_llm)
    fake_llm.responses = [valid_design_response()]
    original = DesignReadinessService.advance_to_ready

    def dies(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise KILLS[how]

    monkeypatch.setattr(DesignReadinessService, "advance_to_ready", dies)
    if how == "crash":
        assert client.post(f"/workflows/{workflow_id}/run-design").status_code == 500
    else:
        # the route's two commits, by hand: the Design is generated and committed, then the
        # process dies before the readiness gate
        context = WorkflowService(db).get_design_run_context(uuid.UUID(workflow_id))
        _design_service(db, fake_llm).run(uuid.UUID(workflow_id), context.user_story_artefact_id)
        db.commit()
        with pytest.raises(SimulatedKill):
            DesignReadinessService(db).advance_to_ready(uuid.UUID(workflow_id))
    process_died(db)
    monkeypatch.setattr(DesignReadinessService, "advance_to_ready", original)

    assert state_of(db, workflow_id) == "DESIGN_COMPLETE"  # the first commit survived
    assert kinds(db, workflow_id).count("DESIGN") == 1
    before = hashes(db, workflow_id)
    calls = len(fake_llm.calls)

    fresh_api_process()
    response = client.post(f"/workflows/{workflow_id}/run-design")

    assert response.status_code == 200, response.text
    assert response.json()["current_state"] == "READY_FOR_IMPLEMENTATION"
    assert len(fake_llm.calls) == calls  # no model call: the stored Design is reused
    assert hashes(db, workflow_id) == before  # byte-for-byte the same Design
    assert kinds(db, workflow_id).count("DESIGN") == 1


# ----- invalid resumes -----


def test_resume_is_refused_with_no_change_for_finished_workflows(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    cancelled = new_workflow(client)
    client.post(f"/workflows/{cancelled}/cancel", json={}, headers=HUMAN)
    rejected = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{rejected}/run-pm")
    client.post(f"/workflows/{rejected}/reject-product", json={"comment": "no"}, headers=HUMAN)
    db.commit()

    for workflow_id, state in ((cancelled, "CANCELLED"), (rejected, "PRODUCT_REJECTED")):
        before = (hashes(db, workflow_id), len(audit_of(db, workflow_id)))
        response = client.post(f"/workflows/{workflow_id}/resume")
        assert response.status_code == 409
        assert response.json()["error"]["category"] == "INVALID_WORKFLOW_STATE"
        assert response.json()["error"]["state"] == state
        assert (hashes(db, workflow_id), len(audit_of(db, workflow_id))) == before
        assert state_of(db, workflow_id) == state
    resumed = [
        e for e in audit_of(db, cancelled) if e.event_type is AuditEventType.WORKFLOW_RESUMED
    ]
    assert resumed == []


def test_resume_of_an_unknown_workflow_is_a_404(client: TestClient) -> None:
    response = client.post(f"/workflows/{uuid.uuid4()}/resume")
    assert response.status_code == 404
