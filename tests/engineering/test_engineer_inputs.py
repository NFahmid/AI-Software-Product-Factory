"""The hand-written inputs, the local remote, the CLI's safety defaults and its summary."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.engineering.engineer_cli import (
    CHECKLIST,
    format_summary,
    parse_args,
    resolve_push,
)
from gtaf_factory.engineering.local_remote import LocalGitLabApi, create_fixture_remote
from gtaf_factory.engineering.seed import load_dataset, seed_workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.design.readiness import evaluate_design_readiness
from gtaf_factory.orchestrator.engineer import EngineeringContextAssembler
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunResult, EngineeringSettings
from gtaf_factory.orchestrator.validation import ArtefactValidator
from tests.engineering.run_support import FIXTURE_REPO, git

# ----- the dataset ------------------------------------------------------------------------


def test_the_story_and_design_pass_the_existing_validators(db: Session) -> None:
    seeded = seed_workflow(db, load_dataset())

    assert ArtefactValidator().validate(ArtefactType.USER_STORY, seeded.story.content).valid
    story = seeded.story.content
    assert len(story["acceptance_criteria"]) == 3

    readiness = evaluate_design_readiness(seeded.design, seeded.story, ArtefactService(db))
    assert readiness.valid, readiness.errors
    covered = {s["acceptance_criteria_ref"] for s in seeded.design.content["test_scenarios"]}
    assert covered == set(story["acceptance_criteria"])


def test_seeding_leaves_an_approved_workflow_ready_for_implementation(db: Session) -> None:
    seeded = seed_workflow(db, load_dataset())

    assert seeded.workflow.current_state is WorkflowState.READY_FOR_IMPLEMENTATION
    approvals = db.scalars(select(Approval).where(Approval.workflow_id == seeded.workflow_id)).all()
    assert len(approvals) == 1 and approvals[0].approved_by.startswith("seed:")
    transitions = db.scalars(
        select(AuditEvent).where(
            AuditEvent.workflow_id == seeded.workflow_id,
            AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
        )
    ).all()
    assert len(transitions) == 6  # NEW -> ... -> READY_FOR_IMPLEMENTATION, every step audited
    assert seeded.design.parent_ids == [str(seeded.story.artefact_id)]
    assert seeded.design.content["source_story_id"] == str(seeded.story.artefact_id)


def test_the_assembler_accepts_the_seeded_workflow(db: Session, tmp_path: Path) -> None:
    seeded = seed_workflow(db, load_dataset())
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")

    assembled = EngineeringContextAssembler(
        db, model="m", provider="p", timeout_seconds=60, repo_name="local/reading-schedule"
    )(seeded.workflow_id, 1, repo)

    assert assembled.task.story_id == "US-001" and assembled.task.design_id == "DS-001"
    assert len(assembled.task.acceptance_criteria) == 3


def test_the_repository_entry_names_both_targets() -> None:
    dataset = load_dataset()
    assert dataset.repository_config().name == "demo/reading-schedule"
    assert dataset.repository_config(local=True).name == "local/reading-schedule"
    assert dataset.repository_config().test_command[0] == "pytest"


# ----- the local remote -------------------------------------------------------------------


def test_the_fixture_remote_is_a_bare_repository_on_main(tmp_path: Path) -> None:
    bare = create_fixture_remote(FIXTURE_REPO, tmp_path)

    assert git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert git(bare, "branch", "--list", "main").endswith("main")
    files = git(bare, "ls-tree", "-r", "--name-only", "main").split()
    assert {"app.py", "test_app.py", "pyproject.toml"} <= set(files)
    assert not [f for f in files if "__pycache__" in f]


def test_the_local_api_has_no_merge_requests(tmp_path: Path) -> None:
    api = LocalGitLabApi("mr", create_fixture_remote(FIXTURE_REPO, tmp_path))

    assert api.find_open_mrs(1, "a", "main") == []
    with pytest.raises(NotImplementedError):
        api.create_mr(1, source_branch="a", target_branch="main", title="t", description="d")


# ----- the CLI ----------------------------------------------------------------------------


def test_exactly_one_input_is_required() -> None:
    with pytest.raises(SystemExit):
        parse_args([])
    with pytest.raises(SystemExit):
        parse_args(["--seed", "--workflow-id", "x"])
    args = parse_args(["--seed"])
    assert args.repo == "local" and not args.allow_push and not args.dry_run  # safe defaults


def test_pushing_to_a_real_remote_needs_allow_push():
    for repo, dry_run, allow_push, expected in [
        ("local", False, False, True),  # never leaves this machine
        ("local", True, False, False),
        ("gitlab", False, False, False),  # no --allow-push: no push to a real remote
        ("gitlab", False, True, True),
        ("gitlab", True, True, False),  # a dry run wins
    ]:
        push, notice = resolve_push(repo=repo, dry_run=dry_run, allow_push=allow_push)
        assert push is expected
        assert (notice is not None) == (repo == "gitlab" and not dry_run and not allow_push)


def test_the_summary_shows_the_facts_and_the_manual_checklist() -> None:
    result = EngineeringRunResult(
        run_id="eng-1",
        workflow_id="wf",
        iteration=1,
        status="SUCCEEDED",
        story_id="US-001",
        branch="ai-factory/US-001-x",
        commit_sha="abc123",
        pushed=True,
        changed_files=["app.py"],
        input_tokens=10,
        output_tokens=2,
        estimated_cost_usd=0.01,
        duration_seconds=12.5,
    )
    text = format_summary(result)

    for fact in ("eng-1", "ai-factory/US-001-x", "abc123", "app.py", "$0.01", "12.5s"):
        assert fact in text
    assert all(item in text for item in CHECKLIST)


def test_a_failed_summary_names_the_phase_and_category() -> None:
    result = EngineeringRunResult(
        run_id="eng-2",
        workflow_id="wf",
        iteration=1,
        failed_phase="baseline",
        error_category="VALIDATION_FAILED",
        error_message="BASELINE_FAILING: boom",
    )
    summary = format_summary(result)
    assert "FAILED in 'baseline': [VALIDATION_FAILED] BASELINE_FAILING: boom" in summary


def test_settings_parse_the_allowlist_and_the_test_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGINEERING_ALLOWED_PROJECTS", " Group/Proj , other/one ,")
    monkeypatch.setenv("ENGINEERING_TEST_COMMAND", "pytest -q tests")
    settings = EngineeringSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.allowed_projects == {"group/proj", "other/one"}
    assert settings.test_command == ["pytest", "-q", "tests"]
    assert settings.engineering_push_on_test_failure is False  # the safe default
