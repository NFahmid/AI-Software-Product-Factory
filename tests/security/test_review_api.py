"""Security review: who may decide a gate, and how the API behaves.

What these prove: a system identity (an agent, the orchestrator, a bot) is refused on every human
gate; the decision only ever enters through the API; request fields have size limits; an
unexpected error returns nothing but an opaque 500 and its log line is redacted.

What they do not prove, on purpose: that the caller is who they say. The ``X-Actor-Id`` header is
self-asserted; the API has no authentication. ``test_a_made_up_human_identity_without_any_
credential_is_rejected`` records that as an expected failure that turns into a failing test the
day authentication is added (docs/architecture.md, operating assumptions and limits).
"""

from __future__ import annotations

import ast
import logging
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.api.policy import get_policy_engine
from gtaf_factory.database.session import get_db
from gtaf_factory.orchestrator.workflows.intervention import is_human_actor_id
from tests.policy_support import make_engine
from tests.review_loop.conftest import database_problem, db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[2]
FAKE_TOKEN = "glpat-" + "Z" * 22  # made up; split so the repository scan does not flag it

GATES = [
    ("approve-product", {}),
    ("reject-product", {"comment": "no"}),
    ("request-product-revision", {"comment": "change it"}),
    ("cancel", {"comment": "stop"}),
    ("resolve-intervention", {"decision": "cancel"}),
    ("address-mr-comments", {}),
]


@pytest.fixture()
def client(db: Session) -> Generator[TestClient, None, None]:  # noqa: F811
    def override_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_policy_engine] = make_engine
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


# ----- item 4: system identities cannot decide a gate -------------------------------------------


@pytest.mark.parametrize(
    "identity",
    [
        "orchestrator",
        "engineer",
        "reviewer",
        "agent:engineer",
        "bot:ci",
        "system",
        "ci-bot@example.com",
        "review.agent@example.com",
        "deploy_service",
        "svc-factory@example.com",
        "factory",
    ],
)
def test_no_system_identity_can_decide_any_human_gate(client: TestClient, identity: str):
    for gate, body in GATES:
        response = client.post(
            f"/workflows/{uuid.uuid4()}/{gate}", json=body, headers={"X-Actor-Id": identity}
        )
        # 403 comes before the workflow is even looked up (a 404 would mean it got through)
        assert response.status_code == 403, (gate, identity, response.status_code)


def test_a_person_gets_past_the_identity_check_to_the_workflow_lookup(client: TestClient):
    for gate, body in GATES:
        response = client.post(
            f"/workflows/{uuid.uuid4()}/{gate}",
            json=body,
            headers={"X-Actor-Id": "dana.reviewer@example.com"},
        )
        assert response.status_code == 404, (gate, response.status_code)  # no such workflow


def test_every_human_gate_needs_an_identity_header(client: TestClient):
    for gate, body in GATES:
        url = f"/workflows/{uuid.uuid4()}/{gate}"
        assert client.post(url, json=body).status_code == 401, gate
        assert client.post(url, json=body, headers={"X-Actor-Id": "  "}).status_code == 401, gate


def test_names_that_mark_a_service_account_are_not_taken_for_people():
    people = ["dana.reviewer@example.com", "alex.reviewer@example.com", "Botha@example.com", "jo"]
    machines = [
        "orchestrator",
        "SYSTEM",
        "agent:x",
        "ai:y",
        "ci_bot@corp.example",
        "deploy-service",
        "robot",
        "llm-runner",
        None,
        "",
        "   ",
    ]

    assert all(is_human_actor_id(p) for p in people)
    assert not any(is_human_actor_id(m) for m in machines)


def test_only_the_human_front_ends_call_the_methods_that_decide_a_gate():
    """The decision enters through an HTTP route, carrying the identity the route derived, or
    through the CLI's gate module (``cli/gates.py``), which records one only after a person chose
    it at a prompt (tests/cli/test_no_auto_approval.py). No agent, graph node or service reaches
    these methods (so none can supply a decision, least of all one parsed out of model text)."""
    deciding = {
        "approve_product",
        "reject_product",
        "request_product_revision",
        "cancel_workflow",
        "resolve_intervention",
    }
    callers: set[str] = set()
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts
        if parts[0] in {".venv", "tests", "node_modules"} or parts[0].startswith("."):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in deciding
            ):
                callers.add(path.relative_to(ROOT).as_posix())
    # plus full automation's decider, which decides only through its own audited door
    # (tests/automation/test_only_automation_decides.py)
    assert callers == {
        "gtaf_factory/api/routes/workflows.py",
        "gtaf_factory/cli/gates.py",
        "gtaf_factory/automation/decider.py",
    }


@pytest.mark.xfail(
    strict=True,
    reason=(
        "FAIL-OPEN, see docs/architecture.md, operating assumptions and limits: the API has no authentication. "
        "X-Actor-Id is a self-asserted name, so anyone who can reach the API can decide a gate "
        "as any person. Remove this marker when real authentication is added."
    ),
)
def test_a_made_up_human_identity_without_any_credential_is_rejected(client: TestClient):
    response = client.post(
        f"/workflows/{uuid.uuid4()}/approve-product",
        json={},
        headers={"X-Actor-Id": "mallory@example.com"},
    )

    assert response.status_code in (401, 403)


# ----- item 13: limits and error responses --------------------------------------------------------


def test_request_fields_have_size_limits(client: TestClient):
    huge = "x" * 60_000
    too_long_title = {"title": "t" * 256, "description": "d"}
    for body in (
        {"title": "t", "description": huge},
        {"title": "t", "description": "d", "context": huge},
        {"title": "t", "description": "d", "source": "s" * 300},
        too_long_title,
    ):
        assert client.post("/workflows", json=body).status_code == 422, list(body)
    headers = {"X-Actor-Id": "dana.reviewer@example.com"}
    for gate in ("approve-product", "reject-product", "request-product-revision", "cancel"):
        response = client.post(
            f"/workflows/{uuid.uuid4()}/{gate}", json={"comment": huge}, headers=headers
        )
        assert response.status_code == 422, gate


def test_malformed_ids_and_bodies_are_422_and_do_not_echo_server_internals(client: TestClient):
    for response in (
        client.get("/workflows/not-a-uuid"),
        client.post("/workflows", json={"title": ""}),
        client.post(
            "/workflows", content=b"{not json", headers={"Content-Type": "application/json"}
        ),
    ):
        assert response.status_code == 422
        text = response.text
        assert "Traceback" not in text and ".py" not in text and "sqlalchemy" not in text.lower()


def test_an_unexpected_error_is_an_opaque_500_and_its_log_line_is_redacted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    from gtaf_factory.orchestrator.workflows.service import WorkflowService

    def boom(self, workflow_id, **_):  # type: ignore[no-untyped-def]
        raise RuntimeError(f"cannot reach the database with token {FAKE_TOKEN} at /srv/secret/path")

    monkeypatch.setattr(WorkflowService, "get_workflow", boom)

    with caplog.at_level(logging.ERROR):
        response = client.get(f"/workflows/{uuid.uuid4()}")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal server error."
    assert body["error"]["category"] == "UNKNOWN"  # uniform error body (FR-19), no internals
    assert FAKE_TOKEN not in response.text and "/srv/secret" not in response.text
    assert "Unhandled exception" in caplog.text  # it was logged ...
    assert FAKE_TOKEN not in caplog.text  # ... without the token, traceback included
    assert "[REDACTED]" in caplog.text


def test_not_found_and_conflict_bodies_carry_a_plain_message_only(client: TestClient):
    missing = client.get(f"/workflows/{uuid.uuid4()}")
    assert missing.status_code == 404
    # the uniform error body (FR-19): the plain message plus the category / workflow / state
    assert set(missing.json()) == {"detail", "error"} and "Traceback" not in missing.text
