"""Pure assembly: already-fetched, already-validated inputs -> ``CodingTask`` + manifest.

No database, no filesystem, no clock: the orchestrator-side assembler
(``gtaf_factory.orchestrator.engineer.assembler``) fetches and checks the artefacts, loads the
repository and records the result; this function only decides what goes in and renders it.
Replacing it (or the ``ContextStrategy`` it reads) is how an alternative context strategy
would plug in later.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from gtaf_factory.agents.engineer.context.budget import ContextBudget, estimate_tokens
from gtaf_factory.agents.engineer.context.feedback import ReviewSource, select_review_feedback
from gtaf_factory.agents.engineer.context.models import (
    ArtefactRef,
    AssembledContext,
    ContextManifest,
    MrComment,
    RepositoryContext,
)
from gtaf_factory.agents.engineer.context.render import (
    AttachedFile,
    RenderedInstructions,
    RenderInput,
    render_instructions,
)
from gtaf_factory.agents.engineer.context.strategy import DEFAULT_STRATEGY, ContextStrategy
from gtaf_factory.agents.engineer.models import CodingAttachment, CodingTask


@dataclass(frozen=True, slots=True)
class AssemblyInputs:
    workflow_id: str
    iteration: int
    story_ref: ArtefactRef
    story: Mapping[str, Any]
    design_ref: ArtefactRef
    design: Mapping[str, Any]
    # The design's authoritative JSON, rendered as readable Markdown by the caller.
    design_markdown: str
    reviews: Sequence[ReviewSource] = ()
    ci_failures: Sequence[str] = ()
    #: Review comments from the open Draft MR this round answers (empty: an ordinary iteration).
    mr_comments: Sequence[MrComment] = ()


def build_coding_task(
    inputs: AssemblyInputs,
    repository: RepositoryContext,
    *,
    model: str,
    provider: str,
    timeout_seconds: int,
    validation_commands: Sequence[str] = (),
    budget: ContextBudget | None = None,
    strategy: ContextStrategy = DEFAULT_STRATEGY,
    project_context: str = "",
    branch_diff: str = "",
    style_guide: str = "",
    reference_files: str = "",
    element_specs: bool = False,
    ui_self_check: bool = False,
    attachments: Sequence[AttachedFile] = (),
    attached_content: Sequence[CodingAttachment] = (),
) -> AssembledContext:
    """Build the task for ``inputs.iteration``; raises the typed errors of the steps it runs
    (``ContextTooLargeError``, ``NoReviewFeedbackError``, ``ReviewNotActionableError``)."""
    budget = budget or ContextBudget()
    feedback = select_review_feedback(
        inputs.reviews,
        inputs.iteration,
        budget=budget,
        strategy=strategy,
        ci_failures=inputs.ci_failures,
        mr_round=bool(inputs.mr_comments),
    )
    rendered = render_instructions(
        RenderInput(
            story=inputs.story,
            acceptance_criteria=list(inputs.story["acceptance_criteria"]),
            design_markdown=inputs.design_markdown,
            feedback=feedback,
            repository=repository,
            iteration=inputs.iteration,
            validation_commands=validation_commands,
            project_context=project_context,
            branch_diff=branch_diff,
            style_guide=style_guide,
            reference_files=reference_files,
            element_specs=element_specs,
            ui_self_check=ui_self_check,
            attachments=attachments,
            mr_comments=inputs.mr_comments,
        ),
        budget,
    )
    task = CodingTask(
        task_id=f"{inputs.workflow_id}-it{inputs.iteration}",
        workflow_id=inputs.workflow_id,
        story_id=str(inputs.story["story_id"]),
        design_id=str(inputs.design["design_id"]),
        instructions=rendered.text,
        acceptance_criteria=list(inputs.story["acceptance_criteria"]),
        design_spec_ref=f"artefact:{inputs.design_ref.artefact_id}@v{inputs.design_ref.version}",
        repository_metadata=repository.metadata,
        previous_review_feedback=feedback.as_strings(),
        iteration=inputs.iteration,
        model=model,
        provider=provider,
        timeout_seconds=timeout_seconds,
        validation_commands=list(validation_commands),
        attachments=list(attached_content),
    )
    if task.instructions != rendered.text:  # the manifest hash must describe what is sent
        raise ValueError("rendered instructions were altered while building the task")
    review_ref = None
    if feedback.review_artefact_id is not None and feedback.review_version is not None:
        source = next(r for r in inputs.reviews if r.artefact_id == feedback.review_artefact_id)
        review_ref = ArtefactRef(
            artefact_id=feedback.review_artefact_id,
            version=feedback.review_version,
            content_hash=source.content_hash,
        )
    manifest = ContextManifest(
        workflow_id=inputs.workflow_id,
        iteration=inputs.iteration,
        template_version=rendered.template_version,
        strategy=strategy.name,
        story=inputs.story_ref,
        design=inputs.design_ref,
        review=review_ref,
        instructions_sha256=rendered.sha256,
        section_chars=rendered.section_chars,
        total_chars=len(rendered.text),
        estimated_tokens=estimate_tokens(len(rendered.text)),
        truncations=rendered.truncations,
        repository=_repository_summary(repository),
        limits=budget.limits(),
        model=model,
        provider=provider,
        timeout_seconds=timeout_seconds,
        validation_commands=list(validation_commands),
    )
    return AssembledContext(task=task, manifest=manifest)


def _repository_summary(repository: RepositoryContext) -> dict[str, object]:
    meta = repository.metadata
    return {
        "name": meta.name,
        "base_branch": meta.base_branch,
        "feature_branch": meta.feature_branch,
        "languages": list(meta.languages),
        "marker_files": list(repository.marker_files),
        "instruction_files": [
            {"path": f.path, "size_bytes": f.size_bytes, "omitted_bytes": f.omitted_bytes}
            for f in repository.instruction_files
        ],
        "skipped_files": list(repository.skipped_files),
        "file_tree_entries": len(repository.file_tree),
        "file_tree_omitted_entries": repository.tree_omitted_entries,
        "file_tree_source": repository.tree_source,
    }


__all__ = ["AssemblyInputs", "RenderedInstructions", "build_coding_task"]
