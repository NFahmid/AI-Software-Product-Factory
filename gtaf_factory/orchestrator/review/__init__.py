"""Reviewer Agent orchestration: ``run_review`` and its parts.

See ``gtaf_factory.orchestrator.review.service`` for the flow and ``docs/architecture.md`` (Reviewer agent) for the inputs,
guardrails and artefact links. Not wired into the graph yet.
"""

from gtaf_factory.orchestrator.review.assembler import AssembledReview, ReviewContextAssembler
from gtaf_factory.orchestrator.review.diff import DiffSource, diff_input_from_result
from gtaf_factory.orchestrator.review.exceptions import (
    ReviewError,
    ReviewFailureCategory,
    ReviewGenerationFailedError,
    ReviewInputError,
    ReviewNotAllowedError,
)
from gtaf_factory.orchestrator.review.gitlab_diff import (
    DiffFailureReason,
    DiffUnavailableError,
    GitLabDiffSource,
)
from gtaf_factory.orchestrator.review.independence import (
    IndependenceAssessment,
    IndependencePolicy,
    ModelIdentity,
    assess_independence,
    engineering_identity,
)
from gtaf_factory.orchestrator.review.service import ReviewRunResult, ReviewService, run_review
from gtaf_factory.orchestrator.review.step import (
    ReviewOutcome,
    ReviewStepError,
    ReviewStepResult,
    ReviewStepService,
)

__all__ = [
    "AssembledReview",
    "DiffFailureReason",
    "DiffSource",
    "DiffUnavailableError",
    "GitLabDiffSource",
    "IndependenceAssessment",
    "IndependencePolicy",
    "ModelIdentity",
    "ReviewContextAssembler",
    "ReviewError",
    "ReviewFailureCategory",
    "ReviewGenerationFailedError",
    "ReviewInputError",
    "ReviewNotAllowedError",
    "ReviewOutcome",
    "ReviewRunResult",
    "ReviewService",
    "ReviewStepError",
    "ReviewStepResult",
    "ReviewStepService",
    "assess_independence",
    "diff_input_from_result",
    "engineering_identity",
    "run_review",
]
