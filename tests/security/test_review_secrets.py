"""Security review: no production credentials; no secrets in prompts,
artefacts, the audit trail or logs.

The made-up credentials below are built from pieces so that no credential-looking literal sits in
the repository (the secret-hygiene scan would flag it).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import httpx
import yaml
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.redaction import default_redactor, scrub, scrub_obj
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.artefacts.hashing import calculate_content_hash
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.sandbox.command_builder import BASE_ENV
from tests.escalation.support import make_workflow
from tests.review_loop.conftest import database_problem, db  # noqa: F401 - fixtures
from tests.security.test_secret_hygiene import PATTERNS

ROOT = Path(__file__).resolve().parents[2]

GITLAB = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
OPENROUTER = "sk-or-v1-" + "0123456789abcdef0123456789abcdef"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
GITHUB = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
SLACK = "xoxb-" + "123456789012-abcdefghijkl"
BEARER = "Bearer " + "abcdefghijklmnopqrstuvwxyz0123456789"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA " + "PRIVATE KEY-----"
PASSWORD_PAIR = "password=" + "hunter2hunter2"
SECRETS = [GITLAB, OPENROUTER, AWS, GITHUB, SLACK, "abcdefghijklmnopqrstuvwxyz0123456789", PEM]
CREDENTIAL_NAME = re.compile(r"(?i)prod|deploy|aws_|azure|gcp|google_application|kube")


# ----- item 5: nothing in configuration, sandbox or prompts is a production credential ---------


def test_configuration_declares_no_production_or_deployment_credential():
    example_names = re.findall(
        r"(?m)^([A-Z][A-Z0-9_]*)=",
        (ROOT / "gtaf_factory" / "resources" / "env.example").read_text("utf-8"),
    )
    assert example_names and not [n for n in example_names if CREDENTIAL_NAME.search(n)]

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text("utf-8"))
    # the dev database, and the API for this machine only (opt-in profile): nothing deploys
    assert set(compose["services"]) == {"postgres", "api"}
    assert compose["services"]["api"]["profiles"] == ["api"]  # never started by a plain `up`
    for service in compose["services"].values():
        assert not service.get("privileged")
        assert not [v for v in service.get("volumes", []) if "docker.sock" in str(v)]
        assert not [k for k in service.get("environment", {}) if CREDENTIAL_NAME.search(k)]
        assert all(str(p).startswith("127.0.0.1:") for p in service.get("ports", []))


def test_the_sandbox_image_and_default_environment_carry_no_credential():
    dockerfile = (ROOT / "gtaf_factory" / "sandbox" / "Dockerfile").read_text("utf-8")
    env_and_args = [
        line for line in dockerfile.splitlines() if line.strip().startswith(("ENV", "ARG"))
    ]
    assert not [
        line
        for line in env_and_args
        if re.search(r"(?i)token|secret|password|api_key|credential", line)
    ]
    # The whole default environment (PYTHONUSERBASE: where a project's installed packages live).
    assert set(BASE_ENV) == {"HOME", "TMPDIR", "LANG", "CI", "PYTHONUSERBASE"}


def test_prompts_hold_no_credentials_and_read_nothing_from_the_environment():
    files = sorted((ROOT / "gtaf_factory" / "prompts").rglob("*.py"))
    assert len(files) >= 8
    for path in files:
        text = path.read_text("utf-8")
        assert not [name for name, pattern in PATTERNS.items() if pattern.search(text)], path
        tree = ast.parse(text)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        }
        assert not names & {"environ", "getenv", "settings"}, path
        imported = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
        }
        assert not [m for m in imported if m.startswith(("gtaf_factory.database", "os"))], path


# ----- item 7: scrubbing -----------------------------------------------------------------------


def test_scrub_masks_every_token_shape_and_leaves_ordinary_text_alone():
    text = (
        f"a {GITLAB} b {OPENROUTER} c {AWS} d {GITHUB} e {SLACK} f {BEARER} g {PEM} "
        f"h {PASSWORD_PAIR}"
    )

    cleaned = scrub(text)

    for secret in (GITLAB, OPENROUTER, AWS, GITHUB, SLACK, "hunter2hunter2", "MIIEowIBAAKCAQEA"):
        assert secret not in cleaned, secret
    assert cleaned.count("[REDACTED]") >= 7
    plain = (
        "Reschedule a missed session; the token budget is a design matter, ids US-001 and DS-001."
    )
    assert scrub(plain) == plain
    nested = scrub_obj({"a": [GITLAB, {"b": OPENROUTER}], "n": 3, "ok": True, "none": None})
    assert GITLAB not in json.dumps(nested) and nested["n"] == 3 and nested["ok"] is True


def test_what_is_sent_to_the_model_is_scrubbed():
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode("utf-8"))
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "ok"}}]})

    adapter = OpenRouterAdapter(
        api_key="k", default_model="m", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    adapter.complete(
        [
            LLMMessage(role=LLMRole.SYSTEM, content="You are the PM agent."),
            LLMMessage(role=LLMRole.USER, content=f"The problem: our key {GITLAB} and {AWS} leak."),
            LLMMessage(role=LLMRole.USER, content=f"repo notes: {PEM} and {PASSWORD_PAIR}"),
        ]
    )

    (body,) = sent
    for secret in (GITLAB, AWS, "hunter2hunter2", "MIIEowIBAAKCAQEA"):
        assert secret not in body
    assert "You are the PM agent." in body and "The problem: our key" in body


def test_a_secret_the_process_knows_is_masked_wherever_it_would_be_stored_or_sent(
    db: Session,  # noqa: F811
):
    default_redactor.register("a-registered-credential-value-12345")
    workflow = make_workflow(db, WorkflowState.NEW)

    audit = AuditService(db).record(
        workflow.workflow_id,
        AuditEventType.FAILURE,
        AuditActorType.SYSTEM,
        actor_id="tool a-registered-credential-value-12345",
        metadata={"message": "failed with a-registered-credential-value-12345"},
    )

    assert "a-registered-credential-value-12345" not in json.dumps(audit.event_metadata)
    assert "a-registered-credential-value-12345" not in (audit.actor_id or "")


def test_the_audit_trail_never_holds_a_token(db: Session):  # noqa: F811
    workflow = make_workflow(db, WorkflowState.NEW)
    metadata = {
        "message": f"push failed: remote said {GITLAB}",
        "details": {"headers": {"Authorization": BEARER}, "log": [OPENROUTER, "fine"]},
        "approval_id": "11111111-1111-1111-1111-111111111111",
        "iteration": 2,
    }

    event = AuditService(db).record(
        workflow.workflow_id,
        AuditEventType.FAILURE,
        AuditActorType.SYSTEM,
        actor_id=f"actor {GITLAB}",
        metadata=metadata,
    )
    db.flush()
    db.refresh(event)

    assert event.event_metadata is not None
    stored = json.dumps(event.event_metadata) + (event.actor_id or "")
    assert not [s for s in SECRETS if s in stored]
    assert event.event_metadata["approval_id"] == metadata["approval_id"]  # the facts survive
    assert event.event_metadata["iteration"] == 2


def test_artefact_content_never_holds_a_token_and_its_hash_is_of_what_is_stored(
    db: Session,  # noqa: F811
):
    workflow = make_workflow(db, WorkflowState.NEW)
    artefacts = ArtefactService(db)
    content = {
        "title": "Reschedule",
        "evidence": [f"the log showed {GITLAB}", {"nested": OPENROUTER}],
        "notes": f"{PASSWORD_PAIR} and {PEM}",
        "count": 3,
    }

    first = artefacts.create(workflow.workflow_id, ArtefactType.RESEARCH, content, "tests")
    second = artefacts.create_version(first.artefact_id, content, "tests")
    db.flush()
    db.refresh(first)
    db.refresh(second)

    for row in (first, second):
        stored = json.dumps(row.content)
        assert not [
            s for s in (GITLAB, OPENROUTER, "hunter2hunter2", "MIIEowIBAAKCAQEA") if s in stored
        ]
        assert row.content["title"] == "Reschedule" and row.content["count"] == 3
        assert row.content_hash == calculate_content_hash(row.content)


# ----- logs ---------------------------------------------------------------------------------------


def test_no_shipped_module_makes_a_logger_that_skips_redaction():
    """``get_logger`` returns a logger with the redacting filter; ``logging.getLogger`` does not.
    Only the redaction module itself may call the latter, and the logging setup, which installs the
    redacting filter on the handler of the root logger (so every logger's records are redacted)."""
    allowed = {
        "gtaf_factory/factory_common/redaction.py",
        "gtaf_factory/factory_common/logging_setup.py",
    }
    offenders = []
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts
        # not shipped: tests, and the git-ignored local folders (clones of target repositories,
        # packaging output, run reports)
        skipped = {"tests", "node_modules", "local_copies", "build", "dist", "reports"}
        if parts[0] in skipped or parts[0].startswith("."):
            continue
        if path.relative_to(ROOT).as_posix() in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "getLogger"
            ):
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    assert offenders == []
