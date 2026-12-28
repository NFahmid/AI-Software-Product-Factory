"""Cross-cutting FR-19 checks that apply to every injected failure (Phase C of the task).

* diagnostics without leaks: a failure whose message carries a secret leaves no trace of it in the
  API body, the stored execution, the audit trail or the log;
* the fault-injection facility cannot be switched on by shipped code or configuration;
* an API failure always has the uniform body and never a stack trace.
"""

from __future__ import annotations

import ast
import logging
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import AgentExecution
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)
from tests.failure_paths.conftest import audit_of, new_workflow
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_pm_run_endpoint import valid_pm_response

ROOT = Path(__file__).resolve().parents[2]
# Secret-shaped values, assembled here so the repository's secret scanner stays quiet.
GITLAB_TOKEN = "glpat-" + "AbCdEfGhIjKlMnOpQrSt"
OPENROUTER_KEY = "sk-or-v1-" + "0123456789abcdef0123456789abcdef"
URL_WITH_PASSWORD = "https://oauth2:" + "s3cr3tPassw0rd" + "@gitlab.example.com/group/project.git"
LEAKS = (GITLAB_TOKEN, OPENROUTER_KEY, "s3cr3tPassw0rd")


def stored_everywhere(db: Session, workflow_id: str, response: Any) -> str:
    parts = [response.text]
    parts += [str(e.event_metadata) for e in audit_of(db, workflow_id)]
    parts += [
        f"{x.error_message}"
        for x in db.scalars(
            select(AgentExecution).where(AgentExecution.workflow_id == uuid.UUID(workflow_id))
        )
    ]
    return "\n".join(parts)


@pytest.mark.parametrize(
    "fault",
    [
        LLMServerError(f"upstream said 503 for key {OPENROUTER_KEY}"),
        LLMConnectionError(f"could not reach {URL_WITH_PASSWORD}"),
        LLMRateLimitError(f"429 for bearer {GITLAB_TOKEN}"),
        LLMTimeoutError(f"timed out calling with {OPENROUTER_KEY}"),
        LLMAuthenticationError(f"rejected {OPENROUTER_KEY} / {URL_WITH_PASSWORD}"),
    ],
    ids=["5xx", "connection", "rate limit", "timeout", "rejected key"],
)
def test_a_failure_message_that_contains_a_secret_leaks_it_nowhere(
    client: TestClient,
    db: Session,
    fake_llm: FakeLLMProvider,
    caplog: pytest.LogCaptureFixture,
    fault: Exception,
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [fault] * 10

    with caplog.at_level(logging.DEBUG):
        response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code in (429, 502, 504)
    everything = stored_everywhere(db, workflow_id, response) + caplog.text
    for secret in LEAKS:
        assert secret not in everything, f"{secret[:10]}... leaked"
    # ... while the diagnostics stay useful: the category and the stage are still there
    assert response.json()["error"]["category"] in {"LLM_API_ERROR", "RATE_LIMITED", "TIMEOUT"}
    assert response.json()["detail"]


def test_an_unexpected_error_returns_the_uniform_opaque_body(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.orchestrator.workflows.service import WorkflowService

    def boom(self: Any, workflow_id: Any, **_: Any) -> None:
        raise RuntimeError(f"db password is {GITLAB_TOKEN} at /srv/private/path.py line 3")

    monkeypatch.setattr(WorkflowService, "get_workflow", boom)

    response = client.get(f"/workflows/{uuid.uuid4()}")

    body = response.json()
    assert response.status_code == 500
    assert set(body) == {"detail", "error"} and body["error"]["category"] == "UNKNOWN"
    assert GITLAB_TOKEN not in response.text and "/srv/private" not in response.text
    assert "Traceback" not in response.text


def test_every_error_status_carries_the_uniform_body(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    cases = [
        client.get(f"/workflows/{uuid.uuid4()}"),  # 404
        client.post(f"/workflows/{workflow_id}/approve-product", json={}),  # 401 no identity
        client.post(
            f"/workflows/{workflow_id}/approve-product", json={}, headers={"X-Actor-Id": "x"}
        ),
        client.post("/workflows", json={}),  # 422
        client.post(f"/workflows/{workflow_id}/run-design"),  # 409
    ]
    statuses = {r.status_code for r in cases}
    assert {404, 401, 409, 422} <= statuses
    for response in cases:
        if response.status_code >= 400:
            error = response.json()["error"]
            assert set(error) == {"category", "message", "workflow_id", "state"}
            assert error["category"] and "Traceback" not in response.text


# ----- the fault injection facility is test-only -----

SHIPPED = (
    "agents", "api", "database", "engineering", "factory_common", "integrations", "orchestrator",
    "policy_engine", "prompts", "sandbox", "schemas", "scripts", "validation_engine",
)  # fmt: skip


FORBIDDEN_TEST_PACKAGES = ("tests.engineering", "tests.failure_paths", "tests.fakes")


def test_no_shipped_module_imports_test_code() -> None:
    offenders = []
    for package in SHIPPED:
        for path in (ROOT / "gtaf_factory" / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                    if isinstance(node, ast.ImportFrom)
                    else []
                )
                if any(n.startswith(FORBIDDEN_TEST_PACKAGES) for n in names):
                    offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, offenders


def test_the_new_retry_code_has_no_switch_in_the_environment() -> None:
    """The retry helper takes its attempts from the policy file and nothing else: no env var, no
    setting and no flag turns a failure or a retry on or off."""
    source = (
        ROOT / "gtaf_factory" / "orchestrator" / "agent_executions" / "llm_retry.py"
    ).read_text("utf-8")
    assert "environ" not in source and "getenv" not in source
    names = re.findall(
        r"^#?\s*([A-Z][A-Z0-9_]*)=",
        (ROOT / "gtaf_factory" / "resources" / "env.example").read_text(),
        re.M,
    )
    assert not [n for n in names if re.search(r"(^|_)(fault|inject|chaos)", n, re.I)]


def test_the_injector_refuses_to_exist_outside_a_test_session() -> None:
    import subprocess
    import sys

    code = "from tests.engineering.fault_injection import FaultInjector\nFaultInjector()\n"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert done.returncode != 0 and "only available inside a pytest session" in done.stderr
