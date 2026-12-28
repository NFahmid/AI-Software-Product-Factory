"""Thin, retrying, error-translating wrapper over ``python-gitlab``.

One ``GitLabApiClient`` instance exists per credential (read / write / MR).

Intentionally absent: any method that merges or approves a merge request,
deletes branches/projects, edits protected-branch settings or touches CI
variables. Method names also avoid the word "merge" so the introspection test
in the unit suite can prove that absence.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar

import gitlab
import gitlab.exceptions as gl_exc
import requests
from pydantic import SecretStr

from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.integrations.gitlab.errors import (
    FailureCategory,
    GitLabIntegrationError,
    GitLabTimeoutError,
    NetworkError,
    PermissionDeniedError,
    RateLimitedError,
    RepositoryNotFoundError,
    error_for,
)
from gtaf_factory.integrations.gitlab.redaction import default_redactor, get_logger
from gtaf_factory.policy_engine.models import RetrySpec

logger = get_logger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class ApiUser:
    id: int
    username: str
    name: str | None


@dataclass(frozen=True)
class ProjectInfo:
    id: int
    path_with_namespace: str
    name: str
    description: str | None
    default_branch: str | None
    http_url_to_repo: str
    web_url: str
    visibility: str | None
    last_activity_at: datetime | None
    # Effective access level of the calling credential from the project payload
    # (``permissions``); ``None`` when GitLab does not report it.
    permission_level: int | None


@dataclass(frozen=True)
class BranchApiInfo:
    name: str
    protected: bool
    commit_sha: str | None


@dataclass(frozen=True)
class AccessLevel:
    level: int
    source: str  # "members_api" | "project_permissions" | "unknown"


@dataclass(frozen=True)
class MrApiInfo:
    iid: int
    web_url: str
    state: str
    draft: bool
    source_branch: str
    target_branch: str
    title: str
    description_length: int
    # Added for the MR lifecycle (defaults keep older constructors working).
    head_sha: str | None = None
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class MrNoteInfo:
    """One note of a review discussion (``body`` is untrusted text)."""

    note_id: int
    author_id: int | None
    author_username: str
    body: str
    created_at: datetime | None
    system: bool
    # Position on a changed file, for an inline (diff) note.
    file_path: str | None = None
    line: int | None = None
    resolvable: bool = False
    resolved: bool = False


@dataclass(frozen=True)
class MrDiscussion:
    discussion_id: str
    notes: tuple[MrNoteInfo, ...]


@dataclass(frozen=True)
class BranchCommitInfo:
    sha: str
    parent_ids: tuple[str, ...]
    author_name: str
    title: str


@dataclass(frozen=True)
class BranchComparison:
    """How far ``head`` is ahead of ``base`` (read-only compare)."""

    commits_ahead: int


@dataclass(frozen=True)
class CompareFileDiff:
    """One file of a GitLab compare (``GET /projects/:id/repository/compare``)."""

    old_path: str
    new_path: str
    diff: str
    new_file: bool = False
    deleted_file: bool = False
    renamed_file: bool = False
    #: GitLab left the patch out (too large, or collapsed).
    too_large: bool = False


@dataclass(frozen=True)
class CompareDiffResult:
    """The change from the merge base of ``base`` and ``head`` to ``head``, read over the API
    (no clone): what the review falls back to when cloning the repository fails."""

    base_sha: str
    head_sha: str
    diffs: tuple[CompareFileDiff, ...]


@dataclass(frozen=True)
class PipelineJobApiInfo:
    name: str
    stage: str
    status: str


@dataclass(frozen=True)
class PipelineApiInfo:
    """The project's own CI pipeline for a ref, as GitLab reports it (not the factory's checks)."""

    pipeline_id: int
    status: str
    sha: str | None
    source: str | None
    web_url: str | None
    jobs: tuple[PipelineJobApiInfo, ...] = ()


class GitLabApi(Protocol):
    """What ``GitLabService`` needs from a client (tests inject fakes of this)."""

    role: str

    def get_current_user(self) -> ApiUser: ...
    def get_project(self, project: str | int) -> ProjectInfo: ...
    def get_branch(self, project_id: int, branch: str) -> BranchApiInfo: ...
    def list_protected_branches(self, project_id: int) -> list[str]: ...
    def get_access_level(self, project_id: int, user_id: int) -> AccessLevel: ...
    def get_token_scopes(self) -> list[str] | None: ...
    def find_open_mrs(
        self, project_id: int, source_branch: str, target_branch: str | None = None
    ) -> list[MrApiInfo]: ...
    def compare_branches(self, project_id: int, base: str, head: str) -> BranchComparison: ...
    def compare_diff(self, project_id: int, base: str, head: str) -> CompareDiffResult: ...
    def read_file(self, project_id: int, path: str, ref: str) -> bytes: ...
    def create_mr(
        self,
        project_id: int,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
    ) -> MrApiInfo: ...
    def get_mr(self, project_id: int, iid: int) -> MrApiInfo: ...
    def latest_pipeline(self, project_id: int, ref: str) -> PipelineApiInfo | None: ...
    def list_mr_discussions(self, project_id: int, iid: int) -> list[MrDiscussion]: ...
    def list_commits_since(
        self, project_id: int, base_sha: str, head: str
    ) -> list[BranchCommitInfo]: ...
    def reply_to_mr_discussion(
        self, project_id: int, iid: int, discussion_id: str, body: str
    ) -> int: ...
    def remove_mr_label(self, project_id: int, iid: int, label: str) -> None: ...


@dataclass
class GitLabClients:
    read: GitLabApi
    write: GitLabApi
    mr: GitLabApi


# ----- error translation ---------------------------------------------------------------


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date)."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    now = datetime.now(when.tzinfo)
    return max(0.0, (when - now).total_seconds())


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def translate_exception(
    exc: BaseException, operation: str, *, retry_after: float | None = None
) -> GitLabIntegrationError:
    """Map python-gitlab / requests exceptions to ``GitLabIntegrationError``."""
    if isinstance(exc, GitLabIntegrationError):
        return exc
    details: dict[str, Any] = {"operation": operation, "cause": type(exc).__name__}

    if any(isinstance(e, requests.exceptions.Timeout) for e in _cause_chain(exc)):
        return GitLabTimeoutError(f"GitLab API timed out during {operation}", details=details)

    code = getattr(exc, "response_code", None)
    if isinstance(exc, gl_exc.GitlabAuthenticationError) or code == 401:
        return error_for(
            FailureCategory.GITLAB_AUTH_FAILURE,
            f"GitLab rejected the credential during {operation}",
            details={**details, "status": 401},
        )
    if isinstance(code, int):
        details["status"] = code
        message = _safe_error_message(exc)
        if message:
            details["gitlab_message"] = message
        if code == 403:
            return PermissionDeniedError(
                f"GitLab denied access during {operation}", details=details
            )
        if code == 404:
            return RepositoryNotFoundError(
                f"GitLab resource not found during {operation}", details=details
            )
        if code == 409:
            return error_for(
                FailureCategory.GIT_CONFLICT,
                f"GitLab reported a conflict during {operation}",
                details=details,
            )
        if code == 429:
            return RateLimitedError(
                f"GitLab rate limit hit during {operation}",
                retry_after=retry_after,
                details=details,
            )
        if code >= 500:
            return NetworkError(f"GitLab server error ({code}) during {operation}", details=details)
        if code in (400, 405, 406, 422):
            return error_for(
                FailureCategory.INVALID_INPUT,
                f"GitLab rejected the request during {operation}",
                details=details,
            )
        return error_for(
            FailureCategory.GIT_COMMAND_FAILED,
            f"GitLab request failed ({code}) during {operation}",
            details=details,
        )

    if isinstance(
        exc,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            gl_exc.GitlabConnectionError,
            gl_exc.GitlabParsingError,
        ),
    ):
        return NetworkError(f"Could not reach GitLab during {operation}", details=details)
    return error_for(
        FailureCategory.GIT_COMMAND_FAILED,
        f"Unexpected GitLab client error during {operation}",
        details=details,
    )


def _safe_error_message(exc: BaseException) -> str:
    raw = getattr(exc, "error_message", "")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return str(raw)[:300]


# ----- python-gitlab plumbing ----------------------------------------------------------


class _ResponseTap:
    """Remembers ``Retry-After`` of the latest response (exceptions carry no headers)."""

    def __init__(self) -> None:
        self._local = threading.local()

    def reset(self) -> None:
        self._local.retry_after = None

    @property
    def retry_after(self) -> float | None:
        value: float | None = getattr(self._local, "retry_after", None)
        return value

    def hook(self, response: requests.Response, *_: Any, **__: Any) -> requests.Response:
        self._local.retry_after = parse_retry_after(response.headers.get("Retry-After"))
        return response


class _Gitlab(gitlab.Gitlab):
    """python-gitlab client with its own sleep/retry behaviour switched off.

    Retrying is owned by ``GitLabApiClient._call`` so that the backoff is
    bounded and only retryable categories are retried.
    """

    def http_request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs["obey_rate_limit"] = False
        kwargs["retry_transient_errors"] = False
        return super().http_request(*args, **kwargs)


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) else None


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _mr_from_attrs(attrs: dict[str, Any]) -> MrApiInfo:
    return MrApiInfo(
        iid=int(attrs["iid"]),
        web_url=str(attrs.get("web_url", "")),
        state=str(attrs.get("state", "")),
        draft=bool(attrs.get("draft") or attrs.get("work_in_progress")),
        source_branch=str(attrs.get("source_branch", "")),
        target_branch=str(attrs.get("target_branch", "")),
        title=str(attrs.get("title", "")),
        description_length=len(attrs.get("description") or ""),
        head_sha=attrs.get("sha") if isinstance(attrs.get("sha"), str) else None,
        merged_at=_parse_dt(attrs.get("merged_at")),
        closed_at=_parse_dt(attrs.get("closed_at")),
        labels=tuple(str(x) for x in (attrs.get("labels") or []) if isinstance(x, str)),
    )


def _note_from_attrs(attrs: dict[str, Any]) -> MrNoteInfo:
    raw_author = attrs.get("author")
    author: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
    raw_position = attrs.get("position")
    position: dict[str, Any] = raw_position if isinstance(raw_position, dict) else {}
    line = position.get("new_line") or position.get("old_line")
    path = position.get("new_path") or position.get("old_path")
    return MrNoteInfo(
        note_id=int(attrs["id"]),
        author_id=_int_or_none(author.get("id")),
        author_username=str(author.get("username") or ""),
        body=str(attrs.get("body") or ""),
        created_at=_parse_dt(attrs.get("created_at")),
        system=bool(attrs.get("system")),
        file_path=str(path) if isinstance(path, str) else None,
        line=line if isinstance(line, int) else None,
        resolvable=bool(attrs.get("resolvable")),
        resolved=bool(attrs.get("resolved")),
    )


#: Failures a lost connection can cause (as opposed to a rejected request or a bug).
_NETWORK_CATEGORIES = frozenset({FailureCategory.NETWORK_ERROR, FailureCategory.TIMEOUT})


class GitLabApiClient:
    def __init__(
        self,
        *,
        url: str,
        token: SecretStr,
        role: str,
        timeout_seconds: float,
        retry_for: Callable[[str], RetrySpec],
        gl: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        wait_for_network: Callable[[str], bool] = wait_if_offline,
    ) -> None:
        """``timeout_seconds`` and ``retry_for`` come from the policy engine
        (``timeout_for("gitlab_api")`` and ``retry_for(category)``).

        ``wait_for_network`` is asked after a network failure or a timeout: while the machine is
        offline it waits (growing backoff) and returns True, and the call is made again without
        using up one of the policy's attempts. Online, it returns False at once."""
        self.role = role
        self._wait_for_network = wait_for_network
        self._retry_for = retry_for
        self._sleep = sleep
        self._rng = rng
        self._tap = _ResponseTap()
        default_redactor.register(token)
        if gl is not None:
            self._gl: Any = gl
        else:
            session = requests.Session()
            session.hooks["response"].append(self._tap.hook)
            self._gl = _Gitlab(
                url,
                private_token=token.get_secret_value(),
                timeout=timeout_seconds,
                session=session,
                retry_transient_errors=False,
            )

    # ----- retry core -------------------------------------------------------------------

    def _delay(self, attempt: int, err: GitLabIntegrationError, spec: RetrySpec) -> float | None:
        """Seconds to wait before retry ``attempt`` (0-based); ``None`` = do not retry."""
        if isinstance(err, RateLimitedError) and err.retry_after is not None:
            if not spec.honor_retry_after:
                return spec.delay(attempt, self._rng())
            # A Retry-After beyond the policy's maximum backoff is not worth waiting for.
            if err.retry_after > spec.backoff_max_seconds:
                return None
            return err.retry_after
        return spec.delay(attempt, self._rng())

    def _call(
        self,
        operation: str,
        fn: Callable[[], T],
        *,
        reconcile: Callable[[], T | None] | None = None,
    ) -> T:
        """Run ``fn`` translating errors and retrying retryable categories only.

        How often and how long to wait comes from the retry policy for the
        error's category. ``reconcile`` is for non-idempotent writes: before
        retrying after an *ambiguous* failure (timeout / 5xx / connection drop)
        it checks whether the earlier attempt actually succeeded.
        """
        attempt = 0
        while True:
            self._tap.reset()
            try:
                return fn()
            except Exception as exc:
                err = translate_exception(exc, operation, retry_after=self._tap.retry_after)
            if err.category in _NETWORK_CATEGORIES and self._wait_for_network(
                f"GitLab {operation}"
            ):
                # The machine was offline and is back: the attempt did not fail because of the
                # request, so it does not count. A write that may have gone through is checked
                # first, as for any ambiguous failure.
                if reconcile is not None:
                    existing = reconcile()
                    if existing is not None:
                        return existing
                continue
            if not err.retryable:
                raise err
            spec = self._retry_for(err.category.value)
            if attempt + 1 >= spec.max_attempts:
                raise err
            delay = self._delay(attempt, err, spec)
            if delay is None:
                raise err
            logger.warning(
                "GitLab %s failed (%s); retry %d/%d in %.1fs",
                operation,
                err.category.value,
                attempt + 1,
                spec.max_attempts - 1,
                delay,
            )
            self._sleep(delay)
            if reconcile is not None and err.category is not FailureCategory.RATE_LIMITED:
                existing = reconcile()
                if existing is not None:
                    return existing
            attempt += 1

    # ----- read operations --------------------------------------------------------------

    def get_current_user(self) -> ApiUser:
        def fn() -> ApiUser:
            self._gl.auth()
            user: Any = self._gl.user
            return ApiUser(
                id=int(user.id), username=str(user.username), name=getattr(user, "name", None)
            )

        return self._call("get_current_user", fn)

    def get_project(self, project: str | int) -> ProjectInfo:
        def fn() -> ProjectInfo:
            attrs: dict[str, Any] = self._gl.projects.get(project).attributes
            permissions = attrs.get("permissions") or {}
            levels = [
                level
                for level in (
                    _int_or_none((permissions.get("project_access") or {}).get("access_level")),
                    _int_or_none((permissions.get("group_access") or {}).get("access_level")),
                )
                if level is not None
            ]
            return ProjectInfo(
                id=int(attrs["id"]),
                path_with_namespace=str(attrs.get("path_with_namespace", "")),
                name=str(attrs.get("name", "")),
                description=attrs.get("description"),
                default_branch=attrs.get("default_branch"),
                http_url_to_repo=str(attrs.get("http_url_to_repo", "")),
                web_url=str(attrs.get("web_url", "")),
                visibility=attrs.get("visibility"),
                last_activity_at=_parse_dt(attrs.get("last_activity_at")),
                permission_level=max(levels) if levels else None,
            )

        return self._call("get_project", fn)

    def get_branch(self, project_id: int, branch: str) -> BranchApiInfo:
        def fn() -> BranchApiInfo:
            project = self._gl.projects.get(project_id, lazy=True)
            attrs: dict[str, Any] = project.branches.get(branch).attributes
            commit = attrs.get("commit") or {}
            return BranchApiInfo(
                name=str(attrs.get("name", branch)),
                protected=bool(attrs.get("protected", False)),
                commit_sha=commit.get("id"),
            )

        return self._call("get_branch", fn)

    def list_protected_branches(self, project_id: int) -> list[str]:
        def fn() -> list[str]:
            project = self._gl.projects.get(project_id, lazy=True)
            return [str(b.name) for b in project.protectedbranches.list(get_all=True)]

        return self._call("list_protected_branches", fn)

    def get_access_level(self, project_id: int, user_id: int) -> AccessLevel:
        """Effective access level of ``user_id`` (including inherited group access).

        Primary source is the members API (``members/all``), which also lists
        project/group access-token bots as bot members. If that is unavailable
        (403/404) the level in the project payload's ``permissions`` is used.
        """

        def members_fn() -> int | None:
            project = self._gl.projects.get(project_id, lazy=True)
            member: Any = project.members_all.get(user_id)
            return _int_or_none(member.access_level)

        try:
            level = self._call("get_project_member", members_fn)
        except (PermissionDeniedError, RepositoryNotFoundError):
            level = None
        if level is not None:
            return AccessLevel(level=level, source="members_api")
        fallback = self.get_project(project_id).permission_level
        if fallback is not None:
            return AccessLevel(level=fallback, source="project_permissions")
        return AccessLevel(level=0, source="unknown")

    def get_token_scopes(self) -> list[str] | None:
        """Scopes of this credential (``GET /personal_access_tokens/self``); ``None`` if
        the endpoint is unsupported by this GitLab version."""

        def fn() -> list[str] | None:
            data: Any = self._gl.http_get("/personal_access_tokens/self")
            scopes = data.get("scopes") if isinstance(data, dict) else None
            return [str(s) for s in scopes] if isinstance(scopes, list) else None

        try:
            return self._call("get_token_scopes", fn)
        except RepositoryNotFoundError:
            return None

    # ----- MR operations ----------------------------------------------------------------

    def find_open_mrs(
        self, project_id: int, source_branch: str, target_branch: str | None = None
    ) -> list[MrApiInfo]:
        """Open MRs from ``source_branch`` (to ``target_branch`` when given, else to any)."""

        def fn() -> list[MrApiInfo]:
            project = self._gl.projects.get(project_id, lazy=True)
            filters: dict[str, Any] = {"source_branch": source_branch, "state": "opened"}
            if target_branch is not None:
                filters["target_branch"] = target_branch
            found = project.mergerequests.list(get_all=True, **filters)
            return [_mr_from_attrs(mr.attributes) for mr in found]

        return self._call("find_open_mrs", fn)

    def compare_branches(self, project_id: int, base: str, head: str) -> BranchComparison:
        def fn() -> BranchComparison:
            project = self._gl.projects.get(project_id, lazy=True)
            result = project.repository_compare(base, head)
            commits = result.get("commits") if isinstance(result, dict) else None
            return BranchComparison(commits_ahead=len(commits or []))

        return self._call("compare_branches", fn)

    def compare_diff(self, project_id: int, base: str, head: str) -> CompareDiffResult:
        """The diff from the merge base of ``base`` and ``head`` to ``head`` (read-only).

        Two small API calls instead of a clone: the merge base, then a compare from it, so the
        files are exactly what ``git diff base...head`` lists.
        """

        def fn() -> CompareDiffResult:
            project = self._gl.projects.get(project_id, lazy=True)
            merge_base = project.repository_merge_base([base, head])
            base_sha = str(merge_base.get("id") or "") if isinstance(merge_base, dict) else ""
            result = project.repository_compare(base_sha or base, head)
            result = result if isinstance(result, dict) else {}
            commit = result.get("commit") if isinstance(result.get("commit"), dict) else {}
            diffs = tuple(
                CompareFileDiff(
                    old_path=str(d.get("old_path") or d.get("new_path") or ""),
                    new_path=str(d.get("new_path") or d.get("old_path") or ""),
                    diff=str(d.get("diff") or ""),
                    new_file=bool(d.get("new_file")),
                    deleted_file=bool(d.get("deleted_file")),
                    renamed_file=bool(d.get("renamed_file")),
                    too_large=bool(d.get("too_large") or d.get("collapsed")),
                )
                for d in (result.get("diffs") or [])
                if isinstance(d, dict)
            )
            return CompareDiffResult(
                base_sha=base_sha, head_sha=str((commit or {}).get("id") or head), diffs=diffs
            )

        return self._call("compare_diff", fn)

    def read_file(self, project_id: int, path: str, ref: str) -> bytes:
        """A file's raw content at ``ref`` (read-only)."""

        def fn() -> bytes:
            project = self._gl.projects.get(project_id, lazy=True)
            data = project.files.raw(file_path=path, ref=ref)
            return data if isinstance(data, bytes) else str(data).encode("utf-8")

        return self._call("read_file", fn)

    def latest_pipeline(self, project_id: int, ref: str) -> PipelineApiInfo | None:
        """The newest pipeline GitLab ran for ``ref`` with its jobs, or ``None`` when there is none.

        A pipeline that failed before creating any job (a bad ``.gitlab-ci.yml``, no runner, a
        rule that matches nothing) has an empty ``jobs``: that is a result, not an error.
        """

        def fn() -> PipelineApiInfo | None:
            project = self._gl.projects.get(project_id, lazy=True)
            found = project.pipelines.list(
                ref=ref, order_by="id", sort="desc", per_page=1, get_all=False
            )
            if not found:
                return None
            attrs: dict[str, Any] = found[0].attributes
            pipeline_id = int(attrs["id"])
            raw_jobs = project.pipelines.get(pipeline_id, lazy=True).jobs.list(
                per_page=50, get_all=False
            )
            jobs = tuple(
                PipelineJobApiInfo(
                    name=str(j.attributes.get("name", "")),
                    stage=str(j.attributes.get("stage", "")),
                    status=str(j.attributes.get("status", "")),
                )
                for j in raw_jobs
            )
            return PipelineApiInfo(
                pipeline_id=pipeline_id,
                status=str(attrs.get("status", "")),
                sha=attrs.get("sha"),
                source=attrs.get("source"),
                web_url=attrs.get("web_url"),
                jobs=jobs,
            )

        return self._call("latest_pipeline", fn)

    def create_mr(
        self,
        project_id: int,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
    ) -> MrApiInfo:
        def fn() -> MrApiInfo:
            project = self._gl.projects.get(project_id, lazy=True)
            created = project.mergerequests.create(
                {
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                    "title": title,
                    "description": description,
                    "remove_source_branch": True,
                }
            )
            return _mr_from_attrs(created.attributes)

        def reconcile() -> MrApiInfo | None:
            try:
                existing = self.find_open_mrs(project_id, source_branch, target_branch)
            except GitLabIntegrationError:
                return None
            return existing[0] if existing else None

        return self._call("create_mr", fn, reconcile=reconcile)

    def get_mr(self, project_id: int, iid: int) -> MrApiInfo:
        def fn() -> MrApiInfo:
            project = self._gl.projects.get(project_id, lazy=True)
            return _mr_from_attrs(project.mergerequests.get(iid).attributes)

        return self._call("get_mr", fn)

    #: Upper bound on what one sync reads (a runaway MR must not make a sync unbounded).
    MAX_DISCUSSIONS = 200
    MAX_COMMITS = 100

    def list_mr_discussions(self, project_id: int, iid: int) -> list[MrDiscussion]:
        """The MR's discussions with their notes (read-only), at most ``MAX_DISCUSSIONS``."""

        def fn() -> list[MrDiscussion]:
            project = self._gl.projects.get(project_id, lazy=True)
            mr = project.mergerequests.get(iid, lazy=True)
            found = mr.discussions.list(per_page=100, get_all=False, page=1)
            out: list[MrDiscussion] = []
            page = 1
            while found and len(out) < self.MAX_DISCUSSIONS:
                for d in found:
                    notes = d.attributes.get("notes") or []
                    out.append(
                        MrDiscussion(
                            discussion_id=str(d.attributes["id"]),
                            notes=tuple(_note_from_attrs(n) for n in notes if "id" in n),
                        )
                    )
                if len(found) < 100:
                    break
                page += 1
                found = mr.discussions.list(per_page=100, get_all=False, page=page)
            return out[: self.MAX_DISCUSSIONS]

        return self._call("list_mr_discussions", fn)

    def list_commits_since(
        self, project_id: int, base_sha: str, head: str
    ) -> list[BranchCommitInfo]:
        """Commits reachable from ``head`` but not from ``base_sha`` (read-only compare)."""

        def fn() -> list[BranchCommitInfo]:
            project = self._gl.projects.get(project_id, lazy=True)
            result = project.repository_compare(base_sha, head)
            raw = result.get("commits") if isinstance(result, dict) else None
            return [
                BranchCommitInfo(
                    sha=str(c.get("id") or ""),
                    parent_ids=tuple(str(x) for x in (c.get("parent_ids") or [])),
                    author_name=str(c.get("author_name") or ""),
                    title=str(c.get("title") or "")[:200],
                )
                for c in (raw or [])[: self.MAX_COMMITS]
                if isinstance(c, dict)
            ]

        return self._call("list_commits_since", fn)

    def reply_to_mr_discussion(
        self, project_id: int, iid: int, discussion_id: str, body: str
    ) -> int:
        """Add a note to an existing discussion; returns the note id. Never resolves the thread."""

        def fn() -> int:
            project = self._gl.projects.get(project_id, lazy=True)
            discussion = project.mergerequests.get(iid, lazy=True).discussions.get(
                discussion_id, lazy=True
            )
            note = discussion.notes.create({"body": body})
            return int(note.attributes["id"])

        return self._call("reply_to_mr_discussion", fn)

    def remove_mr_label(self, project_id: int, iid: int, label: str) -> None:
        """Take one label off the MR (the revise trigger label is consumed this way)."""

        def fn() -> None:
            project = self._gl.projects.get(project_id, lazy=True)
            project.mergerequests.update(iid, {"remove_labels": label})

        self._call("remove_mr_label", fn)
