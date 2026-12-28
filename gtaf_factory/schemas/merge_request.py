"""Merge request artefact schema (artefact type ``MERGE_REQUEST``).

Records the Draft GitLab merge request the factory opened for a workflow whose change passed CI
and review: where it is (IID, URL, branches), that it is a Draft, which commit it carries, a hash
of the description that was generated for it, and the lineage of everything it was built from
(parents: the review and the engineering run). Written deterministically by
``gtaf_factory.orchestrator.merge_request``; no model produces any of it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel

MERGE_REQUEST_SCHEMA = "merge-request/1"


class MergeRequestArtefact(ArtefactContentModel):
    """Content schema for a ``MERGE_REQUEST`` artefact."""

    schema_version: Literal["merge-request/1"] = "merge-request/1"
    workflow_id: str = Field(min_length=1)
    repository: str = Field(min_length=1, max_length=300, description="Project path or id.")
    mr_iid: int = Field(ge=1, description="The merge request's project-scoped IID.")
    mr_url: str = Field(min_length=1, max_length=1000)
    title: str = Field(min_length=1, max_length=255)
    source_branch: str = Field(min_length=1, max_length=200)
    target_branch: str = Field(min_length=1, max_length=200)
    draft: Literal[True] = Field(description="Always true: a ready MR is never recorded.")
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40,64}$", description="The reviewed commit.")
    description_hash: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the generated description."
    )
    adopted_existing: bool = Field(
        description="True when an open MR for the branch already existed and was recorded as is."
    )
    target_is_preferred: bool = Field(
        default=False,
        description="True when the MR went to the policy's preferred branch (dev); False when it "
        "went to the branch the work started from.",
    )
    # What it was built from (artefact lineage ids and the version used).
    source_story_id: str = Field(min_length=1)
    source_story_version: int = Field(ge=1)
    source_design_id: str = Field(min_length=1)
    source_design_version: int = Field(ge=1)
    source_engineering_run_id: str = Field(min_length=1)
    source_engineering_run_version: int = Field(ge=1)
    source_ci_result_id: str = Field(min_length=1)
    source_ci_result_version: int = Field(ge=1)
    source_review_id: str = Field(min_length=1)
    source_review_version: int = Field(ge=1)
    iteration: int = Field(ge=1, description="The engineering iteration this MR carries.")
    revision_round: int = Field(
        default=0,
        ge=0,
        description="The review-comment revision round this record closes (0: the first delivery).",
    )
