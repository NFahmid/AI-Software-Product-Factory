"""Assemble the ``CodingTask`` for one engineering iteration and record what was sent.

Fetches only what the Engineer needs from the artefact store: the design, the story it
implements and, from iteration 2, the latest review. Everything else (research, other
agents' output, audit events, workflow history, earlier reviews) is never read.

Preconditions are checked, not assumed: the workflow is in a state that allows an
engineering run, a human product approval exists, the artefacts belong to this workflow,
and the design passes the same readiness checks as the DESIGN_COMPLETE gate.

The result is recorded as an ``ENGINEERING_TASK`` artefact (parents: story, design and,
if used, review) holding the manifest and the exact task that was sent, so "what did the
agent see?" and "which artefacts produced it?" are answerable from the store. Like the
rest of the artefact layer, this does not commit: the caller owns the transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.common.project_context import render_body
from gtaf_factory.agents.common.style_guide import render_style_body
from gtaf_factory.agents.engineer.context import (
    DEFAULT_STRATEGY,
    ArtefactRef,
    AssembledContext,
    AssemblyInputs,
    AttachedFile,
    ContextBudget,
    ContextStrategy,
    ContextTooLargeError,
    MrComment,
    ReviewSource,
    build_coding_task,
    load_repository_context,
)
from gtaf_factory.agents.engineer.context.branch_diff import BRANCH_DIFF_MAX_CHARS, branch_changes
from gtaf_factory.agents.engineer.context.feedback import latest_review
from gtaf_factory.agents.engineer.models import CodingAttachment
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.artefacts.exceptions import ArtefactNotFoundError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.design.readiness import evaluate_design_readiness
from gtaf_factory.orchestrator.engineer.exceptions import (
    ArtefactMismatchError,
    DesignNotReadyError,
    InvalidArtefactError,
    StoryNotApprovedError,
    WorkflowNotReadyError,
)
from gtaf_factory.orchestrator.engineer.iteration_links import previous_iteration_links
from gtaf_factory.orchestrator.repo_profile.context import pinned_context
from gtaf_factory.orchestrator.repo_profile.references import references_for, workspace_reader
from gtaf_factory.orchestrator.ui_check.service import self_check_installed
from gtaf_factory.orchestrator.validation import ArtefactValidator
from gtaf_factory.orchestrator.workflows.change_set import rejection_feedback
from gtaf_factory.validation_engine.review import (
    CiResultNotFoundError,
    ci_feedback_lines,
    get_ci_result_for_review,
)

logger = get_logger(__name__)

PRODUCED_BY = "engineer_context_assembler"
# READY_FOR_IMPLEMENTATION: first iteration; CHANGES_REQUIRED: a correction iteration;
# ENGINEERING_RUNNING: the orchestrator already moved the workflow into the run.
ALLOWED_STATES = frozenset(
    {
        WorkflowState.READY_FOR_IMPLEMENTATION,
        WorkflowState.ENGINEERING_RUNNING,
        WorkflowState.CHANGES_REQUIRED,
    }
)


class EngineeringContextAssembler:
    """Callable satisfying ``gtaf_factory.agents.engineer.context.ContextAssembler``."""

    def __init__(
        self,
        db: Session,
        *,
        model: str,
        provider: str,
        timeout_seconds: int,
        budget: ContextBudget | None = None,
        strategy: ContextStrategy = DEFAULT_STRATEGY,
        repo_name: str | None = None,
        base_branch: str | None = None,
        feature_branch: str | None = None,
        validation_commands: Sequence[str] = (),
        persist: bool = True,
    ) -> None:
        self._db = db
        self._artefacts = ArtefactService(db)
        self._validator = ArtefactValidator()
        self._model = model
        self._provider = provider
        self._timeout_seconds = timeout_seconds
        self._budget = budget or ContextBudget()
        self._strategy = strategy
        self._repo_name = repo_name
        self._base_branch = base_branch
        self._feature_branch = feature_branch
        self._validation_commands = list(validation_commands)
        self._persist = persist

    def __call__(self, workflow_id: uuid.UUID, iteration: int, workspace: Path) -> AssembledContext:
        return self.assemble(workflow_id, iteration, workspace)

    def assemble(
        self,
        workflow_id: uuid.UUID,
        iteration: int,
        workspace: Path,
        *,
        story_artefact_id: uuid.UUID | None = None,
        design_artefact_id: uuid.UUID | None = None,
    ) -> AssembledContext:
        """Build (and record) the task. ``*_artefact_id`` pin a specific lineage; by default
        the workflow's latest design and the story it names are used."""
        if iteration < 1:
            raise ValueError("iteration must be >= 1")
        story, design = self.preflight(
            workflow_id, story_artefact_id=story_artefact_id, design_artefact_id=design_artefact_id
        )
        # From iteration 2 the feedback is what stopped the previous iteration: the CI gate's
        # failures if CI blocked it (no review ran, so an older review is stale and left out),
        # otherwise the latest review.
        ci_failures = self._ci_failures(workflow_id, iteration)
        reviews = self._latest_review(workflow_id) if iteration >= 2 and not ci_failures else []

        repository = load_repository_context(
            workspace,
            budget=self._budget,
            strategy=self._strategy,
            repo_name=self._repo_name,
            base_branch=self._base_branch,
            feature_branch=self._feature_branch,
        )
        inputs = AssemblyInputs(
            workflow_id=str(workflow_id),
            iteration=iteration,
            story_ref=_ref(story),
            story=story.content,
            design_ref=_ref(design),
            design=design.content,
            design_markdown=render_design_markdown(
                design.content, story=story.content, artefact_version=design.version
            ),
            reviews=reviews,
            ci_failures=ci_failures,
            mr_comments=self.open_mr_comments(workflow_id),
        )
        # The same pinned profile the PM, Design and Reviewer agents see.
        project = pinned_context(self._db, workflow_id, "engineer")
        branch_diff = (
            branch_changes(workspace, self._base_branch, BRANCH_DIFF_MAX_CHARS)
            if iteration >= 2 and self._base_branch
            else ""
        )
        # The existing files closest to this story (or the ones the design chose), read from the
        # workspace, so the Engineer builds the change like them.
        references = references_for(
            self._db,
            workflow_id,
            story.content,
            design.content,
            self._budget.reference_files_max_chars,
            read=workspace_reader(workspace),
        )
        files, contents = self._attachments(workflow_id)
        try:
            assembled = build_coding_task(
                inputs,
                repository,
                model=self._model,
                provider=self._provider,
                timeout_seconds=self._timeout_seconds,
                validation_commands=self._validation_commands,
                budget=self._budget,
                strategy=self._strategy,
                project_context=render_body(project) if project is not None else "",
                style_guide=(
                    render_style_body(project, self._budget.style_guide_max_chars)
                    if project is not None and self._budget.style_guide_max_chars
                    else ""
                ),
                branch_diff=branch_diff,
                reference_files=references.text,
                element_specs=bool(
                    (design.content.get("ui_consistency") or {}).get("element_specs")
                ),
                ui_self_check=self_check_installed(workspace),
                attachments=files,
                attached_content=contents,
            )
        except ContextTooLargeError as exc:
            logger.warning(
                "engineering context too large workflow_id=%s iteration=%d sizes=%s",
                workflow_id,
                iteration,
                exc.sizes,
            )
            raise
        if not self._persist:
            return assembled
        return self._record(workflow_id, assembled, story, design, reviews)

    def open_mr_comments(self, workflow_id: uuid.UUID) -> list[MrComment]:
        """The review comments of the revision round that is still open, else none.

        A round is open from the person's request until the merge request is recorded again: the
        newest ``MR_REVIEW_FEEDBACK`` has a higher ``revision_round`` than the newest
        ``MERGE_REQUEST`` version has closed.
        """
        rows = self._artefacts.get_for_workflow(workflow_id)
        feedback = [a for a in rows if a.type == ArtefactType.MR_REVIEW_FEEDBACK]
        if not feedback:
            return []
        latest = max(
            (self._artefacts.get_latest_version(a.artefact_id) for a in feedback),
            key=lambda a: (int(a.content.get("revision_round") or 0), a.version),
        )
        merge_requests = [a for a in rows if a.type == ArtefactType.MERGE_REQUEST]
        if merge_requests:
            recorded = self._artefacts.get_latest_version(merge_requests[0].artefact_id)
            closed = int(recorded.content.get("revision_round") or 0)
            if closed >= int(latest.content.get("revision_round") or 0):
                return []
        return [
            MrComment(
                discussion_id=str(t["discussion_id"]),
                author=str(t["author"]),
                body=str(t["body"]),
                file_path=t.get("file_path"),
                line=t.get("line"),
            )
            for t in latest.content.get("threads", [])
        ]

    def _attachments(
        self, workflow_id: uuid.UUID
    ) -> tuple[list[AttachedFile], list[CodingAttachment]]:
        """The request's files: as the task names them, and as the harness hands them over."""
        rows = AttachmentService(self._db).list_for_workflow(workflow_id)
        files = [
            AttachedFile(
                filename=row.filename,
                purpose=row.purpose,
                kind=row.kind,
                corrected_description=(row.notes or "") if row.notes_edited else "",
            )
            for row in rows
        ]
        contents = [
            CodingAttachment(filename=row.filename, sha256=row.sha256, content=row.content)
            for row in rows
        ]
        return files, contents

    def preflight(
        self,
        workflow_id: uuid.UUID,
        *,
        story_artefact_id: uuid.UUID | None = None,
        design_artefact_id: uuid.UUID | None = None,
    ) -> tuple[Artefact, Artefact]:
        """The checks that need no workspace: a workflow in an engineering state, a human
        product approval, a valid story and a design that is ready for it. Returns
        ``(story, design)``; raises the ``EngineerContextError`` family otherwise."""
        self._require_ready_workflow(workflow_id)
        self._require_product_approval(workflow_id)
        design = self._design(workflow_id, design_artefact_id)
        story = self._story(workflow_id, design, story_artefact_id)
        self._require_design_ready(workflow_id, design, story)
        return story, design

    # -- checks ------------------------------------------------------------------

    def _require_ready_workflow(self, workflow_id: uuid.UUID) -> None:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise WorkflowNotReadyError("Workflow was not found.", workflow_id)
        if workflow.current_state not in ALLOWED_STATES:
            raise WorkflowNotReadyError(
                f"Engineering context requires a workflow in "
                f"{sorted(s.value for s in ALLOWED_STATES)}, not {workflow.current_state}.",
                workflow_id,
            )

    def _require_product_approval(self, workflow_id: uuid.UUID) -> None:
        approval = self._db.scalars(
            select(Approval)
            .where(
                Approval.workflow_id == workflow_id,
                Approval.approval_type == ApprovalType.PRODUCT_APPROVAL,
                Approval.decision == ApprovalDecision.APPROVED,
            )
            .order_by(Approval.timestamp.desc())
        ).first()
        if approval is None or not approval.approved_by.strip():
            raise StoryNotApprovedError(
                "The workflow has no human product approval (APPROVED) for its story.",
                workflow_id,
            )

    def _design(self, workflow_id: uuid.UUID, artefact_id: uuid.UUID | None) -> Artefact:
        if artefact_id is None:
            rows = [
                a
                for a in self._artefacts.get_for_workflow(workflow_id)
                if a.type == ArtefactType.DESIGN
            ]
            if not rows:
                raise ArtefactMismatchError("The workflow has no DESIGN artefact.", workflow_id)
            latest = max(
                rows,
                key=lambda a: (a.created_at, a.version, _sequence(a.content.get("design_id"))),
            )
            artefact_id = latest.artefact_id
        return self._fetch(workflow_id, artefact_id, ArtefactType.DESIGN)

    def _story(
        self, workflow_id: uuid.UUID, design: Artefact, artefact_id: uuid.UUID | None
    ) -> Artefact:
        source = design.content.get("source_story_id")
        try:
            design_story_id = uuid.UUID(str(source))
        except ValueError:
            raise ArtefactMismatchError(
                "The design does not name a valid source story.", workflow_id
            ) from None
        if artefact_id is not None and artefact_id != design_story_id:
            raise ArtefactMismatchError(
                "The given story is not the story the design implements.", workflow_id
            )
        story = self._fetch(workflow_id, design_story_id, ArtefactType.USER_STORY)
        result = self._validator.validate(ArtefactType.USER_STORY, story.content)
        if not result.valid:
            raise InvalidArtefactError(
                "The source User Story fails schema validation.", workflow_id
            )
        return story

    def _require_design_ready(
        self, workflow_id: uuid.UUID, design: Artefact, story: Artefact
    ) -> None:
        readiness = evaluate_design_readiness(design, story, self._artefacts)
        if not readiness.valid:
            raise DesignNotReadyError(
                "The design is incomplete or inconsistent with its story: "
                + "; ".join(f"{e.path}: {e.message}" for e in readiness.errors[:5]),
                readiness.errors,
                workflow_id,
            )

    def _ci_failures(self, workflow_id: uuid.UUID, iteration: int) -> list[str]:
        """CI failures of the iteration before ``iteration``, as short lines (empty if none).

        Only a result that judged the code and found a required check failing counts; one that
        passed (the review was what stopped that iteration) or that could not run gives nothing.
        """
        if iteration < 2:
            return []
        # A person rejected the previous run's change set before CI ran on it: their comment is
        # the feedback (there is no CI result for that run).
        rejected = rejection_feedback(self._db, workflow_id, iteration)
        if rejected:
            return rejected
        try:
            review = get_ci_result_for_review(self._db, workflow_id, iteration=iteration - 1)
        except CiResultNotFoundError:
            return []
        return ci_feedback_lines(review)

    def _latest_review(self, workflow_id: uuid.UUID) -> list[ReviewSource]:
        lineages = {
            a.artefact_id
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type == ArtefactType.REVIEW_REPORT
        }
        sources = []
        for lineage in lineages:
            row = self._artefacts.get_latest_version(lineage)
            sources.append(
                ReviewSource(
                    artefact_id=str(row.artefact_id),
                    version=row.version,
                    content=row.content,
                    created_at=row.created_at,
                    content_hash=row.content_hash,
                )
            )
        latest = latest_review(sources)
        if latest is None:
            return []  # the builder reports NoReviewFeedbackError
        result = self._validator.validate(ArtefactType.REVIEW_REPORT, dict(latest.content))
        if not result.valid:
            raise InvalidArtefactError("The latest review fails schema validation.", workflow_id)
        return [latest]  # earlier reviews are deliberately not passed on

    def _fetch(
        self, workflow_id: uuid.UUID, artefact_id: uuid.UUID, expected: ArtefactType
    ) -> Artefact:
        try:
            artefact = self._artefacts.get_latest_version(artefact_id)
        except ArtefactNotFoundError:
            raise ArtefactMismatchError(
                f"{expected} artefact '{artefact_id}' was not found.", workflow_id
            ) from None
        if artefact.workflow_id != workflow_id:
            raise ArtefactMismatchError(
                f"{expected} artefact '{artefact_id}' belongs to another workflow.", workflow_id
            )
        if artefact.type != expected:
            raise ArtefactMismatchError(
                f"Artefact '{artefact_id}' is a {artefact.type}, not a {expected}.", workflow_id
            )
        return artefact

    # -- recording -----------------------------------------------------------------

    def _record(
        self,
        workflow_id: uuid.UUID,
        assembled: AssembledContext,
        story: Artefact,
        design: Artefact,
        reviews: list[ReviewSource],
    ) -> AssembledContext:
        manifest = assembled.manifest
        existing = self._existing_record(
            workflow_id, manifest.iteration, manifest.instructions_sha256
        )
        if existing is None:
            parents = [story.artefact_id, design.artefact_id]
            if manifest.review is not None:
                parents.append(uuid.UUID(manifest.review.artefact_id))
            links = previous_iteration_links(
                self._artefacts,
                workflow_id,
                manifest.iteration,
                has_review=manifest.review is not None,
            )
            parents.extend(p for p in links.parents if p not in parents)
            pins = dict(links.pins)
            if manifest.review is not None:
                pins[manifest.review.artefact_id] = manifest.review.version
            content: dict[str, Any] = {
                "manifest": manifest.model_dump(mode="json"),
                # The task exactly as sent; its own lineage id (context_manifest_id) is the
                # one thing it cannot contain, because it is assigned by this very write.
                "coding_task": assembled.task.model_dump(mode="json"),
            }
            if pins:  # which version of each linked lineage this task was built on
                content["parent_versions"] = pins
            if assembled.task.attachments:  # which files went with it; never their bytes
                content["attachments"] = [
                    {"filename": a.filename, "sha256": a.sha256} for a in assembled.task.attachments
                ]
            existing = self._artefacts.create(
                workflow_id=workflow_id,
                type=ArtefactType.ENGINEERING_TASK,
                content=content,
                produced_by=PRODUCED_BY,
                status=ArtefactStatus.DRAFT,
                parent_ids=parents,
                prompt_version=manifest.template_version,
                actor_type=AuditActorType.SYSTEM,
            )
        manifest_id = str(existing.artefact_id)
        return AssembledContext(
            task=assembled.task.model_copy(update={"context_manifest_id": manifest_id}),
            manifest=manifest,
            manifest_artefact_id=manifest_id,
        )

    def _existing_record(
        self, workflow_id: uuid.UUID, iteration: int, instructions_sha256: str
    ) -> Artefact | None:
        """A repeated call with identical inputs reuses its record instead of duplicating it."""
        for artefact in self._artefacts.get_for_workflow(workflow_id):
            if artefact.type != ArtefactType.ENGINEERING_TASK:
                continue
            manifest = artefact.content.get("manifest", {})
            if (
                manifest.get("iteration") == iteration
                and manifest.get("instructions_sha256") == instructions_sha256
            ):
                return artefact
        return None


def assemble_coding_task(
    db: Session,
    workflow_id: uuid.UUID,
    iteration: int,
    workspace: Path,
    *,
    model: str,
    provider: str,
    timeout_seconds: int,
    **options: Any,
) -> AssembledContext:
    """One-call form: build, validate and record the ``CodingTask`` for ``iteration``."""
    return EngineeringContextAssembler(
        db, model=model, provider=provider, timeout_seconds=timeout_seconds, **options
    )(workflow_id, iteration, workspace)


def _sequence(identifier: object) -> int:
    """Numeric part of ``DS-007`` (0 when absent): a deterministic tie-break."""
    match = re.search(r"(\d+)$", str(identifier or ""))
    return int(match.group(1)) if match else 0


def _ref(artefact: Artefact) -> ArtefactRef:
    return ArtefactRef(
        artefact_id=str(artefact.artefact_id),
        version=artefact.version,
        content_hash=artefact.content_hash,
    )
