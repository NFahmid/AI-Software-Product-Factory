"""The GitLab-backed ``WorkspaceProvider``: a fresh checkout of what an engineering run pushed.

``run_engineering`` deletes its own workspace, so before the CI step can validate the code
something has to bring the pushed feature branch back. This provider does exactly that and
nothing else, with the same read-only discipline as ``GitLabDiffSource``:

1. Reads the branch, commit and story the engineering run recorded. A run that recorded none
   of them has nothing to check out.
2. Asks GitLab where the branch head is *before cloning anything*. A head that is not the run's
   ``commit_sha`` means the branch moved: CI would judge code the run never produced, so it
   refuses (``WorkspaceUnavailableError``) rather than validate something of unknown provenance.
3. Clones into a disposable workspace under the factory workspace root, checks out the existing
   feature branch (nothing is created, pushed or changed) and re-verifies the local head.
4. Yields the repository path; the workspace is removed on exit, whatever happened.

**Credentials.** Typed against ``GitLabCheckoutService``, a protocol of read operations only
(verify, branch head lookup, clone, check out). No push, commit, merge-request or approval call
exists in this module, and no token is passed in, stored or logged here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError, RepositoryNotFoundError
from gtaf_factory.integrations.gitlab.models import BranchInfo, CloneResult, RepositoryVerification
from gtaf_factory.integrations.gitlab.workspace import Workspace
from gtaf_factory.orchestrator.artefacts.exceptions import ArtefactNotFoundError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

logger = get_logger(__name__)

WORKSPACE_RUN_PREFIX = "ci-"


class WorkspaceUnavailableError(Exception):
    """No checkout of the engineering run's code of known provenance can be had."""


class GitLabCheckoutService(Protocol):
    """The read-only slice of ``GitLabService`` this provider may use (no write operation)."""

    def verify_repository(
        self, workflow_id: str, *, force_refresh: bool = False
    ) -> RepositoryVerification: ...
    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str: ...
    def clone_repository(
        self, workspace: Workspace, *, depth: int | None = None
    ) -> CloneResult: ...
    def checkout_base_branch(self, workspace: Workspace) -> Any: ...
    def create_feature_branch(
        self,
        workspace: Workspace,
        story_id: str,
        title: str,
        if_exists: Any = "fail",
        *,
        branch_name: str | None = None,
    ) -> BranchInfo: ...


class WorkspaceFactory(Protocol):
    def create(
        self, workflow_id: str, run_id: str | None = None, *, keep: bool = False
    ) -> AbstractContextManager[Workspace]: ...


class GitLabWorkspaceProvider:
    def __init__(
        self, gitlab: GitLabCheckoutService, workspaces: WorkspaceFactory, db: Session
    ) -> None:
        self._gitlab = gitlab
        self._workspaces = workspaces
        self._artefacts = ArtefactService(db)

    @contextmanager
    def open(self, workflow_id: uuid.UUID, engineering_run: Artefact) -> Iterator[Path]:
        wf = str(workflow_id)
        branch, commit, story_id = self._recorded(engineering_run)
        title = self._story_title(engineering_run)
        try:
            self._gitlab.verify_repository(wf)
            try:
                remote_head = self._gitlab.get_remote_ref_sha(wf, branch)
            except RepositoryNotFoundError as exc:
                raise WorkspaceUnavailableError(
                    f"the branch '{branch}' is not on the remote"
                ) from exc
            if remote_head != commit:
                raise _mismatch(branch, commit, remote_head, "remote branch head")
            run_id = f"{WORKSPACE_RUN_PREFIX}{uuid.uuid4().hex[:12]}"
            with self._workspaces.create(wf, run_id) as ws:
                self._gitlab.clone_repository(ws)
                self._gitlab.checkout_base_branch(ws)
                info = self._gitlab.create_feature_branch(
                    ws, story_id, title, "reuse", branch_name=branch
                )
                if info.name != branch or not info.existed_remotely:
                    raise WorkspaceUnavailableError(
                        f"the checked-out branch is not the run's existing branch '{branch}'"
                    )
                yield ws.repo_path
        except GitLabIntegrationError as exc:
            # The integration's messages are already redacted.
            raise WorkspaceUnavailableError(exc.message) from exc

    @staticmethod
    def _recorded(run: Artefact) -> tuple[str, str, str]:
        content = run.content
        values = {key: content.get(key) for key in ("branch", "commit_sha", "story_id")}
        missing = [key for key, value in values.items() if not isinstance(value, str) or not value]
        if missing:
            raise WorkspaceUnavailableError(
                f"the engineering run does not record: {', '.join(missing)}"
            )
        return str(values["branch"]), str(values["commit_sha"]), str(values["story_id"])

    def _story_title(self, run: Artefact) -> str:
        trace = run.content.get("traceability")
        story_ref = trace.get("story_artefact_id") if isinstance(trace, dict) else None
        try:
            story = self._artefacts.get_latest_version(uuid.UUID(str(story_ref)))
        except (ValueError, ArtefactNotFoundError) as exc:
            raise WorkspaceUnavailableError(
                "the engineering run does not name a readable story"
            ) from exc
        return str(story.content.get("title") or "")


def _mismatch(branch: str, expected: str, actual: str, what: str) -> WorkspaceUnavailableError:
    return WorkspaceUnavailableError(
        f"the {what} of '{branch}' is {actual[:12]}, not the engineering run's commit "
        f"{expected[:12]}; refusing to validate code the run did not produce"
    )


__all__ = ["GitLabWorkspaceProvider", "WorkspaceUnavailableError"]
