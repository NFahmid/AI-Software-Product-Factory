"""Deterministic readiness gate: DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION.

No LLM/provider call anywhere in this module. Re-verifies the
**already-stored** Design artefact against the **current** User Story
artefact, both re-fetched fresh from the database (never trusting stale
graph-state IDs, per ``gtaf_factory.orchestrator.graph.state``'s "IDs only, never the
source of truth" contract) — this module makes no artefact writes of its
own and calls the LLM zero times, it only re-checks what
``DesignAgentService.run`` already produced and persisted.

Composes the existing validation entry point
(``gtaf_factory.orchestrator.validation.ArtefactValidator.validate``, which already
runs structural -> design-semantic -> reference checks against a plain
``dict``) plus one check that validator cannot perform: that the stored
``Artefact.parent_ids`` row actually lists the current story's
``artefact_id`` — that's ORM-row metadata, not artefact ``content``, so
it's outside what a content validator can see.

``DesignReadinessService.advance_to_ready`` is the single entry point:

1. Requires ``workflow.current_state == DESIGN_COMPLETE`` (mirrors
   ``DesignAgentService._require_approved_workflow``'s guard style).
   Already ``READY_FOR_IMPLEMENTATION`` is treated as a benign no-op
   success rather than an error, mirroring ``resume_graph``'s own
   "no-op if nothing to do" precedent — this makes a second gate call
   against an already-advanced workflow (e.g. after a resume/retry) safe.
2. Fetches the current DESIGN and USER_STORY artefacts fresh via
   ``ArtefactService``.
3. Runs the deterministic checks (schema/semantic/reference validation
   plus the ``parent_ids`` check).
4. On success: transitions ``DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION``
   via ``WorkflowStateMachine.transition()`` with the audit listener
   attached exactly as ``DesignAgentService._transition`` does today —
   this fires the existing ``STATE_TRANSITIONED`` audit event
   automatically; no new ``AuditEventType`` member is needed.
5. On failure: raises ``DesignReadinessCheckFailedError`` without
   transitioning state — the workflow stays at ``DESIGN_COMPLETE`` per
   the approved design (surfaced by the API layer as 409/422, not a
   ``FAILED`` transition — the transition table has no
   ``DESIGN_COMPLETE -> FAILED`` edge and none is added here).
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.design.exceptions import (
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.validation import (
    ArtefactValidator,
    ValidationContext,
    ValidationResult,
)
from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
)


def check_parent_linkage(design: Artefact, story: Artefact) -> ValidationError | None:
    """Return a ``ValidationError`` unless ``design.parent_ids`` lists the story's lineage id.

    This is the one check ``ArtefactValidator`` structurally cannot make:
    ``parent_ids`` lives on the ``Artefact`` ORM row, not inside
    ``Artefact.content`` — a content-only validator never sees it.
    """
    parent_ids = design.parent_ids or []
    if str(story.artefact_id) not in parent_ids:
        return ValidationError(
            path="parent_ids",
            code=ValidationErrorCode.INCONSISTENT_REFERENCE,
            message=(
                "Design artefact's parent_ids does not list the current User Story "
                f"lineage '{story.artefact_id}'."
            ),
        )
    return None


@dataclass(frozen=True, slots=True)
class DesignReadinessResult:
    """Outcome of one readiness-gate evaluation, prior to any state change."""

    valid: bool
    errors: list[ValidationError]


def evaluate_design_readiness(
    design: Artefact,
    story: Artefact,
    artefacts: ArtefactService,
) -> DesignReadinessResult:
    """Run every deterministic readiness check against already-persisted rows.

    Composes ``ArtefactValidator.validate`` (structural + design-semantic
    + reference checks against ``design.content``) with the
    ``parent_ids`` linkage check above. No LLM call, no artefact write.
    """
    validator = ArtefactValidator()
    content_result: ValidationResult = validator.validate(
        ArtefactType.DESIGN,
        design.content,
        ValidationContext(
            artefact_repository=artefacts,
            source_story=story.content,
            expected_source_story_id=str(story.artefact_id),
            expected_source_story_version=story.version,
        ),
    )

    errors = list(content_result.errors)
    linkage_error = check_parent_linkage(design, story)
    if linkage_error is not None:
        errors.append(linkage_error)

    return DesignReadinessResult(valid=not errors, errors=errors)


class DesignReadinessService:
    """Advance a workflow from DESIGN_COMPLETE to READY_FOR_IMPLEMENTATION.

    Deterministic gate only — never invokes an LLM/agent, never writes a
    new artefact, never bypasses ``WorkflowStateMachine``.
    """

    def __init__(self, db: Session) -> None:
        self._db = db
        self._artefacts = ArtefactService(db)

    def advance_to_ready(self, workflow_id: uuid.UUID) -> Artefact:
        """Re-verify the stored Design artefact and, if it passes, advance the workflow.

        Returns the current DESIGN artefact row (unchanged — this method
        never creates a new version). Raises ``DesignWorkflowError`` if
        the workflow/artefacts cannot be found or the workflow is in the
        wrong state to run this gate, and
        ``DesignReadinessCheckFailedError`` if the deterministic checks
        fail (workflow left at ``DESIGN_COMPLETE`` in that case).
        """
        workflow = self._require_workflow(workflow_id)

        design = self._require_latest(workflow_id, ArtefactType.DESIGN)
        if workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION:
            # Benign no-op: the gate has already run successfully for this
            # workflow (e.g. a retried/duplicate call after a crash between
            # the transition committing and the caller observing it).
            return design

        if workflow.current_state != WorkflowState.DESIGN_COMPLETE:
            raise DesignWorkflowError(
                "Design readiness gate requires workflow state DESIGN_COMPLETE.", workflow_id
            )

        story = self._require_latest(workflow_id, ArtefactType.USER_STORY)

        result = evaluate_design_readiness(design, story, self._artefacts)
        if not result.valid:
            raise DesignReadinessCheckFailedError(
                "Design artefact failed the readiness gate.", result.errors
            )

        self._transition(workflow, WorkflowState.READY_FOR_IMPLEMENTATION)
        return design

    def _require_workflow(self, workflow_id: uuid.UUID) -> Workflow:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise DesignWorkflowError("Workflow was not found.", workflow_id)
        return workflow

    def _require_latest(self, workflow_id: uuid.UUID, artefact_type: ArtefactType) -> Artefact:
        artefacts = self._artefacts.get_for_workflow(workflow_id)
        ref = next((a for a in artefacts if a.type == artefact_type), None)
        if ref is None:
            raise DesignWorkflowError(
                f"Workflow has no {artefact_type} artefact for the readiness gate.", workflow_id
            )
        return self._artefacts.get_latest_version(ref.artefact_id)

    def _transition(self, workflow: Workflow, target_state: WorkflowState) -> None:
        machine = WorkflowStateMachine()
        machine.add_listener(make_audit_listener(self._db, actor_type=AuditActorType.SYSTEM))
        try:
            machine.transition(self._db, workflow, target_state)
        except InvalidWorkflowTransitionError as exc:
            raise DesignWorkflowError(str(exc), workflow.workflow_id) from exc
