"""Hand-written inputs for a first engineering run: an approved story and a design.

``evals/datasets/reading_schedule_story`` holds a schema-valid story, a design for it and the target-repository
entry. ``seed_workflow`` turns them into a workflow that is exactly where the product and
design stages would have left it (``READY_FOR_IMPLEMENTATION``, product approval recorded),
walking the real state machine so every step is audited. Nothing here calls a model.
"""

from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener

DATASET_DIR = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "reading_schedule_story"
SEED_ACTOR = "seed_fixture"
SEED_APPROVER = "seed:hand-written-fixture"
_WALK = (
    WorkflowState.PM_RUNNING,
    WorkflowState.AWAITING_PRODUCT_APPROVAL,
    WorkflowState.APPROVED_FOR_DESIGN,
    WorkflowState.DESIGN_RUNNING,
    WorkflowState.DESIGN_COMPLETE,
    WorkflowState.READY_FOR_IMPLEMENTATION,
)


@dataclass(frozen=True)
class Dataset:
    story: dict[str, Any]
    design: dict[str, Any]
    repository: dict[str, Any]

    def repository_config(self, *, local: bool = False) -> RepositoryConfig:
        name = self.repository["local_name"] if local else self.repository["name"]
        return RepositoryConfig(
            name=name,
            base_branch=self.repository["base_branch"],
            test_command=list(self.repository["test_command"]),
        )


def load_dataset(directory: Path = DATASET_DIR) -> Dataset:
    def read(name: str) -> dict[str, Any]:
        loaded = json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded

    return Dataset(read("story"), read("design"), read("repository"))


@dataclass(frozen=True)
class SeededWorkflow:
    workflow: Workflow
    story: Artefact
    design: Artefact

    @property
    def workflow_id(self) -> uuid.UUID:
        return self.workflow.workflow_id


def seed_workflow(
    db: Session, dataset: Dataset, *, name: str = "Seeded engineering run"
) -> SeededWorkflow:
    """Create the workflow, its approved story and its design, ready for implementation."""
    workflow = Workflow(name=name, created_by=SEED_ACTOR)
    db.add(workflow)
    db.flush()
    machine = WorkflowStateMachine([make_audit_listener(db, actor_id=SEED_ACTOR)])
    artefacts = ArtefactService(db)

    machine.transition(db, workflow, WorkflowState.PM_RUNNING)
    # The same upstream chain a real workflow has (research -> opportunity -> story), so a seeded
    # workflow traces back to its research like any other (``gtaf_factory.orchestrator.traceability``).
    research = artefacts.create(
        workflow.workflow_id,
        ArtefactType.RESEARCH,
        {"research_id": "R-SEED", "problem": dataset.story.get("title", "seeded problem")},
        produced_by=SEED_ACTOR,
        actor_type=AuditActorType.SYSTEM,
    )
    opportunity = artefacts.create(
        workflow.workflow_id,
        ArtefactType.PRODUCT_OPPORTUNITY,
        {
            "opportunity_id": "OPP-SEED",
            "title": dataset.story.get("title", "seeded opportunity"),
            "source_research_ids": [str(research.artefact_id)],
        },
        produced_by=SEED_ACTOR,
        parent_ids=[research.artefact_id],
        actor_type=AuditActorType.SYSTEM,
    )
    story_content = json.loads(
        json.dumps(dataset.story).replace("{{OPPORTUNITY_ID}}", str(opportunity.artefact_id))
    )
    story = artefacts.create(
        workflow.workflow_id,
        ArtefactType.USER_STORY,
        story_content,
        produced_by=SEED_ACTOR,
        status=ArtefactStatus.APPROVED,
        parent_ids=[opportunity.artefact_id],
        actor_type=AuditActorType.SYSTEM,
    )
    machine.transition(db, workflow, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    db.add(
        Approval(
            workflow_id=workflow.workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.APPROVED,
            approved_by=SEED_APPROVER,
            comment="Hand-written fixture story; not a human decision.",
        )
    )
    db.flush()
    for target in _WALK[2:5]:
        machine.transition(db, workflow, target)
    design_content = json.loads(
        json.dumps(copy.deepcopy(dataset.design)).replace(
            "{{STORY_ARTEFACT_ID}}", str(story.artefact_id)
        )
    )
    design = artefacts.create(
        workflow.workflow_id,
        ArtefactType.DESIGN,
        design_content,
        produced_by=SEED_ACTOR,
        status=ArtefactStatus.APPROVED,
        parent_ids=[story.artefact_id],
        actor_type=AuditActorType.SYSTEM,
    )
    machine.transition(db, workflow, WorkflowState.READY_FOR_IMPLEMENTATION)
    db.commit()
    return SeededWorkflow(workflow, story, design)
