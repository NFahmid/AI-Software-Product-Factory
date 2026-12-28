"""Where the Reviewer's diff comes from: an injected ``DiffSource``.

The Reviewer Agent has no repository access and no GitLab credentials. The diff is retrieved by
the orchestration layer, through whatever implements ``DiffSource`` (in production a thin
adapter over ``GitLabService.get_diff`` on a checkout of the pushed branch; its result type is the GitLab integration's ``DiffResult``). Reading only: the source is
never handed anything it could write with, and nothing it returns is trusted.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from gtaf_factory.agents.reviewer.context import DiffFileInput, DiffInput
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.integrations.gitlab.models import DiffResult


class DiffSource(Protocol):
    def get_diff(
        self, workflow_id: uuid.UUID, engineering_run: Artefact, max_bytes: int
    ) -> DiffResult:
        """The diff of the change ``engineering_run`` produced, against its base, with at most
        ``max_bytes`` of patch text (``DiffResult.truncated`` says when it was cut)."""
        ...


def diff_input_from_result(result: DiffResult) -> DiffInput:
    """The GitLab integration's ``DiffResult`` as the Reviewer's own, dependency-free input."""
    return DiffInput(
        base_sha=result.base_sha,
        head_sha=result.head_sha,
        files=[
            DiffFileInput(
                path=f.path,
                old_path=f.old_path,
                status=f.status.value,
                additions=f.additions,
                deletions=f.deletions,
                is_binary=f.is_binary,
                patch=f.patch,
                patch_truncated=f.patch_truncated,
            )
            for f in result.files
        ],
        truncated=result.truncated,
        omitted_files=list(result.omitted_files),
    )
