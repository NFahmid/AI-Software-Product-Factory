"""Automatic Draft merge request creation.

``DraftMergeRequestService`` checks the pre-creation gate, creates (or finds) the Draft GitLab MR
through the GitLab integration, records it as a ``MERGE_REQUEST`` artefact and moves the workflow
``REVIEW_PASSED -> DRAFT_MR_CREATED -> AWAITING_HUMAN_REVIEW``. The factory never merges,
approves or un-drafts it. The description is built by pure functions in
``gtaf_factory.orchestrator.merge_request.description``. See docs/CODEBASE_GUIDE.md.
"""

from gtaf_factory.orchestrator.merge_request.description import (
    SECTIONS,
    MrDescriptionData,
    build_mr_description,
    build_mr_title,
    description_hash,
)
from gtaf_factory.orchestrator.merge_request.exceptions import (
    RETRYABLE_MR_CATEGORIES,
    MergeRequestError,
    MrFailureCategory,
)
from gtaf_factory.orchestrator.merge_request.guard import (
    ForbiddenMergeRequestAction,
    MergeRequestGuard,
)
from gtaf_factory.orchestrator.merge_request.service import (
    DraftMergeRequestService,
    MergeRequestGitLab,
    MergeRequestResult,
    MrOutcome,
)

__all__ = [
    "RETRYABLE_MR_CATEGORIES",
    "SECTIONS",
    "DraftMergeRequestService",
    "ForbiddenMergeRequestAction",
    "MergeRequestError",
    "MergeRequestGitLab",
    "MergeRequestGuard",
    "MergeRequestResult",
    "MrDescriptionData",
    "MrFailureCategory",
    "MrOutcome",
    "build_mr_description",
    "build_mr_title",
    "description_hash",
]
