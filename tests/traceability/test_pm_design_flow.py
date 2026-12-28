"""The front half of the chain, from the real PM and Design flow (fake models, real API).

A workflow driven through ``run-pm``, approval and ``run-design`` must already trace from its
design back to the problem statement it started from, with nothing orphaned.
"""

# ruff: noqa: F811  (fixtures imported from another test module are used as parameters)

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability import TraceabilityService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_graph_api_integration import (  # noqa: F401
    ACTOR_HEADERS,
    client,
    create_workflow,
    db,
    fake_design_llm,
    fake_pm_llm,
    valid_design_response,
    valid_pm_response,
)

T = ArtefactType


def drive_to_design(
    client: TestClient, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> uuid.UUID:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200
    approved = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert approved.status_code == 200
    fake_design_llm.responses = [valid_design_response()]
    assert client.post(f"/workflows/{workflow_id}/run-design").status_code == 200
    return uuid.UUID(workflow_id)


def test_a_workflow_from_the_real_pm_and_design_flow_has_no_orphans(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = drive_to_design(client, fake_pm_llm, fake_design_llm)

    assert TraceabilityService(db).validate_workflow(workflow_id) == []


def test_the_design_traces_back_through_the_story_and_opportunity_to_the_research(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = drive_to_design(client, fake_pm_llm, fake_design_llm)
    service = TraceabilityService(db)
    design = service.get_full_chain(workflow_id).design
    assert design is not None

    upstream = service.trace_upstream(design.artefact_id)

    assert [n.type for n in upstream.nodes] == [
        T.DESIGN,
        T.USER_STORY,
        T.PRODUCT_OPPORTUNITY,
        T.RESEARCH,
    ]
    assert [r.type for r in upstream.roots] == [T.RESEARCH]


def test_the_research_leads_forward_to_the_design(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = drive_to_design(client, fake_pm_llm, fake_design_llm)
    service = TraceabilityService(db)
    research = service.get_full_chain(workflow_id).research[0]

    downstream = service.trace_downstream(research.artefact_id)

    assert [n.type for n in downstream.nodes] == [
        T.RESEARCH,
        T.PRODUCT_OPPORTUNITY,
        T.USER_STORY,
        T.DESIGN,
    ]


def test_a_revised_story_keeps_every_version_and_the_design_names_the_one_it_used(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = uuid.UUID(create_workflow(client))
    fake_pm_llm.responses = [valid_pm_response(), valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200
    revision = client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "tighten the criteria"},
        headers=ACTOR_HEADERS,
    )
    assert revision.status_code == 200
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200
    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS)
    fake_design_llm.responses = [valid_design_response()]
    assert client.post(f"/workflows/{workflow_id}/run-design").status_code == 200
    service = TraceabilityService(db)
    graph = service.load_graph(workflow_id)
    story = graph.of_type(T.USER_STORY)[-1]
    design = graph.of_type(T.DESIGN)[0]

    assert [n.version for n in graph.versions(story.artefact_id)] == [1, 2]
    (edge,) = [e for e in graph.parents_of(design) if e.parent and e.parent[0] == story.artefact_id]
    assert edge.parent == (story.artefact_id, 2)  # the design was built on the revised story
    assert service.validate_workflow(workflow_id) == []
    # the story was revised, yet the downstream trace from the first version still finds the design
    assert design.key in {n.key for n in service.trace_downstream(story.artefact_id).nodes}
