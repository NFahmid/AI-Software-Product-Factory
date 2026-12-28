"""Engineering context assembly: what the Engineer is given, and nothing else.

Pure, database-free building blocks (the orchestrator-side assembler in
``gtaf_factory.orchestrator.engineer`` fetches artefacts and records the result). See
docs/CODEBASE_GUIDE.md, Engineering.
"""

from gtaf_factory.agents.engineer.context.budget import (
    ContextBudget,
    ContextTooLargeError,
    estimate_tokens,
)
from gtaf_factory.agents.engineer.context.builder import AssemblyInputs, build_coding_task
from gtaf_factory.agents.engineer.context.feedback import (
    FeedbackSelectionError,
    NoReviewFeedbackError,
    ReviewNotActionableError,
    ReviewSource,
    ci_failures_from_artefact,
    select_review_feedback,
)
from gtaf_factory.agents.engineer.context.models import (
    ArtefactRef,
    AssembledContext,
    ContextManifest,
    FeedbackItem,
    InstructionFile,
    MrComment,
    RepositoryContext,
    ReviewFeedback,
)
from gtaf_factory.agents.engineer.context.protocol import ContextAssembler
from gtaf_factory.agents.engineer.context.render import (
    AttachedFile,
    RenderedInstructions,
    RenderInput,
    render_instructions,
)
from gtaf_factory.agents.engineer.context.repo_loader import load_repository_context
from gtaf_factory.agents.engineer.context.strategy import DEFAULT_STRATEGY, ContextStrategy

__all__ = [
    "AttachedFile",
    "DEFAULT_STRATEGY",
    "ArtefactRef",
    "AssembledContext",
    "AssemblyInputs",
    "ContextAssembler",
    "ContextBudget",
    "ContextManifest",
    "ContextStrategy",
    "ContextTooLargeError",
    "FeedbackItem",
    "FeedbackSelectionError",
    "InstructionFile",
    "MrComment",
    "NoReviewFeedbackError",
    "RenderInput",
    "RenderedInstructions",
    "RepositoryContext",
    "ReviewFeedback",
    "ReviewNotActionableError",
    "ReviewSource",
    "build_coding_task",
    "ci_failures_from_artefact",
    "estimate_tokens",
    "load_repository_context",
    "render_instructions",
    "select_review_feedback",
]
