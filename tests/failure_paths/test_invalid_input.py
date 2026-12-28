"""FR-19 category 1: invalid input.

Rejected, no change: a 422 with the uniform error body, and not one row created.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Approval, Artefact, AuditEvent, Checkpoint, Workflow
from tests.failure_paths.conftest import HUMAN, count, new_workflow

GOOD = {"title": "A title", "description": "A problem statement."}

BAD_BODIES = {
    "missing everything": {},
    "missing description": {"title": "t"},
    "empty title": {"title": "", "description": "d"},
    "empty description": {"title": "t", "description": ""},
    "blank title": {"title": "   ", "description": "d"},
    "blank description": {"title": "t", "description": " \n\t "},
    "title too long": {"title": "t" * 256, "description": "d"},
    "description too long": {"title": "t", "description": "d" * 50_001},
    "context too long": {"title": "t", "description": "d", "context": "c" * 20_001},
    "source too long": {"title": "t", "description": "d", "source": "s" * 256},
    "title is a number": {"title": 123, "description": "d"},
    "description is a list": {"title": "t", "description": ["d"]},
    "context is an object": {"title": "t", "description": "d", "context": {"a": 1}},
}


def tables(db: Session) -> dict[str, int]:
    return {
        m.__name__: count(db, m) for m in (Workflow, Artefact, AuditEvent, Checkpoint, Approval)
    }


@pytest.mark.parametrize("name", sorted(BAD_BODIES))
def test_a_bad_workflow_request_is_refused_and_creates_nothing(
    client: TestClient, db: Session, name: str
) -> None:
    before = tables(db)

    response = client.post("/workflows", json=BAD_BODIES[name])

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["category"] == "INVALID_INPUT"
    assert error["workflow_id"] is None and error["state"] is None
    assert error["message"]
    assert tables(db) == before  # nothing created, nothing audited


def test_a_body_that_is_not_json_is_refused_without_echoing_it(
    client: TestClient, db: Session
) -> None:
    before = tables(db)

    response = client.post(
        "/workflows",
        content=b"{this is not json, secret=hunter2",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["category"] == "INVALID_INPUT"
    assert "hunter2" not in response.text  # the refused body is not sent back
    assert tables(db) == before


def test_an_oversized_request_does_not_echo_the_oversized_text(client: TestClient) -> None:
    response = client.post("/workflows", json={"title": "t", "description": "X" * 50_001})

    assert response.status_code == 422
    assert "XXXXXXXXXX" not in response.text  # the length error names the limit, not the input


def test_the_error_body_is_the_uniform_shape_with_the_old_detail_kept(client: TestClient) -> None:
    body = client.post("/workflows", json={}).json()

    assert set(body) == {"detail", "error"}
    assert set(body["error"]) == {"category", "message", "workflow_id", "state"}
    assert isinstance(body["detail"], list) and body["detail"][0]["loc"]


def test_a_bad_request_does_not_disturb_an_existing_workflow(
    client: TestClient, db: Session
) -> None:
    workflow_id = new_workflow(client)
    before = tables(db)

    client.post("/workflows", json=BAD_BODIES["empty title"])

    assert tables(db) == before
    assert client.get(f"/workflows/{workflow_id}").json()["current_state"] == "NEW"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("approve-product", {"comment": "x" * 10_001}),
        ("reject-product", {"comment": 5}),
        ("request-product-revision", {}),  # a revision needs a comment
        ("request-product-revision", {"comment": "   "}),  # ... that says something
        ("cancel", {"comment": ["a"]}),
    ],
)
def test_a_bad_decision_body_is_refused_and_records_nothing(
    client: TestClient, db: Session, path: str, body: dict
) -> None:
    workflow_id = new_workflow(client)
    before = tables(db)

    response = client.post(f"/workflows/{workflow_id}/{path}", json=body, headers=HUMAN)

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["category"] == "INVALID_INPUT"
    assert error["workflow_id"] == workflow_id and error["state"] == "NEW"
    assert tables(db) == before


def test_an_unknown_workflow_is_a_404_with_the_same_body(client: TestClient) -> None:
    response = client.get("/workflows/00000000-0000-4000-8000-000000000000")

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["category"] == "INVALID_INPUT"
    assert error["workflow_id"] == "00000000-0000-4000-8000-000000000000"
    assert error["state"] is None


def test_a_malformed_workflow_id_is_refused(client: TestClient) -> None:
    response = client.get("/workflows/not-a-uuid")

    assert response.status_code == 422
    assert response.json()["error"]["category"] == "INVALID_INPUT"
