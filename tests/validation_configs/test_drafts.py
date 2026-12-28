"""Generated CI check lists: drafted from the repository, used only once a person approved them."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.validation_config_draft import (
    ValidationConfigDraft,
    ValidationConfigStatus,
)
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.session import engine as db_engine
from gtaf_factory.orchestrator.validation_configs.service import (
    ValidationConfigPending,
    ValidationConfigService,
    draft_yaml,
)
from gtaf_factory.schemas.repo_profile import CommandHint
from gtaf_factory.validation_engine.errors import ValidationConfigError

PROJECT = "team/new-repo"
COMMANDS = [
    CommandHint(kind="test", command="pytest -q", source="AGENTS.md"),
    CommandHint(kind="lint", command="ruff check .", source="AGENTS.md"),
    CommandHint(kind="format", command="ruff format --check .", source="AGENTS.md"),
    CommandHint(kind="run", command="python -m app", source="README.md"),
]


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


@pytest.fixture()
def workflow(db: Session) -> Workflow:
    row = Workflow(name="drafts", created_by="tester")
    db.add(row)
    db.flush()
    return row


def service(db: Session, tmp_path: Path) -> ValidationConfigService:
    return ValidationConfigService(db, config_dir=tmp_path)  # an empty folder: no hand-written file


def test_the_draft_orders_checks_and_only_blocks_on_real_checks() -> None:
    text = draft_yaml(PROJECT, COMMANDS)

    assert text is not None
    assert text.index("ruff check .") < text.index("ruff format") < text.index("pytest -q")
    assert "python -m app" not in text  # a "run" command is not a check
    assert "required: false" in text  # formatting is reported, never blocking


def test_nothing_usable_gives_no_draft() -> None:
    assert draft_yaml(PROJECT, [CommandHint(kind="run", command="make dev", source="x")]) is None


def test_a_draft_is_not_used_until_approved(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None and draft.status is ValidationConfigStatus.DRAFT

    with pytest.raises(ValidationConfigPending):
        configs.load(PROJECT)
    assert configs.effective_commands(PROJECT) is None

    configs.decide(draft.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)

    config = configs.load(PROJECT)
    assert [c.name for c in config.checks] == ["lint", "format", "test"]
    effective = configs.effective_commands(PROJECT)
    assert effective is not None and effective[0] == ["pytest", "-q"]
    events = set(
        db.scalars(
            select(AuditEvent.event_type).where(AuditEvent.workflow_id == workflow.workflow_id)
        )
    )
    assert {
        AuditEventType.VALIDATION_CONFIG_DRAFTED,
        AuditEventType.VALIDATION_CONFIG_DECIDED,
    } <= events


def test_a_draft_changed_after_approval_is_refused(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None
    configs.decide(draft.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)
    row = db.get(ValidationConfigDraft, draft.draft_id)
    assert row is not None
    row.content = row.content.replace("pytest -q", "true")
    db.flush()

    with pytest.raises(ValidationConfigError, match="changed after approval"):
        configs.load(PROJECT)


def test_a_hand_written_file_always_wins(db: Session, workflow: Workflow, tmp_path: Path) -> None:
    (tmp_path / "team").mkdir()
    (tmp_path / "team" / "new-repo.yaml").write_text(
        "version: 1\nchecks:\n  - name: test\n    command: pytest\n", encoding="utf-8"
    )
    configs = service(db, tmp_path)

    assert (
        configs.ensure_draft(PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None)
        is None
    )
    assert [c.command for c in configs.load(PROJECT).checks] == ["pytest"]


def test_a_decided_draft_cannot_be_decided_again(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None
    configs.decide(draft.draft_id, approve=False, by="person", workflow_id=workflow.workflow_id)

    with pytest.raises(ValidationConfigError):
        configs.decide(draft.draft_id, approve=True, by="x", workflow_id=workflow.workflow_id)
    with pytest.raises(ValidationConfigPending, match="rejected"):
        configs.load(PROJECT)


# ----- npm projects get their own image and a fetch-once install ---------------------------------


def _npm_hints() -> list[CommandHint]:
    return [
        CommandHint(kind="test", command="npm test", source="package.json"),
        CommandHint(kind="build", command="npm run build", source="package.json"),
    ]


def test_an_npm_project_is_checked_in_the_npm_image_after_a_network_install() -> None:
    text = draft_yaml("group/web", _npm_hints(), lockfile=True)

    assert text is not None
    assert "image: ai-factory-node-npm:" in text  # the bundle's tag changes with each image build
    assert "command: npm ci --no-audit --no-fund" in text
    assert "network: proxy" in text


def test_an_npm_project_without_a_lock_file_installs_without_writing_one() -> None:
    text = draft_yaml("group/web", _npm_hints(), lockfile=False)

    assert text is not None
    assert "command: npm install --no-save --no-audit --no-fund" in text
    assert "npm ci" not in text


# ----- a repository in folders: each check runs where it belongs ---------------------------------

TWO_PARTS = [
    CommandHint(
        kind="test", command="python -m pytest -q", source="AGENTS.md", directory="backend"
    ),
    CommandHint(kind="test", command="npx jest", source="AGENTS.md", directory="frontend"),
    CommandHint(
        kind="typecheck", command="npx tsc --noEmit", source="AGENTS.md", directory="frontend"
    ),
    CommandHint(
        kind="lint", command="npx eslint", source="AGENTS.md", directory="frontend", advisory=True
    ),
]


def checks_of(text: str) -> dict[str, dict]:  # type: ignore[type-arg]
    import yaml

    return {c["name"]: c for c in yaml.safe_load(text)["checks"]}


def test_each_check_runs_in_its_folder_and_each_npm_folder_gets_its_own_install() -> None:
    text = draft_yaml(PROJECT, TWO_PARTS, lockfiles=["frontend/package-lock.json"])

    assert text is not None
    checks = checks_of(text)
    assert list(checks)[0] == "frontend-install"  # the install comes first
    assert checks["frontend-install"]["working_directory"] == "frontend"
    assert (
        checks["frontend-install"]["command"] == "npm ci --no-audit --no-fund --ignore-scripts"
    )  # lock file there
    assert checks["frontend-install"]["network"] == "proxy"
    assert checks["backend-test"]["working_directory"] == "backend"
    assert checks["frontend-test"]["working_directory"] == "frontend"
    assert "image: ai-factory-node-npm:" in text  # the bundle's tag changes with each image build
    # The repository calls its lint advisory: reported, never blocking.
    assert checks["frontend-lint"]["required"] is False


def test_a_lock_file_in_another_folder_does_not_count() -> None:
    text = draft_yaml(PROJECT, TWO_PARTS, lockfiles=["backend/package-lock.json"])

    assert text is not None
    assert checks_of(text)["frontend-install"]["command"].startswith("npm install --no-save")


def node_npm_image() -> str:
    """The Node image the shipped ``node-npm`` bundle names (bumped with the bundle)."""
    import yaml

    bundle = (
        Path(__file__).resolve().parents[2] / "gtaf_factory/sandbox/bundles/node-npm/bundle.yaml"
    )
    return str(yaml.safe_load(bundle.read_text(encoding="utf-8"))["image"])


def test_the_engineering_run_gets_every_test_check_with_its_folder(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, TWO_PARTS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None
    configs.decide(draft.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)

    steps = configs.effective_steps(PROJECT)

    assert steps is not None and steps.image == node_npm_image()
    assert [(s.name, s.working_directory) for s in steps.setup] == [
        ("frontend-install", "frontend")
    ]
    assert [(s.name, s.argv, s.working_directory) for s in steps.tests] == [
        ("backend-test", ["python", "-m", "pytest", "-q"], "backend"),
        ("frontend-test", ["npx", "jest"], "frontend"),
    ]
    effective = configs.effective_commands(PROJECT)
    assert effective is not None
    assert "cd frontend && npx tsc --noEmit" in effective[1]  # what the coding agent is told


# ----- a draft from an older reading is replaced -------------------------------------------


def profile(db: Session, sha: str) -> uuid.UUID:
    from gtaf_factory.database.models.repo_profile import RepoProfile

    row = RepoProfile(
        project_path=PROJECT,
        branch="main",
        commit_sha=sha * 40,
        schema_version="repo-profile/7",
        prompt_version="p",
        content={},
        content_hash=sha * 64,
    )
    db.add(row)
    db.flush()
    return row.profile_id


def test_a_new_profile_with_a_different_check_list_replaces_the_old_draft(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    first = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=profile(db, "a")
    )
    assert first is not None
    configs.decide(first.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)

    second = configs.ensure_draft(
        PROJECT, TWO_PARTS, workflow_id=workflow.workflow_id, profile_id=profile(db, "b")
    )

    assert second is not None and second.draft_id != first.draft_id
    assert second.status is ValidationConfigStatus.DRAFT
    with pytest.raises(ValidationConfigPending):  # the new list needs a decision
        configs.load(PROJECT)


def test_the_same_check_list_keeps_its_decision(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    first = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=profile(db, "a")
    )
    assert first is not None
    configs.decide(first.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)

    again = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=profile(db, "b")
    )

    assert again is None  # nothing pending: the approved list still stands
    assert [c.name for c in configs.load(PROJECT).checks] == ["lint", "format", "test"]


def test_a_check_list_that_failed_its_run_is_replaced_by_a_different_draft(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    first = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert first is not None
    configs.decide(first.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)

    # Not failed: a different draft from no new profile keeps the approved list.
    assert (
        configs.ensure_draft(PROJECT, TWO_PARTS, workflow_id=workflow.workflow_id, profile_id=None)
        is None
    )

    configs.record_verification(
        first.draft_id,
        {"ok": False, "checks": [{"name": "test", "command": "x", "outcome": "REJECTED"}]},
        workflow_id=workflow.workflow_id,
    )
    second = configs.ensure_draft(
        PROJECT, TWO_PARTS, workflow_id=workflow.workflow_id, profile_id=None
    )

    assert second is not None and second.draft_id != first.draft_id
    assert second.status is ValidationConfigStatus.DRAFT


def _approved_and_timed_out(
    db: Session, workflow: Workflow, tmp_path: Path
) -> tuple[ValidationConfigService, ValidationConfigDraft]:
    """An approved draft whose sandbox run timed out on ``test``."""
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None
    configs.decide(draft.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)
    configs.record_verification(
        draft.draft_id,
        {"ok": False, "checks": [{"name": "test", "command": "x", "outcome": "TIMEOUT"}]},
        workflow_id=workflow.workflow_id,
    )
    row = db.get(ValidationConfigDraft, draft.draft_id)
    assert row is not None
    return configs, row


def test_a_mechanical_repair_keeps_the_approval(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    from gtaf_factory.orchestrator.validation_configs.repair import repair_check_list

    configs, row = _approved_and_timed_out(db, workflow, tmp_path)
    repair = repair_check_list(row.content, row.verification)
    assert repair is not None

    configs.revise(
        row.draft_id, repair.text, workflow_id=workflow.workflow_id, changes=repair.changes
    )

    assert row.content == repair.text
    assert row.status is ValidationConfigStatus.APPROVED
    assert row.verification is None
    assert configs.load(PROJECT) is not None  # the hash matches the repaired text


@pytest.mark.parametrize(
    "other",
    [
        # The repair plus a changed command: a new command was never approved.
        lambda before, repaired: repaired.replace("pytest -q", "python -m pytest -q --co"),
        lambda before, repaired: repaired.replace("ruff check .", "ruff check --fix ."),
        # The approved text itself, re-sent as a "repair" with its verification cleared.
        lambda before, repaired: before,
    ],
    ids=["changed-test", "changed-lint", "not-repaired"],
)
def test_any_other_text_needs_a_new_approval(
    db: Session, workflow: Workflow, tmp_path: Path, other: Callable[[str, str], str]
) -> None:
    from gtaf_factory.orchestrator.validation_configs.repair import repair_check_list

    configs, row = _approved_and_timed_out(db, workflow, tmp_path)
    repair = repair_check_list(row.content, row.verification)
    assert repair is not None
    before = row.content

    with pytest.raises(ValidationConfigError, match="not a mechanical repair"):
        configs.revise(
            row.draft_id,
            other(before, repair.text),
            workflow_id=workflow.workflow_id,
            changes=["x"],
        )

    assert row.content == before
    assert row.verification is not None


def test_without_a_failed_run_there_is_nothing_to_repair(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    draft = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert draft is not None
    configs.decide(draft.draft_id, approve=True, by="person", workflow_id=workflow.workflow_id)
    row = db.get(ValidationConfigDraft, draft.draft_id)
    assert row is not None
    edited = row.content.replace("pytest -q", "pytest -q -x")

    with pytest.raises(ValidationConfigError, match="not a mechanical repair"):
        configs.revise(row.draft_id, edited, workflow_id=workflow.workflow_id, changes=["x"])


def test_an_undecided_draft_is_replaced_by_a_different_one(
    db: Session, workflow: Workflow, tmp_path: Path
) -> None:
    configs = service(db, tmp_path)
    first = configs.ensure_draft(
        PROJECT, COMMANDS, workflow_id=workflow.workflow_id, profile_id=None
    )
    assert first is not None and first.status is ValidationConfigStatus.DRAFT

    second = configs.ensure_draft(
        PROJECT, TWO_PARTS, workflow_id=workflow.workflow_id, profile_id=None
    )

    assert second is not None and second.draft_id != first.draft_id
    assert second.content != first.content
