"""Result of executing an approved factory self-improvement run (``SELF_IMPROVEMENT_RUN``)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictBool, StrictInt

from gtaf_factory.schemas.base import ArtefactContentModel

SELF_IMPROVEMENT_RUN_SCHEMA = "self-improvement-run/1"


class SelfImprovementRunArtefact(ArtefactContentModel):
    """Content schema for a ``SELF_IMPROVEMENT_RUN`` artefact."""

    schema_version: Literal["self-improvement-run/1"] = "self-improvement-run/1"
    source_proposal_id: str
    factory_project: str = Field(min_length=3, max_length=300)
    target_branch: str = Field(min_length=1, max_length=120)
    source_branch: str = Field(min_length=3, max_length=200)
    commit_sha: str = Field(min_length=7, max_length=64)
    mr_iid: StrictInt = Field(ge=1)
    mr_url: str = Field(min_length=8, max_length=1000)
    changed_files: list[str] = Field(min_length=1, max_length=30)
    verification_passed: StrictBool
    verification_summary: str = Field(min_length=3, max_length=3000)
    # Replay check of a prompt fix before the MR (verified | not_better | unmeasured)
    replay_status: Literal["verified", "not_better", "unmeasured"] | None = None
    replay_summary: str | None = Field(default=None, max_length=3000)
    #: True when the replay showed no gain and a person opened the MR anyway ("unverified").
    unverified_override: StrictBool = False
