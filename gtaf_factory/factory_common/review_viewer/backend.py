"""What the viewer server needs from the factory: a few read-only calls returning JSON-ready data.

The server knows nothing else about the factory. Everything a page can ever show is something a
backend method returned, and none of the methods changes anything. ``NotFound`` and ``BadRequest``
are how a backend says "there is no such thing" and "that request makes no sense"; any other
exception becomes a generic 500 with no detail (a traceback never reaches the page).
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol


class NotFound(Exception):
    """No such workflow, version, iteration or file."""


class BadRequest(Exception):
    """The request is malformed (an unknown ``against``, a missing path...)."""


class ViewerBackend(Protocol):
    def workflow(self, workflow_id: uuid.UUID) -> dict[str, Any]:
        """The summary of a workflow: story, iterations, CI, review, MR, local copy, version."""

    def etag(self, workflow_id: uuid.UUID) -> str:
        """A cheap fingerprint of everything ``workflow`` shows; equal means nothing changed."""

    def files(self, workflow_id: uuid.UUID, iteration: int, against: str) -> dict[str, Any]:
        """The files changed in one iteration, against ``base`` or the ``previous`` iteration."""

    def file_diff(
        self,
        workflow_id: uuid.UUID,
        iteration: int,
        against: str,
        path: str,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        """Side-by-side rows of one file (a page of them). ``path`` must be one of ``files``."""

    def compare_files(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        """The files that differ between two versions of one local copy."""

    def compare_diff(
        self, version_id: uuid.UUID, other_id: uuid.UUID, path: str, offset: int, limit: int
    ) -> dict[str, Any]:
        """Side-by-side rows of one file between two versions."""

    def shots(self, workflow_id: uuid.UUID, iteration: int) -> dict[str, Any]:
        """The before/after screenshot manifest of one iteration (data, never files)."""

    def compare_shots(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        """The screenshot manifests of the last iteration of two versions, side by side."""

    def shot_file(self, version_id: uuid.UUID, iteration: int, name: str) -> bytes:
        """One PNG the manifest of that iteration names. ``NotFound`` for anything else."""
