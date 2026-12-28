"""Tests for the Engineering context assembler.

Runs against the real PostgreSQL test database with each test isolated in a rolled-back
savepoint (same pattern as tests/test_artefact_service.py). No network, no model calls.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.context import (
    ContextTooLargeError,
    NoReviewFeedbackError,
    ReviewNotActionableError,
)
from gtaf_factory.agents.engineer.models import CodingTask
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.engineer import (
    ArtefactMismatchError,
    DesignNotReadyError,
    EngineeringContextAssembler,
    StoryNotApprovedError,
    WorkflowNotReadyError,
    assemble_coding_task,
)
from tests.agents.engineer.context.conftest import SECRET, budget
from tests.test_design_agent import STORY, valid_design

REVIEW = json.loads(Path("gtaf_factory/schemas/fixtures/review.json").read_text(encoding="utf-8"))[
    "valid"
]
RESEARCH = json.loads(
    Path("gtaf_factory/schemas/fixtures/research.json").read_text(encoding="utf-8")
)["valid"]


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


class World:
    """One workflow with an approved story and a design, ready for implementation."""

    def __init__(self, db: Session, state: WorkflowState = WorkflowState.READY_FOR_IMPLEMENTATION):
        self.db = db
        self._tick = 0
        self.artefacts = ArtefactService(db)
        self.workflow = Workflow(name="Engineer context test", created_by="human")
        db.add(self.workflow)
        db.flush()
        self.workflow.current_state = state
        db.flush()
        self.approve()
        self.story = self.artefacts.create(
            self.workflow.workflow_id,
            ArtefactType.USER_STORY,
            dict(STORY),
            produced_by="product_manager",
        )
        self.design = self.add_design(self.story)

    @property
    def workflow_id(self) -> uuid.UUID:
        return self.workflow.workflow_id

    def approve(self, decision: ApprovalDecision = ApprovalDecision.APPROVED) -> None:
        self.db.add(
            Approval(
                workflow_id=self.workflow_id,
                approval_type=ApprovalType.PRODUCT_APPROVAL,
                decision=decision,
                approved_by="human@example.com",
            )
        )
        self.db.flush()

    def add_design(self, story: Artefact, *, link: bool = True, **changes: Any) -> Artefact:
        content = valid_design()
        content["test_scenarios"][0]["acceptance_criteria_ref"] = STORY["acceptance_criteria"][0]
        content["source_story_id"] = str(story.artefact_id)
        content["source_story_version"] = story.version
        content.update(changes)
        design = self.artefacts.create(
            self.workflow_id,
            ArtefactType.DESIGN,
            content,
            produced_by="design",
            parent_ids=[story.artefact_id] if link else None,
        )
        return self._stamp(design)

    def add_review(self, **changes: Any) -> Artefact:
        content = copy.deepcopy(REVIEW)
        content.update(changes)
        return self._stamp(
            self.artefacts.create(
                self.workflow_id, ArtefactType.REVIEW_REPORT, content, produced_by="reviewer"
            )
        )

    def _stamp(self, artefact: Artefact) -> Artefact:
        """created_at defaults to the transaction start, so rows made in one test tie.
        Give each artefact a distinct, increasing timestamp ("later" really is later)."""
        self._tick += 1
        artefact.created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=self._tick)
        self.db.flush()
        return artefact

    def assembler(self, **options: Any) -> EngineeringContextAssembler:
        defaults: dict[str, Any] = {
            "model": "some-model",
            "provider": "some-provider",
            "timeout_seconds": 120,
            "budget": budget(),
            "repo_name": "owner/demo",
            "base_branch": "main",
            "feature_branch": "ai-factory/US-001-reschedule",
        }
        defaults.update(options)
        return EngineeringContextAssembler(self.db, **defaults)

    def engineering_tasks(self) -> list[Artefact]:
        return [
            a
            for a in self.artefacts.get_for_workflow(self.workflow_id)
            if a.type == ArtefactType.ENGINEERING_TASK
        ]


@pytest.fixture()
def world(db: Session) -> World:
    return World(db)


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("Demo repo. Run `pytest` to test.\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# A complete task from a workflow with an approved story and a design.
# ---------------------------------------------------------------------------


def test_one_call_produces_a_complete_coding_task(world: World, workspace: Path) -> None:
    assembled = world.assembler(validation_commands=["pytest -q"])(world.workflow_id, 1, workspace)
    task = assembled.task

    assert isinstance(task, CodingTask)
    assert task.story_id == "US-001" and task.design_id == "DS-001"
    assert task.workflow_id == str(world.workflow_id) and task.iteration == 1
    assert task.acceptance_criteria == STORY["acceptance_criteria"]
    assert task.previous_review_feedback == []
    assert (task.model, task.provider, task.timeout_seconds) == ("some-model", "some-provider", 120)
    assert task.validation_commands == ["pytest -q"]
    assert task.design_spec_ref == f"artefact:{world.design.artefact_id}@v{world.design.version}"
    assert task.repository_metadata is not None
    assert task.repository_metadata.name == "owner/demo"
    assert task.repository_metadata.languages == ["Python"]
    assert task.repository_metadata.feature_branch == "ai-factory/US-001-reschedule"

    text = task.instructions
    assert "Reschedule a missed session" in text  # story
    assert "1. The session moves to the selected date." in text  # numbered criteria
    assert "Move a missed session to a selected date." in text  # design, rendered readable
    assert "Demo repo. Run `pytest` to test." in text  # README, inside the untrusted fence
    assert "## 5. Review feedback" not in text  # iteration 1
    assert "`pytest -q`" in text


def test_manifest_records_inputs_sizes_hash_and_template(world: World, workspace: Path) -> None:
    assembled = world.assembler()(world.workflow_id, 1, workspace)
    manifest = assembled.manifest

    assert manifest.story.artefact_id == str(world.story.artefact_id)
    assert manifest.story.version == world.story.version
    assert manifest.story.content_hash == world.story.content_hash
    assert manifest.design.artefact_id == str(world.design.artefact_id)
    assert manifest.design.version == world.design.version
    assert manifest.review is None
    assert manifest.template_version == "engineer-task-v13" and manifest.strategy == "default-v1"
    assert (
        manifest.instructions_sha256
        == hashlib.sha256(assembled.task.instructions.encode("utf-8")).hexdigest()
    )
    assert manifest.total_chars == len(assembled.task.instructions)
    assert manifest.estimated_tokens == (manifest.total_chars + 3) // 4  # an estimate
    assert {"story", "acceptance_criteria", "design", "rules"} <= set(manifest.section_chars)
    assert manifest.truncations == {
        "review_feedback": False,
        "repo_instructions": False,
        "file_tree": False,
        "project_context": False,
        "style_guide": False,
        "branch_diff": False,
        "reference_files": False,
    }
    assert manifest.repository["instruction_files"][0]["path"] == "README.md"  # type: ignore[index]
    assert manifest.limits["total_max_chars"] == 110_000


def test_what_was_sent_is_recorded_as_an_engineering_task_artefact(
    world: World, workspace: Path, db: Session
) -> None:
    assembled = world.assembler()(world.workflow_id, 1, workspace)
    (record,) = world.engineering_tasks()

    assert assembled.manifest_artefact_id == str(record.artefact_id)
    assert assembled.task.context_manifest_id == str(record.artefact_id)
    assert record.status == ArtefactStatus.DRAFT
    assert record.prompt_version == "engineer-task-v13"
    assert set(record.parent_ids or []) == {
        str(world.story.artefact_id),
        str(world.design.artefact_id),
    }
    stored = record.content
    assert stored["coding_task"]["instructions"] == assembled.task.instructions
    assert (
        stored["manifest"]["instructions_sha256"]
        == hashlib.sha256(stored["coding_task"]["instructions"].encode("utf-8")).hexdigest()
    )
    assert stored["manifest"]["story"]["version"] == world.story.version
    assert record.content_hash == ArtefactService.calculate_hash(stored)

    events = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == world.workflow_id,
            AuditEvent.event_type == AuditEventType.ARTEFACT_CREATED,
        )
        .all()
    )
    assert any(
        (e.event_metadata or {}).get("artefact_id") == str(record.artefact_id)
        and e.actor_type == AuditActorType.SYSTEM
        for e in events
    )


def test_identical_inputs_give_identical_instructions_and_one_record(
    world: World, workspace: Path
) -> None:
    first = world.assembler()(world.workflow_id, 1, workspace)
    second = world.assembler()(world.workflow_id, 1, workspace)
    assert first.task.instructions.encode() == second.task.instructions.encode()
    assert first.manifest.instructions_sha256 == second.manifest.instructions_sha256
    assert first.manifest_artefact_id == second.manifest_artefact_id
    assert len(world.engineering_tasks()) == 1


def test_persist_can_be_switched_off(world: World, workspace: Path) -> None:
    assembled = world.assembler(persist=False)(world.workflow_id, 1, workspace)
    assert assembled.task.context_manifest_id is None and assembled.manifest_artefact_id is None
    assert world.engineering_tasks() == []


def test_module_level_function_matches_the_class(world: World, workspace: Path) -> None:
    assembled = assemble_coding_task(
        world.db,
        world.workflow_id,
        1,
        workspace,
        model="m",
        provider="p",
        timeout_seconds=60,
        budget=budget(),
        persist=False,
    )
    assert assembled.task.story_id == "US-001"


# ---------------------------------------------------------------------------
# Preconditions are checked, not assumed.
# ---------------------------------------------------------------------------


def test_rejects_another_workflows_design_and_story(
    db: Session, world: World, workspace: Path
) -> None:
    other = World(db)
    with pytest.raises(ArtefactMismatchError, match="another workflow"):
        world.assembler().assemble(
            world.workflow_id, 1, workspace, design_artefact_id=other.design.artefact_id
        )
    with pytest.raises(ArtefactMismatchError, match="not the story the design implements"):
        world.assembler().assemble(
            world.workflow_id, 1, workspace, story_artefact_id=other.story.artefact_id
        )


def test_rejects_a_design_that_names_a_story_from_another_workflow(
    db: Session, workspace: Path
) -> None:
    other = World(db)
    world = World(db)
    # A newer design in this workflow that names a story from another workflow.
    world.add_design(other.story, link=False)
    with pytest.raises(ArtefactMismatchError, match="another workflow"):
        world.assembler()(world.workflow_id, 1, workspace)


def test_rejects_a_missing_or_wrong_type_artefact(world: World, workspace: Path) -> None:
    with pytest.raises(ArtefactMismatchError, match="not found"):
        world.assembler().assemble(world.workflow_id, 1, workspace, design_artefact_id=uuid.uuid4())
    with pytest.raises(ArtefactMismatchError, match="not a DESIGN"):
        world.assembler().assemble(
            world.workflow_id, 1, workspace, design_artefact_id=world.story.artefact_id
        )


def test_rejects_a_workflow_without_a_design(db: Session, workspace: Path) -> None:
    world = World(db)
    for artefact in world.engineering_tasks():
        db.delete(artefact)
    db.query(Artefact).filter(Artefact.type == ArtefactType.DESIGN).filter(
        Artefact.workflow_id == world.workflow_id
    ).delete()
    with pytest.raises(ArtefactMismatchError, match="no DESIGN"):
        world.assembler()(world.workflow_id, 1, workspace)


def test_rejects_an_unapproved_story(db: Session, workspace: Path) -> None:
    world = World(db)
    db.query(Approval).filter(Approval.workflow_id == world.workflow_id).delete()
    with pytest.raises(StoryNotApprovedError):
        world.assembler()(world.workflow_id, 1, workspace)
    world.approve(ApprovalDecision.REJECTED)  # a rejection is not an approval
    with pytest.raises(StoryNotApprovedError):
        world.assembler()(world.workflow_id, 1, workspace)


@pytest.mark.parametrize(
    "state",
    [
        WorkflowState.NEW,
        WorkflowState.APPROVED_FOR_DESIGN,
        WorkflowState.DESIGN_COMPLETE,
        WorkflowState.REVIEW_PASSED,
        WorkflowState.FAILED,
    ],
)
def test_rejects_a_workflow_in_the_wrong_state(
    db: Session, workspace: Path, state: WorkflowState
) -> None:
    world = World(db, state)
    with pytest.raises(WorkflowNotReadyError, match="requires a workflow in"):
        world.assembler()(world.workflow_id, 1, workspace)


def test_rejects_an_unknown_workflow(db: Session, world: World, workspace: Path) -> None:
    with pytest.raises(WorkflowNotReadyError, match="not found"):
        world.assembler()(uuid.uuid4(), 1, workspace)


def test_rejects_an_incomplete_design(db: Session, workspace: Path) -> None:
    world = World(db)
    content = copy.deepcopy(world.design.content)
    del content["edge_cases"]
    broken = world.artefacts.create_version(world.design.artefact_id, content, produced_by="design")
    assert broken.version == 2
    with pytest.raises(DesignNotReadyError) as caught:
        world.assembler()(world.workflow_id, 1, workspace)
    assert any("edge_cases" in e.path or "edge_cases" in e.message for e in caught.value.errors)


def test_rejects_a_design_that_does_not_cover_the_story(db: Session, workspace: Path) -> None:
    world = World(db)
    content = copy.deepcopy(world.design.content)
    content["test_scenarios"][0]["acceptance_criteria_ref"] = "Something the story never said."
    world.artefacts.create_version(world.design.artefact_id, content, produced_by="design")
    with pytest.raises(DesignNotReadyError):
        world.assembler()(world.workflow_id, 1, workspace)


def test_rejects_a_design_not_linked_to_its_story(db: Session, workspace: Path) -> None:
    world = World(db)
    world.add_design(world.story, link=False)
    with pytest.raises(DesignNotReadyError, match="parent_ids"):
        world.assembler()(world.workflow_id, 1, workspace)


def test_rejects_iteration_zero(world: World, workspace: Path) -> None:
    with pytest.raises(ValueError):
        world.assembler()(world.workflow_id, 0, workspace)


# ---------------------------------------------------------------------------
# Review feedback: iteration 2+ only, latest review only.
# ---------------------------------------------------------------------------


def test_iteration_two_includes_only_the_latest_reviews_actionable_items(
    db: Session, workspace: Path
) -> None:
    world = World(db, WorkflowState.CHANGES_REQUIRED)
    world.add_review(
        review_id="REV-001",
        blocking_issues=["OLD-BLOCKER from iteration one"],
        test_gaps=["OLD-GAP"],
    )
    newest = world.add_review(
        review_id="REV-002",
        blocking_issues=["Missing null check on the reschedule date input."],
        non_blocking_issues=["A NON-BLOCKING nit about naming."],
        test_gaps=["No test for rescheduling to a date in the past."],
        security_concerns=[],
    )
    assembled = world.assembler()(world.workflow_id, 2, workspace)

    assert assembled.task.iteration == 2
    assert assembled.task.previous_review_feedback == [
        "[blocking] Missing null check on the reschedule date input.",
        "[test_gap] No test for rescheduling to a date in the past.",
    ]
    text = assembled.task.instructions
    assert "## 5. Review feedback to address" in text
    assert "Missing null check" in text
    assert "OLD-BLOCKER" not in text and "OLD-GAP" not in text
    assert "NON-BLOCKING nit" not in text
    assert assembled.manifest.review is not None
    assert assembled.manifest.review.artefact_id == str(newest.artefact_id)
    (record,) = world.engineering_tasks()
    assert str(newest.artefact_id) in (record.parent_ids or [])
    assert len(record.parent_ids or []) == 3


def test_iteration_one_has_no_feedback_even_when_reviews_exist(
    db: Session, workspace: Path
) -> None:
    world = World(db)
    world.add_review(blocking_issues=["REVIEW-ONLY-MARKER"])
    assembled = world.assembler()(world.workflow_id, 1, workspace)
    assert assembled.task.previous_review_feedback == []
    assert "REVIEW-ONLY-MARKER" not in assembled.task.instructions
    assert assembled.manifest.review is None


def test_iteration_two_without_a_review_is_an_error(db: Session, workspace: Path) -> None:
    world = World(db, WorkflowState.CHANGES_REQUIRED)
    with pytest.raises(NoReviewFeedbackError):
        world.assembler()(world.workflow_id, 2, workspace)
    assert world.engineering_tasks() == []


def test_iteration_two_after_a_passed_review_is_an_error(db: Session, workspace: Path) -> None:
    world = World(db, WorkflowState.CHANGES_REQUIRED)
    world.add_review(decision="passed", blocking_issues=[], test_gaps=[])
    with pytest.raises(ReviewNotActionableError):
        world.assembler()(world.workflow_id, 2, workspace)


# ---------------------------------------------------------------------------
# What the Engineer must NOT receive.
# ---------------------------------------------------------------------------


def test_no_unrelated_workflow_content_reaches_the_instructions(
    db: Session, workspace: Path
) -> None:
    world = World(db, WorkflowState.CHANGES_REQUIRED)
    audit = AuditService(db)
    audit.record(
        world.workflow_id,
        AuditEventType.ARTEFACT_CREATED,
        AuditActorType.SYSTEM,
        actor_id="AUDIT-ACTOR-MARKER",
        metadata={"note": "AUDIT-EVENT-MARKER"},
    )
    research = copy.deepcopy(RESEARCH)
    research["problem"] = "RESEARCH-PROBLEM-MARKER"
    research["evidence"] = ["RESEARCH-EVIDENCE-MARKER"]
    world.artefacts.create(
        world.workflow_id, ArtefactType.RESEARCH, research, produced_by="research"
    )
    world.artefacts.create(
        world.workflow_id,
        ArtefactType.PRODUCT_OPPORTUNITY,
        {"title": "OPPORTUNITY-MARKER"},
        produced_by="product_manager",
    )
    world.artefacts.create(
        world.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {"raw_output": "ENGINEERING-RAW-OUTPUT-MARKER"},
        produced_by="engineer",
    )
    world.add_review(review_id="REV-001", blocking_issues=["OLD-REVIEW-MARKER"], test_gaps=[])
    world.add_review(
        review_id="REV-002",
        blocking_issues=["Real current blocker."],
        non_blocking_issues=["NIT-MARKER"],
        test_gaps=[],
    )
    world.workflow.name = "WORKFLOW-NAME-MARKER"
    db.flush()

    assembled = world.assembler()(world.workflow_id, 2, workspace)
    seen = assembled.task.model_dump_json() + json.dumps(assembled.manifest.model_dump(mode="json"))
    for marker in (
        "AUDIT-ACTOR-MARKER",
        "AUDIT-EVENT-MARKER",
        "RESEARCH-PROBLEM-MARKER",
        "RESEARCH-EVIDENCE-MARKER",
        "OPPORTUNITY-MARKER",
        "ENGINEERING-RAW-OUTPUT-MARKER",
        "OLD-REVIEW-MARKER",
        "NIT-MARKER",
        "WORKFLOW-NAME-MARKER",
        "STATE_TRANSITIONED",
    ):
        assert marker not in seen, marker
    assert "Real current blocker." in assembled.task.instructions


def test_secrets_and_env_files_never_reach_the_task_or_the_stored_record(
    world: World, workspace: Path
) -> None:
    (workspace / ".env").write_text("OPENROUTER_API_KEY=hunter2hunter2\n", encoding="utf-8")
    (workspace / "README.md").write_text(f"Key: {SECRET}\nOk.\n", encoding="utf-8")
    assembled = world.assembler()(world.workflow_id, 1, workspace)
    (record,) = world.engineering_tasks()
    everything = assembled.task.model_dump_json() + json.dumps(record.content)
    assert "hunter2" not in everything and "0123456789abcdef" not in everything
    assert ".env" not in assembled.manifest.repository["instruction_files"].__repr__()  # type: ignore[union-attr]


def test_oversized_design_fails_loudly_and_records_nothing(world: World, workspace: Path) -> None:
    tight = world.assembler(budget=budget(design_max_chars=500))
    with pytest.raises(ContextTooLargeError, match="design") as caught:
        tight(world.workflow_id, 1, workspace)
    assert caught.value.sizes["design"] > 500
    assert world.engineering_tasks() == []


def test_oversized_readme_is_truncated_visibly_and_recorded(world: World, workspace: Path) -> None:
    (workspace / "README.md").write_text("long readme line\n" * 5_000, encoding="utf-8")
    assembled = world.assembler(budget=budget(total_max_chars=20_000))(
        world.workflow_id, 1, workspace
    )
    assert len(assembled.task.instructions) <= 20_000
    assert "bytes omitted]" in assembled.task.instructions
    assert assembled.manifest.truncations["repo_instructions"] is True


def test_assembly_does_not_change_the_workflow_or_commit(world: World, workspace: Path) -> None:
    before = world.workflow.current_state
    world.assembler()(world.workflow_id, 1, workspace)
    assert world.workflow.current_state == before


def test_engineering_agent_runs_the_fake_harness_on_the_assembled_task(
    world: World, workspace: Path
) -> None:
    from gtaf_factory.agents.engineer import EngineeringAgent
    from gtaf_factory.agents.engineer.models import CodingStatus
    from gtaf_factory.agents.engineer.testing import FakeCodingHarness

    harness = FakeCodingHarness()
    run = EngineeringAgent(harness, world.assembler()).run(world.workflow_id, 1, workspace)

    assert run.result.status is CodingStatus.SUCCESS
    (task, seen_workspace) = harness.calls[0]
    assert seen_workspace == workspace
    assert task == run.context.task
    assert task.context_manifest_id == str(world.engineering_tasks()[0].artefact_id)
    assert "## 2. User story" in task.instructions
