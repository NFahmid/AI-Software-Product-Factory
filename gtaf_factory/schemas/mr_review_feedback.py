"""Review threads of the Draft MR for one revision round (artefact type ``MR_REVIEW_FEEDBACK``).

What people wrote on the merge request in GitLab, as the engineer receives it: one entry per
unresolved discussion, the text already scrubbed of secrets and capped. It is untrusted text (a
person, or anyone with access to the project, wrote it); the engineer's prompt wraps it as data.
Written by ``WorkflowService.request_mr_revision``; never by a model. It is not the
``HUMAN_FEEDBACK`` verdict (what a person decided after delivery); that stays a separate record.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictInt

from gtaf_factory.schemas.base import ArtefactContentModel

MR_REVIEW_FEEDBACK_SCHEMA = "mr-review-feedback/1"

MAX_THREADS = 30
MAX_BODY_CHARS = 2000


class MrReviewThread(ArtefactContentModel):
    discussion_id: str = Field(min_length=1, max_length=64)
    author: str = Field(min_length=1, max_length=255)
    file_path: str | None = Field(default=None, max_length=1024)
    line: StrictInt | None = Field(default=None, ge=0)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)


class MrReviewFeedbackArtefact(ArtefactContentModel):
    schema_version: Literal["mr-review-feedback/1"]
    workflow_id: str
    mr_iid: StrictInt = Field(ge=1)
    revision_round: StrictInt = Field(ge=1)
    requested_by: str = Field(min_length=1, max_length=200)
    # How the round was asked for: the CLI, the API, or a ``/factory revise`` note or label.
    trigger: Literal["cli", "api", "mr_note", "mr_label"]
    threads: list[MrReviewThread] = Field(min_length=1, max_length=MAX_THREADS)
    source_merge_request_id: str | None = None
