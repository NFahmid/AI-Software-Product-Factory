"""The GitLab-backed ``DiffSource``: the diff the Reviewer sees, read from the pushed branch.

It implements ``gtaf_factory.orchestrator.review.diff.DiffSource`` on top of the GitLab integration module and
nothing else. The Reviewer never touches GitLab: the orchestration layer asks this adapter for
the diff, and the adapter hands back a ``DiffResult`` and nothing that could write.

What it does for one engineering run:

1. Reads the branch and the commit the run recorded (``branch``, ``commit_sha``). A run that
   recorded neither has no diff to give.
2. Asks GitLab where the branch head is *before cloning anything*. A head that is not the run's
   ``commit_sha`` means the branch moved (or the run never pushed what it says): the diff would
   be of code that CI did not check, so it fails with ``HEAD_MISMATCH`` rather than return a diff
   of unknown provenance.
3. Clones the repository into a disposable workspace, checks out the feature branch (an existing
   remote branch: nothing is created, pushed or changed), re-verifies the local head against the
   commit, and asks the integration for the diff against the base branch within ``max_bytes``
   (the integration's own budget logic: ``DiffResult.truncated`` and ``omitted_files`` say what
   is missing). The workspace is removed afterwards, whatever happened.
4. While the checkout exists, reads the full text of the changed files at that commit (budgeted,
   redacted, denied names skipped) and keeps it for ``files_for``: the Reviewer judges a change
   against the code around it, not only the hunks.

**Credentials.** The adapter is typed against ``GitLabDiffService``, a protocol that lists only
read operations (verify, branch head lookup, clone, check out, diff). Of the integration's three
credentials these use the *read* one (clone, fetch, API reads) and no other: there is no push,
commit, merge-request or approval call in this module (a test enforces it), and no token or
credential is passed in, stored or logged here. Failures carry the integration's redacted
messages.

**No clone, when the clone fails.** A clone of a large repository can drop half-way (``early
EOF``, exit 128) while GitLab itself answers. When the clone fails for a temporary reason
(network, timeout, rate limit) and the service can read over the API, the same diff is read with
two small API requests (``get_diff_via_api``: the merge base, then a compare from it, under the
same byte budget) and the changed files' full text with ``read_file_via_api`` at the run's commit.
The head check against the run's commit is the same. Only if that fails too is the clone's error
reported.

Every failure is a ``DiffUnavailableError`` with a ``reason`` and a ``retryable`` flag (only the
transient GitLab categories: rate limit, timeout, network), which the review step maps to
``DIFF_UNAVAILABLE`` and retries under the stage plan, then pauses (``transient``).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.context.repo_loader import is_denied_name
from gtaf_factory.agents.reviewer.context import ChangedFileText
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.factory_common.redaction import get_logger, redact_secrets
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitLabIntegrationError,
    PermissionDeniedError,
    RepositoryNotFoundError,
)
from gtaf_factory.integrations.gitlab.models import (
    BranchInfo,
    CloneResult,
    DiffResult,
    RepositoryVerification,
)
from gtaf_factory.integrations.gitlab.workspace import Workspace
from gtaf_factory.orchestrator.artefacts.exceptions import ArtefactNotFoundError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

logger = get_logger(__name__)

WORKSPACE_RUN_PREFIX = "review-"


class DiffFailureReason(enum.StrEnum):
    RUN_RECORD_INCOMPLETE = "RUN_RECORD_INCOMPLETE"  # no branch / commit / story on the run
    BRANCH_NOT_FOUND = "BRANCH_NOT_FOUND"  # the feature branch is not on the remote
    HEAD_MISMATCH = "HEAD_MISMATCH"  # the branch head is not the run's commit
    PERMISSION_DENIED = "PERMISSION_DENIED"  # the read credential may not read it
    REPOSITORY_NOT_FOUND = "REPOSITORY_NOT_FOUND"
    TRANSIENT = "TRANSIENT"  # rate limit, timeout, network: worth one more try
    GITLAB_ERROR = "GITLAB_ERROR"  # anything else the integration refused


class DiffUnavailableError(Exception):
    """No diff of known provenance can be had for this engineering run."""

    def __init__(
        self,
        reason: DiffFailureReason,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.retryable = retryable
        self.details = details or {}
        super().__init__(f"{reason.value}: {message}")


class GitLabDiffService(Protocol):
    """The read-only slice of ``GitLabService`` this adapter may use (no write operation)."""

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
    def get_diff(self, workspace: Workspace, max_bytes: int | None = None) -> DiffResult: ...


class ApiDiffService(Protocol):
    """The read-only API fallback (``GitLabService`` has it; a service without it never falls
    back)."""

    def get_diff_via_api(
        self, workflow_id: str, head_sha: str, max_bytes: int | None = None
    ) -> DiffResult: ...
    def read_file_via_api(self, workflow_id: str, path: str, ref: str) -> bytes: ...


#: How many changed files are read over the API for the Reviewer's full-file view.
API_FILE_READS = 30


class WorkspaceFactory(Protocol):
    def create(
        self, workflow_id: str, run_id: str | None = None, *, keep: bool = False
    ) -> AbstractContextManager[Workspace]: ...


class GitLabDiffSource:
    def __init__(
        self, gitlab: GitLabDiffService, workspaces: WorkspaceFactory, db: Session
    ) -> None:
        self._gitlab = gitlab
        self._workspaces = workspaces
        self._artefacts = ArtefactService(db)
        self._files: dict[str, tuple[ChangedFileText, ...]] = {}

    def files_for(self, commit_sha: str) -> tuple[ChangedFileText, ...]:
        """The changed files' full text at ``commit_sha`` (read with the last diff of it)."""
        return self._files.get(commit_sha, ())

    def get_diff(
        self, workflow_id: uuid.UUID, engineering_run: Artefact, max_bytes: int
    ) -> DiffResult:
        wf = str(workflow_id)
        branch, commit, story_id = self._recorded(engineering_run)
        try:
            return self._read(
                wf, branch, commit, story_id, self._story_title(engineering_run), max_bytes
            )
        except DiffUnavailableError:
            raise
        except GitLabIntegrationError as exc:
            raise _translate(exc) from exc

    # -- the steps ---------------------------------------------------------------------

    def _read(
        self, wf: str, branch: str, commit: str, story_id: str, title: str, max_bytes: int
    ) -> DiffResult:
        self._gitlab.verify_repository(wf)
        try:
            remote_head = self._gitlab.get_remote_ref_sha(wf, branch)
        except RepositoryNotFoundError as exc:
            raise DiffUnavailableError(
                DiffFailureReason.BRANCH_NOT_FOUND,
                f"the branch '{branch}' is not on the remote",
                details={"branch": branch},
            ) from exc
        if remote_head != commit:
            raise _mismatch(branch, commit, remote_head, "remote branch head")

        with self._workspaces.create(wf, f"{WORKSPACE_RUN_PREFIX}{uuid.uuid4().hex[:12]}") as ws:
            try:
                clone = self._gitlab.clone_repository(ws)
            except GitLabIntegrationError as exc:
                api = self._gitlab if hasattr(self._gitlab, "get_diff_via_api") else None
                if not exc.retryable or api is None:
                    raise
                return self._read_via_api(api, wf, branch, commit, max_bytes, exc)  # type: ignore[arg-type]
            self._gitlab.checkout_base_branch(ws)
            info = self._gitlab.create_feature_branch(
                ws, story_id, title, "reuse", branch_name=branch
            )
            if info.name != branch or not info.existed_remotely:
                raise DiffUnavailableError(
                    DiffFailureReason.BRANCH_NOT_FOUND,
                    f"the checked-out branch is not the run's existing branch '{branch}'",
                    details={"branch": branch, "checked_out": info.name},
                )
            diff = self._gitlab.get_diff(ws, max_bytes=max_bytes)
            if diff.head_sha != commit:
                raise _mismatch(branch, commit, diff.head_sha, "checked-out head")
            repo_path = getattr(clone, "repo_path", None)
            if repo_path is not None:
                self._files[commit] = read_changed_files(Path(repo_path), diff)
            return diff

    def _read_via_api(
        self,
        api: ApiDiffService,
        wf: str,
        branch: str,
        commit: str,
        max_bytes: int,
        clone_error: GitLabIntegrationError,
    ) -> DiffResult:
        """The clone failed for a temporary reason: read the same diff over the API."""
        logger.warning(
            "workflow %s: clone failed (%s); reading the diff over the GitLab API instead",
            wf,
            clone_error.category.value,
        )
        try:
            diff = api.get_diff_via_api(wf, commit, max_bytes=max_bytes)
        except Exception as api_error:  # noqa: BLE001 - a fallback never makes it worse
            # Both ways failed: the clone's error is the one that explains it.
            raise clone_error from api_error
        if diff.head_sha != commit:
            raise _mismatch(branch, commit, diff.head_sha, "API compare head")

        unseen = set(diff.omitted_files) | {f.path for f in diff.files if f.patch_truncated}
        wanted = sorted(
            (f for f in diff.files if not f.is_binary and f.status.value != "deleted"),
            key=lambda f: (f.path not in unseen, f.additions + f.deletions, f.path),
        )[:API_FILE_READS]
        allowed = {f.path for f in wanted}

        def from_api(name: str) -> str | None:
            if name not in allowed:
                return None
            try:
                data = api.read_file_via_api(wf, name, commit)
            except Exception:  # noqa: BLE001 - a file the Reviewer cannot see is only less context
                return None
            if len(data) > _MAX_FILE_BYTES:
                return None
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                return None

        self._files[commit] = pick_changed_files(diff, from_api)
        return diff

    @staticmethod
    def _recorded(run: Artefact) -> tuple[str, str, str]:
        content = run.content
        branch, commit, story_id = (
            content.get("branch"),
            content.get("commit_sha"),
            content.get("story_id"),
        )
        missing = [
            name
            for name, value in (("branch", branch), ("commit_sha", commit), ("story_id", story_id))
            if not isinstance(value, str) or not value
        ]
        if missing:
            raise DiffUnavailableError(
                DiffFailureReason.RUN_RECORD_INCOMPLETE,
                f"the engineering run does not record: {', '.join(missing)}",
                details={"missing": missing},
            )
        return str(branch), str(commit), str(story_id)

    def _story_title(self, run: Artefact) -> str:
        """The story's title (the branch name is derived from it); from the run's own story."""
        trace = run.content.get("traceability")
        story_ref = trace.get("story_artefact_id") if isinstance(trace, dict) else None
        try:
            story = self._artefacts.get_latest_version(uuid.UUID(str(story_ref)))
        except (ValueError, ArtefactNotFoundError) as exc:
            raise DiffUnavailableError(
                DiffFailureReason.RUN_RECORD_INCOMPLETE,
                "the engineering run does not name a readable story",
            ) from exc
        return str(story.content.get("title") or "")


#: The full changed files the Reviewer is shown: total and per-file character budgets. A large
#: test file (16k characters for a theme change) must fit whole, or the Reviewer cannot confirm the
#: tests an acceptance criterion needs and blocks every round on something no fix can change.
FULL_FILES_BUDGET_CHARS = 100_000
FULL_FILE_MAX_CHARS = 40_000
_MAX_FILE_BYTES = 400_000


def read_changed_files(repo: Path, diff: DiffResult) -> tuple[ChangedFileText, ...]:
    """Each changed text file's content after the change (from the checkout), within the budget."""
    root = repo.resolve()

    def from_disk(name: str) -> str | None:
        path = (root / name).resolve()
        try:
            path.relative_to(root)
            if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
                return None
            return path.read_text(encoding="utf-8")
        except (OSError, ValueError, UnicodeDecodeError):
            return None

    return pick_changed_files(diff, from_disk)


def pick_changed_files(
    diff: DiffResult, read: Callable[[str], str | None]
) -> tuple[ChangedFileText, ...]:
    """Each changed text file's content after the change, as ``read`` gives it, within the budget.

    The files whose patch the diff cut short or left out come first: the diff already shows the
    others whole, so their full text is where the budget helps the Reviewer most. Then smallest
    first, so as many files as possible fit.
    """
    unseen = set(diff.omitted_files) | {f.path for f in diff.files if f.patch_truncated}
    found: list[tuple[str, str]] = []
    for f in diff.files:
        if f.is_binary or f.status.value == "deleted" or is_denied_name(Path(f.path).name):
            continue
        text = read(f.path)
        if text is None:
            continue
        found.append((f.path, redact_secrets(text)))
    picked: list[ChangedFileText] = []
    remaining = FULL_FILES_BUDGET_CHARS
    for name, text in sorted(
        found, key=lambda item: (item[0] not in unseen, len(item[1]), item[0])
    ):
        limit = min(FULL_FILE_MAX_CHARS, remaining)
        if limit < 200:
            break
        picked.append(ChangedFileText(path=name, text=text[:limit], truncated=len(text) > limit))
        remaining -= min(len(text), limit)
    return tuple(sorted(picked, key=lambda f: f.path))


def _mismatch(branch: str, expected: str, actual: str, what: str) -> DiffUnavailableError:
    return DiffUnavailableError(
        DiffFailureReason.HEAD_MISMATCH,
        f"the {what} of '{branch}' is {actual[:12]}, not the engineering run's commit "
        f"{expected[:12]}; refusing a diff of code that CI did not check",
        details={"branch": branch, "expected": expected, "actual": actual},
    )


def _translate(exc: GitLabIntegrationError) -> DiffUnavailableError:
    if isinstance(exc, (PermissionDeniedError, AuthenticationFailedError)):
        reason = DiffFailureReason.PERMISSION_DENIED
    elif isinstance(exc, RepositoryNotFoundError):
        reason = DiffFailureReason.REPOSITORY_NOT_FOUND
    elif exc.retryable:
        reason = DiffFailureReason.TRANSIENT
    else:
        reason = DiffFailureReason.GITLAB_ERROR
    return DiffUnavailableError(
        reason,
        exc.message,  # already redacted by the integration
        retryable=exc.retryable,
        details={"gitlab_category": exc.category.value, **diagnostics_of(exc)},
    )


#: How much of git's error output a failure keeps: the end of it, where git says what went wrong.
STDERR_TAIL_CHARS = 1500


def diagnostics_of(exc: GitLabIntegrationError) -> dict[str, Any]:
    """The evidence a person needs to tell why a git/GitLab call failed: the command, its exit
    code and the end of its error output. All of it is already redacted by the integration."""
    details = exc.details or {}
    found: dict[str, Any] = {}
    for key in ("command", "returncode", "subcommand", "status_code"):
        if details.get(key) is not None:
            found[key] = details[key]
    stderr = details.get("stderr")
    if isinstance(stderr, str) and stderr.strip():
        found["stderr"] = stderr.strip()[-STDERR_TAIL_CHARS:]
    return found
