"""The request's files through an engineering run: they reach the coding agent, are recorded by
name, and never reach the branch.

Real GitLabService and git (local bare remote), real database, a scripted coding agent.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.orchestrator.engineer.attachment_guard import copied_attachments
from tests.engineering.run_support import BRANCH, RunEnv, ScriptedHarness, make_run_env
from tests.engineering.test_run_engineering import artefacts_of, audit_names, run

PNG = b"\x89PNG\r\n\x1a\n mockup bytes"
SPEC = b"The date picker must not offer past dates.\n"
FILES = [
    PreparedAttachment(
        "home.png",
        AttachmentKind.IMAGE,
        AttachmentPurpose.MOCKUP,
        "image/png",
        PNG,
        notes="A corrected description: the button is green.",
        notes_edited=True,
    ),
    PreparedAttachment(
        "spec.md", AttachmentKind.TEXT, AttachmentPurpose.REFERENCE, "text/markdown", SPEC
    ),
]


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    made = make_run_env(tmp_path, db)
    AttachmentService(db).add(made.workflow_id, FILES)
    db.commit()
    return made


def with_harness(env: RunEnv, act: Callable[[Path], None] | None = None) -> ScriptedHarness:
    harness = ScriptedHarness(act=act)
    object.__setattr__(env.deps, "harness", harness)
    env.harness = harness
    return harness


def test_the_coding_agent_gets_the_files_and_the_record_only_names_them(env: RunEnv) -> None:
    harness = with_harness(env)

    result = run(env)

    assert result.status == "SUCCEEDED", (result.failed_phase, result.error_message)
    (task, _workspace) = harness.calls[0]
    assert [(a.filename, a.content) for a in task.attachments] == [
        ("home.png", PNG),
        ("spec.md", SPEC),
    ]
    assert "## Files attached to the request" in task.instructions
    assert "home.png (mockup, image): .ai-factory/attachments/home.png" in task.instructions
    assert "the button is green" in task.instructions  # the person's own correction
    assert "must not offer past dates" not in task.instructions  # the file itself is attached
    assert "Never copy, move or save an attached file" in task.instructions

    (record,) = artefacts_of(env, ArtefactType.ENGINEERING_TASK)
    assert record.prompt_version == "engineer-task-v14"
    assert record.content["attachments"] == [
        {"filename": "home.png", "sha256": hashlib.sha256(PNG).hexdigest()},
        {"filename": "spec.md", "sha256": hashlib.sha256(SPEC).hexdigest()},
    ]
    stored = json.dumps(record.content)
    assert "mockup bytes" not in stored and "must not offer past dates" not in stored


@pytest.mark.parametrize("target", ["static/hero.png", "app.py"])
def test_a_change_that_holds_a_copy_of_a_file_is_never_pushed(env: RunEnv, target: str) -> None:
    def copy_it(repo: Path) -> None:
        path = repo / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PNG)

    with_harness(env, copy_it)
    before = env.remote_heads()

    result = run(env)

    assert result.status != "SUCCEEDED"
    assert env.remote_heads() == before and BRANCH not in env.remote_heads()
    failed = [c for c in result.policy_checks if not c.passed]
    assert failed and f"{target}: a copy of the attached file home.png" in failed[0].violations
    assert result.failure is not None
    assert result.failure["category"] == "POLICY_VIOLATION", result.failure
    assert result.failure["reason"] == "INTEGRITY"
    assert "policy_check" in audit_names(env)


def test_a_workflow_without_files_gets_the_same_task_as_before(tmp_path: Path, db: Session) -> None:
    plain = make_run_env(tmp_path, db)
    harness = with_harness(plain)

    result = run(plain)

    assert result.status == "SUCCEEDED", (result.failed_phase, result.error_message)
    task = harness.calls[0][0]
    assert task.attachments == [] and "attach" not in task.instructions.lower()
    (record,) = artefacts_of(plain, ArtefactType.ENGINEERING_TASK)
    assert record.prompt_version == "engineer-task-v13" and "attachments" not in record.content


def test_only_exact_copies_are_found(tmp_path: Path) -> None:
    from gtaf_factory.agents.engineer.models import CodingAttachment

    attachments = [
        CodingAttachment(filename="a.png", sha256=hashlib.sha256(PNG).hexdigest(), content=PNG)
    ]
    (tmp_path / "copy.bin").write_bytes(PNG)
    (tmp_path / "same-size.bin").write_bytes(PNG[::-1])
    (tmp_path / "longer.bin").write_bytes(PNG + b"x")
    (tmp_path / "folder").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "copy.bin")
    changed = ["copy.bin", "same-size.bin", "longer.bin", "folder", "link", "deleted.png"]

    assert copied_attachments(tmp_path, changed, attachments) == [
        "copy.bin: a copy of the attached file a.png"
    ]
    assert copied_attachments(tmp_path, changed, []) == []
