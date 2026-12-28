"""``GitLabService``: the only public entry point to GitLab for the rest of the system.

Agents and the sandbox receive a workspace path and typed results - never a
token. Every public method returns a typed model and raises only
``GitLabIntegrationError`` subclasses.

Deliberately absent (see also ``api_client``): merge, approve, delete-branch,
force-push, protected-branch-edit and CI-variable operations.
"""

from __future__ import annotations

import re
import stat
import unicodedata
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any, Literal
from urllib.parse import urlsplit

from gtaf_factory.integrations.gitlab.api_client import (
    AccessLevel,
    BranchCommitInfo,
    GitLabApi,
    GitLabApiClient,
    GitLabClients,
    MrApiInfo,
    MrDiscussion,
    PipelineApiInfo,
    ProjectInfo,
)
from gtaf_factory.integrations.gitlab.audit import (
    AuditEvent,
    AuditSink,
    GitLabAuditEventType,
    LoggingAuditSink,
)
from gtaf_factory.integrations.gitlab.branch_policy import (
    assert_branch_is_writable,
    build_branch_name,
    is_protected,
    validate_branch_name,
    validate_ref_name,
    validate_story_id,
)
from gtaf_factory.integrations.gitlab.compare_diff import diff_from_compare
from gtaf_factory.integrations.gitlab.config import GitLabSettings, is_loopback_host
from gtaf_factory.integrations.gitlab.errors import (
    BranchAlreadyExistsError,
    ConfigurationError,
    GitCommandFailedError,
    GitConflictError,
    GitLabIntegrationError,
    InvalidInputError,
    NoChangesError,
    PermissionDeniedError,
    PolicyViolationError,
    RepositoryNotFoundError,
)
from gtaf_factory.integrations.gitlab.git_runner import LOCAL_COPY_REF_RE, GitResult, GitRunner
from gtaf_factory.integrations.gitlab.models import (
    AuthenticatedIdentity,
    BranchInfo,
    BranchReadiness,
    CheckoutResult,
    CloneResult,
    CommitInfo,
    CommitSummary,
    CredentialIdentity,
    DiffResult,
    DiffStatus,
    FileDiff,
    MergeRequestInfo,
    PushResult,
    RepositoryMetadata,
    RepositoryVerification,
    TokenScopes,
    WorkingTreeChanges,
)
from gtaf_factory.integrations.gitlab.redaction import default_redactor, get_logger
from gtaf_factory.integrations.gitlab.workspace import ID_RE, Workspace, validate_workflow_id
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation
from gtaf_factory.policy_engine.paths import find_forbidden_changes

logger = get_logger(__name__)

# Forbidden file-name patterns and the file-size limit come from the policy engine.
FORBIDDEN_DIRECTORY_NAMES: tuple[str, ...] = (".git",)

DEVELOPER_ACCESS = 30
ELEVATED_ACCESS = 40
MAX_SUMMARY_LENGTH = 72
MAX_DESCRIPTION_PREVIEW = 500
MAX_MR_TITLE_LENGTH = 255
MAX_MR_DESCRIPTION_LENGTH = 1_000_000
_MIN_USEFUL_PATCH_BYTES = 256
_LISTING_OUTPUT_BYTES = 16 * 1024 * 1024
_TRAILER_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")
_TRAILER_LINE_RE = re.compile(r"^(Workflow-ID|Story-ID|Engineering-Run):[ \t]*(\S.*?)[ \t]*$", re.M)
_DRAFT_PREFIX_RE = re.compile(r"^\s*(?:draft\s*:\s*)+", re.I)
_SHA_RE = re.compile(r"[0-9a-f]{40,64}")
_DISCUSSION_ID_RE = re.compile(r"[0-9a-f]{8,64}")
MAX_MR_REPLY_LENGTH = 4000


@dataclass(frozen=True)
class BranchHistory:
    """Commits on a branch after a known commit, and whether the branch still builds on it."""

    commits: tuple[BranchCommitInfo, ...]
    #: False: the known commit is not an ancestor (a force-push or rebase rewrote the branch).
    descends_from_base: bool


# What a clone made by this service leaves in ``.git/config``. A local copy lives on disk between
# workflows, so before git runs in it again its config must hold nothing else: no
# ``core.sshCommand``, ``credential.helper``, ``filter.*``, ``include.path``, ``url.*.insteadOf``
# and the like.
_LOCAL_CONFIG_KEYS = frozenset(
    {
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "core.ignorecase",
        "core.symlinks",
        "core.precomposeunicode",
        "core.longpaths",
        "remote.origin.url",
        "remote.origin.fetch",
        "user.name",
        "user.email",
    }
)
_LOCAL_CONFIG_BRANCH_RE = re.compile(r"branch\.[^\s=]+\.(?:remote|merge)")

_STATUS_MAP = {
    "A": DiffStatus.ADDED,
    "M": DiffStatus.MODIFIED,
    "T": DiffStatus.MODIFIED,
    "D": DiffStatus.DELETED,
    "R": DiffStatus.RENAMED,
    "C": DiffStatus.ADDED,
}


# ----- pure helpers (module level so they can be unit-tested directly) -------------------


def _positive_int(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InvalidInputError("merge request iid must be a positive integer")
    return value


def sanitize_commit_summary(summary: str) -> str:
    """Single line, no control/format characters, at most 72 characters."""
    pieces: list[str] = []
    for ch in summary:
        category = unicodedata.category(ch)
        if category == "Cf":
            continue
        pieces.append(" " if category in {"Cc", "Zl", "Zp"} else ch)
    cleaned = " ".join("".join(pieces).split())[:MAX_SUMMARY_LENGTH].rstrip()
    if not cleaned:
        raise InvalidInputError("commit message summary is empty after sanitising")
    return cleaned


def build_commit_message(
    story_id: str, summary: str, workflow_id: str, engineering_run_id: str | None
) -> tuple[str, str]:
    """Return ``(subject, trailers)``; they are joined by a blank line in the commit."""
    subject = f"{story_id}: {sanitize_commit_summary(summary)}"
    trailers = [f"Workflow-ID: {workflow_id}", f"Story-ID: {story_id}"]
    if engineering_run_id is not None:
        trailers.append(f"Engineering-Run: {engineering_run_id}")
    return subject, "\n".join(trailers)


def parse_status_porcelain_z(output: str) -> list[str]:
    """Paths from ``git status --porcelain=v1 -z`` (renames yield new and old path)."""
    entries = output.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths.append(path)
        if "R" in code or "C" in code:
            if i < len(entries) and entries[i]:
                paths.append(entries[i])
            i += 1
    return paths


def parse_status_entries(output: str) -> tuple[list[str], list[str]]:
    """``(tracked changes, untracked)`` paths from ``git status --porcelain=v1 -z``."""
    entries = output.split("\0")
    modified: list[str] = []
    untracked: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code == "??":
            untracked.append(path)
            continue
        if code == "!!":
            continue
        modified.append(path)
        if "R" in code or "C" in code:
            if i < len(entries) and entries[i]:
                modified.append(entries[i])
            i += 1
    return modified, untracked


def find_forbidden_paths(
    paths: Collection[str],
    repo_root: Any,
    *,
    max_file_bytes: int,
    patterns: Collection[str],
    directories: Collection[str] = FORBIDDEN_DIRECTORY_NAMES,
    path_patterns: Collection[str] = (),
) -> list[str]:
    """Return human-readable reasons for every path the commit guard refuses.

    ``path_patterns`` are the policy's forbidden-change paths (CI configuration and the
    like, see ``gtaf_factory.policy_engine.paths``)."""
    problems: list[str] = []
    for path in paths:
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        if not parts:
            continue
        folded_dirs = {d.casefold() for d in directories}
        if any(part.casefold() in folded_dirs for part in parts):
            problems.append(f"{path}: git internals / nested repository")
            continue
        forbidden_change = find_forbidden_changes(
            [path], file_patterns=(), path_patterns=path_patterns
        )
        if forbidden_change:
            problems.extend(forbidden_change)
            continue
        name = parts[-1].casefold()
        if any(fnmatchcase(name, pattern.casefold()) for pattern in patterns):
            problems.append(f"{path}: matches a forbidden file pattern")
            continue
        try:
            info = (repo_root / path).lstat()
        except OSError:
            continue  # deleted file: nothing to size-check
        if stat.S_ISDIR(info.st_mode):
            problems.append(f"{path}: directory entry (nested repository?)")
        elif stat.S_ISREG(info.st_mode) and info.st_size > max_file_bytes:
            problems.append(f"{path}: {info.st_size} bytes exceeds limit of {max_file_bytes}")
    return problems


def normalise_mr_title(title: str) -> str:
    """Ensure exactly one leading ``Draft: `` prefix."""
    rest = _DRAFT_PREFIX_RE.sub("", " ".join(title.split())).strip()
    if not rest:
        raise InvalidInputError("merge request title is empty")
    full = f"Draft: {rest}"
    if len(full) > MAX_MR_TITLE_LENGTH:
        raise InvalidInputError(
            f"merge request title exceeds {MAX_MR_TITLE_LENGTH} characters",
            details={"length": len(full)},
        )
    return full


def parse_trailers(body: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in _TRAILER_LINE_RE.finditer(body)}


# ----- the service -----------------------------------------------------------------------


class GitLabService:
    def __init__(
        self,
        settings: GitLabSettings,
        *,
        policy: PolicyEngine,
        audit_sink: AuditSink | None = None,
        clients: GitLabClients | None = None,
        git_runner: GitRunner | None = None,
    ) -> None:
        if not isinstance(policy, PolicyEngine):
            raise ConfigurationError("GitLabService requires a PolicyEngine")
        self._settings = settings
        self._policy = policy
        self._target = settings.require_target_project()
        self._audit: AuditSink = audit_sink or LoggingAuditSink()

        for token in (
            settings.gitlab_read_token,
            settings.gitlab_write_token,
            settings.gitlab_mr_token,
        ):
            default_redactor.register(token)

        if clients is None:
            settings.require_tokens()
            common: dict[str, Any] = {
                "url": settings.gitlab_url,
                "timeout_seconds": policy.timeout_for("gitlab_api"),
                "retry_for": policy.retry_for,
            }
            clients = GitLabClients(
                read=GitLabApiClient(token=settings.gitlab_read_token, role="read", **common),
                write=GitLabApiClient(token=settings.gitlab_write_token, role="write", **common),
                mr=GitLabApiClient(token=settings.gitlab_mr_token, role="mr", **common),
            )
        self._clients = clients
        self._git = git_runner or GitRunner(timeout_seconds=policy.timeout_for("git_command"))
        self._verification: RepositoryVerification | None = None
        self._project: ProjectInfo | None = None

    # ----- plumbing ---------------------------------------------------------------------

    def _emit(self, workflow_id: str, event_type: GitLabAuditEventType, **metadata: Any) -> None:
        try:
            self._audit.emit(
                AuditEvent(workflow_id=workflow_id, event_type=event_type.value, metadata=metadata)
            )
        except Exception:
            # An audit-sink failure must not change the outcome of the operation.
            logger.exception("Audit sink failed for %s", event_type.value)

    @contextmanager
    def _operation(self, operation: str, workflow_id: str) -> Iterator[None]:
        """Validate the workflow id, audit failures, and normalise exception types."""
        try:
            validate_workflow_id(workflow_id)
            yield
        except GitLabIntegrationError as err:
            self._audit_failure(operation, workflow_id, err)
            raise
        except Exception as exc:
            wrapped = GitCommandFailedError(
                f"Unexpected {type(exc).__name__} during {operation}",
                details={"operation": operation, "cause": type(exc).__name__},
            )
            self._audit_failure(operation, workflow_id, wrapped)
            # ``from None``: the original exception text is not guaranteed redacted.
            raise wrapped from None

    def _audit_failure(self, operation: str, workflow_id: str, err: GitLabIntegrationError) -> None:
        if isinstance(err, PolicyViolationError):
            self._emit(
                workflow_id,
                GitLabAuditEventType.POLICY_VIOLATION,
                operation=operation,
                message=err.message,
                details=err.details,
            )
        self._emit(
            workflow_id,
            GitLabAuditEventType.FAILURE,
            operation=operation,
            category=err.category.value,
            retryable=err.retryable,
            message=err.message,
        )

    def _credential(self, role: Literal["read", "write"]) -> Any:
        token = (
            self._settings.gitlab_read_token
            if role == "read"
            else self._settings.gitlab_write_token
        )
        return token if token.get_secret_value() else None

    def _run(
        self,
        workspace: Workspace,
        args: list[str],
        *,
        credential: Literal["read", "write"] | None = None,
        check: bool = True,
        max_output_bytes: int | None = None,
    ) -> GitResult:
        return self._git.run(
            args,
            cwd=workspace.repo_path,
            scratch_dir=workspace.private_dir,
            credential=self._credential(credential) if credential else None,
            check=check,
            max_output_bytes=max_output_bytes,
        )

    def _require_repo(self, workspace: Workspace) -> None:
        if not (workspace.repo_path / ".git").exists():
            raise InvalidInputError(
                "repository has not been cloned into this workspace",
                details={"workflow_id": workspace.workflow_id},
            )

    def _rev_parse(self, workspace: Workspace, ref: str) -> str:
        sha = self._run(workspace, ["rev-parse", "--verify", ref]).stdout.strip()
        if not _SHA_RE.fullmatch(sha):
            raise GitCommandFailedError("unexpected rev-parse output", details={"ref": ref})
        return sha

    def _current_branch(self, workspace: Workspace) -> str:
        branch = self._run(workspace, ["branch", "--show-current"]).stdout.strip()
        if not branch:
            raise PolicyViolationError("HEAD is detached; not on a feature branch")
        return branch

    def _validate_clone_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme == "file" and self._git.allow_local_transport:
            return
        host = (parts.hostname or "").lower()
        if (
            parts.scheme not in {"https", "http"}
            or parts.username
            or parts.password
            or (parts.scheme == "http" and not is_loopback_host(host))
        ):
            raise PolicyViolationError(
                "repository clone URL must be a plain https URL without credentials"
            )
        # The token is sent to whatever host the URL names: pin it to the configured host.
        if host != self._settings.gitlab_host.lower():
            raise PolicyViolationError(
                "repository clone URL host does not match GITLAB_URL",
                details={"url_host": host, "configured_host": self._settings.gitlab_host},
            )

    def _verified(self, workflow_id: str) -> RepositoryVerification:
        return self._verify(workflow_id, force_refresh=False)

    def _guard_branch(
        self, name: str, verification: RepositoryVerification, workflow_id: str
    ) -> None:
        assert_branch_is_writable(
            name,
            self._policy,
            base_branch=verification.base_branch,
            extra_protected=verification.protected_branches,
            workflow_id=workflow_id,
        )

    def _check_action(self, action: str, workflow_id: str) -> None:
        """Defence in depth: every operation is an action the policy must allow."""
        try:
            self._policy.check_action(action, component="gitlab_module", workflow_id=workflow_id)
        except EnginePolicyViolation as exc:
            raise PolicyViolationError(
                exc.message, details={**exc.details, "rule_id": exc.rule_id}
            ) from None

    def _base_ref(self, verification: RepositoryVerification) -> str:
        return (
            f"refs/remotes/origin/{validate_ref_name(verification.base_branch, what='base branch')}"
        )

    # ----- access and read side --------------------------------------------------------

    def authenticate(self, workflow_id: str) -> AuthenticatedIdentity:
        """``GET /user`` with each credential. Never returns a token."""
        with self._operation("authenticate", workflow_id):
            identities: dict[str, CredentialIdentity] = {}
            for role, client in (
                ("read", self._clients.read),
                ("write", self._clients.write),
                ("mr", self._clients.mr),
            ):
                user = client.get_current_user()
                identities[role] = CredentialIdentity(
                    role=role, user_id=user.id, username=user.username, name=user.name
                )
            return AuthenticatedIdentity(**identities)

    def verify_repository(
        self, workflow_id: str, *, force_refresh: bool = False
    ) -> RepositoryVerification:
        with self._operation("verify_repository", workflow_id):
            self._check_action("verify_repository", workflow_id)
            return self._verify(workflow_id, force_refresh=force_refresh)

    def _verify(self, workflow_id: str, *, force_refresh: bool) -> RepositoryVerification:
        if self._verification is not None and not force_refresh:
            return self._verification

        read = self._clients.read
        project = read.get_project(self._target)
        self._validate_clone_url(project.http_url_to_repo)

        base = self._settings.base_branch_override or project.default_branch
        if not base:
            raise RepositoryNotFoundError(
                "project has no default branch and GITLAB_BASE_BRANCH is not set"
            )
        validate_ref_name(base, what="base branch")
        try:
            branch = read.get_branch(project.id, base)
        except RepositoryNotFoundError as exc:
            raise RepositoryNotFoundError(
                f"base branch '{base}' does not exist in the repository", details=exc.details
            ) from None

        levels = {
            "write": self._check_access("write", self._clients.write, project),
            "mr": self._check_access("mr", self._clients.mr, project),
        }

        try:
            reported = read.list_protected_branches(project.id)
            source = "protected_branches_api"
            base_protected = is_protected(base, reported)
        except PermissionDeniedError:
            # Listing protected branches needs Maintainer; fall back to the
            # single-branch API's ``protected`` flag for the base branch only.
            source = "branch_api"
            base_protected = branch.protected
            reported = [base] if branch.protected else []
        if not base_protected:
            raise PolicyViolationError(
                f"base branch '{base}' is not protected; refusing to operate against an "
                "unprotected base branch",
                details={"base_branch": base, "checked_via": source},
            )

        effective = sorted(
            {
                *reported,
                base,
                *([project.default_branch] if project.default_branch else []),
                *self._policy.effective_protected_branches,
                *self._policy.protected_globs,
            }
        )
        verification = RepositoryVerification(
            project_id=project.id,
            path_with_namespace=project.path_with_namespace,
            default_branch=project.default_branch,
            base_branch=base,
            base_branch_protected=True,
            protection_source=source,
            gitlab_protected_branches=sorted(reported),
            protected_branches=effective,
            write_access_level=levels["write"].level,
            mr_access_level=levels["mr"].level,
            elevated_access_allowed=self._settings.gitlab_allow_elevated_access,
            verified_at=datetime.now(UTC),
        )
        self._verification = verification
        self._project = project
        self._emit(
            workflow_id,
            GitLabAuditEventType.REPOSITORY_VERIFIED,
            project_id=project.id,
            project=project.path_with_namespace,
            base_branch=base,
            protection_source=source,
            write_access_level=levels["write"].level,
            mr_access_level=levels["mr"].level,
        )
        return verification

    def _check_access(self, role: str, client: GitLabApi, project: ProjectInfo) -> AccessLevel:
        user = client.get_current_user()
        access = client.get_access_level(project.id, user.id)
        details = {"credential": role, "access_level": access.level, "source": access.source}
        if access.level < DEVELOPER_ACCESS:
            raise PermissionDeniedError(
                f"the {role} credential has access level {access.level}; "
                "Developer (30) is required",
                details=details,
            )
        if access.level >= ELEVATED_ACCESS:
            if not self._settings.gitlab_allow_elevated_access:
                raise PolicyViolationError(
                    f"the {role} credential has access level {access.level} (Maintainer/Owner); "
                    "only Developer (30) is permitted",
                    details=details,
                )
            logger.warning(
                "ELEVATED ACCESS: the %s credential has access level %d (> Developer). "
                "GITLAB_ALLOW_ELEVATED_ACCESS is enabled; use only in development.",
                role,
                access.level,
            )
        return access

    def get_repository_metadata(self, workflow_id: str) -> RepositoryMetadata:
        with self._operation("get_repository_metadata", workflow_id):
            verification = self._verified(workflow_id)
            project = self._project
            assert project is not None
            description = project.description
            if description and len(description) > MAX_DESCRIPTION_PREVIEW:
                description = description[: MAX_DESCRIPTION_PREVIEW - 1] + "…"
            return RepositoryMetadata(
                project_id=project.id,
                path_with_namespace=project.path_with_namespace,
                name=project.name,
                description=description,
                default_branch=verification.default_branch,
                base_branch=verification.base_branch,
                clone_url=project.http_url_to_repo,
                web_url=project.web_url,
                visibility=project.visibility,
                last_activity_at=project.last_activity_at,
            )

    def clone_repository(self, workspace: Workspace, *, depth: int | None = None) -> CloneResult:
        workflow_id = workspace.workflow_id
        with self._operation("clone_repository", workflow_id):
            self._check_action("clone_repository", workflow_id)
            verification = self._verified(workflow_id)
            project = self._project
            assert project is not None
            if workspace.repo_path.exists():
                raise InvalidInputError("workspace already contains a repository clone")
            effective_depth = depth if depth is not None else self._settings.gitlab_clone_depth
            if effective_depth is not None and effective_depth < 1:
                raise InvalidInputError("clone depth must be positive")

            args = ["clone", "--single-branch", "--branch", verification.base_branch]
            if effective_depth is not None:
                args += ["--depth", str(effective_depth)]
            args += [project.http_url_to_repo, str(workspace.repo_path)]
            self._git.run(
                args,
                cwd=workspace.path,
                scratch_dir=workspace.private_dir,
                credential=self._credential("read"),
            )
            self._configure_identity(workspace)
            self._assert_clean_git_config(workspace)
            sha = self._rev_parse(workspace, "HEAD")
            return CloneResult(
                repo_path=workspace.repo_path,
                base_branch=verification.base_branch,
                base_commit_sha=sha,
                depth=effective_depth,
            )

    def _configure_identity(self, workspace: Workspace) -> None:
        self._run(workspace, ["config", "--local", "user.name", self._settings.gitlab_bot_name])
        self._run(workspace, ["config", "--local", "user.email", self._settings.gitlab_bot_email])

    @staticmethod
    def _assert_clean_git_config(workspace: Workspace) -> None:
        text = (workspace.repo_path / ".git" / "config").read_text(
            encoding="utf-8", errors="replace"
        )
        if default_redactor.redact(text) != text:
            raise PolicyViolationError(".git/config contains credential material after clone")

    def checkout_base_branch(self, workspace: Workspace) -> CheckoutResult:
        workflow_id = workspace.workflow_id
        with self._operation("checkout_base_branch", workflow_id):
            verification = self._verified(workflow_id)
            self._require_repo(workspace)
            base = verification.base_branch
            validate_ref_name(base, what="base branch")
            self._run(workspace, ["checkout", base, "--"])
            head = self._rev_parse(workspace, "HEAD")
            remote = self._rev_parse(workspace, self._base_ref(verification))
            if head != remote:
                raise GitConflictError(
                    f"local '{base}' does not match origin/{base}",
                    details={"head": head, "origin": remote},
                )
            return CheckoutResult(branch=base, head_sha=head)

    def create_feature_branch(
        self,
        workspace: Workspace,
        story_id: str,
        title: str,
        if_exists: Literal["fail", "reuse"] = "fail",
        *,
        branch_name: str | None = None,
    ) -> BranchInfo:
        """Create or check out the feature branch. ``branch_name`` is the name the run recorded,
        when it is not the usual one built from the story; it passes the same policy checks."""
        workflow_id = workspace.workflow_id
        with self._operation("create_feature_branch", workflow_id):
            self._check_action("create_feature_branch", workflow_id)
            if if_exists not in ("fail", "reuse"):
                raise InvalidInputError("if_exists must be 'fail' or 'reuse'")
            verification = self._verified(workflow_id)
            self._require_repo(workspace)
            name = (
                validate_branch_name(branch_name, self._policy, workflow_id=workflow_id)
                if branch_name
                else build_branch_name(story_id, title, self._policy, workflow_id=workflow_id)
            )
            self._guard_branch(name, verification, workflow_id)
            base_sha = self._rev_parse(workspace, self._base_ref(verification))

            listing = self._run(
                workspace,
                ["ls-remote", "--heads", "origin", f"refs/heads/{name}"],
                credential="read",
            ).stdout
            exists_remote = any(
                line.split("\t")[-1].strip() == f"refs/heads/{name}"
                for line in listing.splitlines()
            )
            exists_local = (
                self._run(
                    workspace,
                    ["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                    check=False,
                ).returncode
                == 0
            )

            if exists_remote or exists_local:
                if if_exists == "fail":
                    raise BranchAlreadyExistsError(
                        f"branch '{name}' already exists",
                        details={"branch": name, "remote": exists_remote, "local": exists_local},
                    )
                if exists_remote:
                    refspec = f"refs/heads/{name}:refs/remotes/origin/{name}"
                    # A single-branch clone only fetches the base branch; widen the
                    # fetch refspec for this one branch so it can be tracked.
                    configured = self._run(
                        workspace,
                        ["config", "--local", "--get-all", "remote.origin.fetch"],
                        check=False,
                    ).stdout.splitlines()
                    if f"+{refspec}" not in configured:
                        self._run(
                            workspace,
                            ["config", "--local", "--add", "remote.origin.fetch", f"+{refspec}"],
                        )
                    self._run(workspace, ["fetch", "origin", refspec], credential="read")
                if exists_local:
                    self._run(workspace, ["checkout", name, "--"])
                else:
                    self._run(workspace, ["checkout", "--track", "-b", name, f"origin/{name}"])
                reused = True
            else:
                self._run(workspace, ["checkout", "--no-track", "-b", name, base_sha])
                reused = False

            head = self._rev_parse(workspace, "HEAD")
            self._emit(
                workflow_id,
                GitLabAuditEventType.BRANCH_REUSED
                if reused
                else GitLabAuditEventType.BRANCH_CREATED,
                branch=name,
                story_id=story_id,
                base_branch=verification.base_branch,
                base_sha=base_sha,
                head_sha=head,
            )
            return BranchInfo(
                name=name,
                base_branch=verification.base_branch,
                base_sha=base_sha,
                head_sha=head,
                reused=reused,
                existed_remotely=exists_remote,
            )

    # ----- local copies (persistent clones; read token and local refs only) ----------------------

    def _require_local_copy(self, workspace: Workspace) -> None:
        """The folder is a plain clone: ``.git`` is a real directory (no symlink, junction or
        ``gitdir:`` pointer), it has no alternate object store, and ``.git/config`` holds only what
        this service wrote and still points at the project's URL. A person can edit the folder
        between workflows; none of that may redirect a fetch or run a command."""
        repo = workspace.repo_path
        git_dir = repo / ".git"
        for path in (repo, git_dir):
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                raise PolicyViolationError("local copy contains a link where a folder belongs")
        if not git_dir.is_dir():
            raise InvalidInputError(
                "the local copy has no repository", details={"workflow_id": workspace.workflow_id}
            )
        if (git_dir / "objects" / "info" / "alternates").exists():
            raise PolicyViolationError("local copy uses an alternate object store")
        project = self._project
        assert project is not None
        listing = self._run(workspace, ["config", "--local", "--list", "-z"]).stdout
        url = ""
        for entry in listing.split("\0"):
            key, _, value = entry.partition("\n")
            key = key.strip()
            if not key:
                continue
            if key not in _LOCAL_CONFIG_KEYS and not _LOCAL_CONFIG_BRANCH_RE.fullmatch(key):
                raise PolicyViolationError(
                    ".git/config has a setting the factory did not write",
                    details={"key": key[:80]},
                )
            if key == "remote.origin.url":
                url = value
        if url != project.http_url_to_repo:
            raise PolicyViolationError(".git/config no longer points at the project's URL")
        self._assert_clean_git_config(workspace)

    @staticmethod
    def _local_ref(ref: str) -> str:
        if not LOCAL_COPY_REF_RE.fullmatch(ref):
            raise PolicyViolationError("not a local copy ref", details={"ref": ref[:100]})
        return ref

    def refresh_local_copy(self, workspace: Workspace) -> CheckoutResult:
        """Bring a local copy's checked-out commit to the head of the base branch.

        Fetches the base branch with the read credential and checks the fetched commit out
        detached: no local branch is created, nothing is merged, nothing is pushed. A changed
        tracked file makes git refuse the checkout; callers look at ``working_tree_changes``
        first and ask the person.
        """
        workflow_id = workspace.workflow_id
        with self._operation("refresh_local_copy", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            verification = self._verified(workflow_id)
            self._require_local_copy(workspace)
            base = validate_ref_name(verification.base_branch, what="base branch")
            self._run(
                workspace, ["fetch", "--no-tags", "origin", f"refs/heads/{base}"], credential="read"
            )
            sha = self._rev_parse(workspace, "FETCH_HEAD")
            self._run(workspace, ["checkout", "--detach", sha, "--"])
            return CheckoutResult(branch=base, head_sha=self._rev_parse(workspace, "HEAD"))

    def working_tree_changes(self, workspace: Workspace) -> WorkingTreeChanges:
        """Edits a person made in a local copy (read-only)."""
        workflow_id = workspace.workflow_id
        with self._operation("working_tree_changes", workflow_id):
            self._verified(workflow_id)
            self._require_local_copy(workspace)
            status = self._run(
                workspace,
                ["status", "--porcelain=v1", "-z", "--untracked-files=normal"],
                max_output_bytes=_LISTING_OUTPUT_BYTES,
            )
            if status.stdout_truncated:
                raise PolicyViolationError("change set is too large to inspect")
            modified, untracked = parse_status_entries(status.stdout)
            return WorkingTreeChanges(modified=modified, untracked=untracked)

    def fetch_run_commit(
        self, workspace: Workspace, branch: str, ref: str, expected_sha: str
    ) -> str:
        """Fetch a pushed feature branch into a local copy and record its head as ``ref``.

        The head GitLab serves must be exactly ``expected_sha``, the commit the engineering run
        recorded (the rule the CI checkout follows): a branch that moved is refused and nothing is
        recorded. ``ref`` must be inside the ``refs/factory/`` namespace.
        """
        workflow_id = workspace.workflow_id
        with self._operation("fetch_run_commit", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            self._verified(workflow_id)
            self._require_local_copy(workspace)
            name = validate_ref_name(str(branch).removeprefix("refs/heads/"), what="ref")
            self._local_ref(ref)
            if not _SHA_RE.fullmatch(expected_sha):
                raise InvalidInputError("expected_sha is not a commit id")
            self._run(
                workspace, ["fetch", "--no-tags", "origin", f"refs/heads/{name}"], credential="read"
            )
            fetched = self._rev_parse(workspace, "FETCH_HEAD")
            if fetched != expected_sha:
                raise GitConflictError(
                    f"the branch '{name}' is at {fetched[:12]}, not the engineering run's commit "
                    f"{expected_sha[:12]}",
                    details={"branch": name, "fetched": fetched, "expected": expected_sha},
                )
            self._run(workspace, ["update-ref", ref, fetched])
            return fetched

    def set_local_ref(self, workspace: Workspace, ref: str, sha: str) -> None:
        """Point a ``refs/factory/...`` ref of a local copy at a commit it already holds."""
        workflow_id = workspace.workflow_id
        with self._operation("set_local_ref", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            self._require_repo(workspace)
            self._local_ref(ref)
            if not _SHA_RE.fullmatch(sha):
                raise InvalidInputError("not a commit id")
            self._run(workspace, ["rev-parse", "--verify", f"{sha}^{{commit}}"])
            self._run(workspace, ["update-ref", ref, sha])

    def remove_local_ref(self, workspace: Workspace, ref: str) -> None:
        """Remove a ``refs/factory/...`` ref of a local copy (never a branch, never remote)."""
        workflow_id = workspace.workflow_id
        with self._operation("remove_local_ref", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            self._require_repo(workspace)
            self._local_ref(ref)
            self._run(workspace, ["update-ref", "-d", ref])

    def local_ref_sha(self, workspace: Workspace, ref: str) -> str | None:
        """Commit a ``refs/factory/...`` ref points at, or ``None`` when it does not exist."""
        workflow_id = workspace.workflow_id
        with self._operation("local_ref_sha", workflow_id):
            self._require_repo(workspace)
            self._local_ref(ref)
            result = self._run(
                workspace, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False
            )
            sha = result.stdout.strip()
            return sha if result.returncode == 0 and _SHA_RE.fullmatch(sha) else None

    def reset_working_tree(self, workspace: Workspace) -> WorkingTreeChanges:
        """Discard a person's edits to tracked files in a local copy: the working tree and index
        go back to the checked-out commit. Returns what git still reports afterwards (untracked
        files, which the caller removes inside the copy; this never deletes a file itself)."""
        workflow_id = workspace.workflow_id
        with self._operation("reset_working_tree", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            self._verified(workflow_id)
            self._require_local_copy(workspace)
            head = self._rev_parse(workspace, "HEAD")
            self._run(workspace, ["reset", "--hard", head])
            status = self._run(
                workspace,
                ["status", "--porcelain=v1", "-z", "--untracked-files=normal"],
                max_output_bytes=_LISTING_OUTPUT_BYTES,
            )
            modified, untracked = parse_status_entries(status.stdout)
            return WorkingTreeChanges(modified=modified, untracked=untracked)

    def commit_exists(self, workspace: Workspace, sha: str) -> bool:
        workflow_id = workspace.workflow_id
        with self._operation("commit_exists", workflow_id):
            self._require_repo(workspace)
            if not _SHA_RE.fullmatch(sha):
                raise InvalidInputError("not a commit id")
            done = self._run(
                workspace, ["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], check=False
            )
            return done.returncode == 0

    def checkout_detached(self, workspace: Workspace, sha: str) -> str:
        """Check out a commit a local copy already holds, detached; returns the new head."""
        workflow_id = workspace.workflow_id
        with self._operation("checkout_detached", workflow_id):
            self._check_action("update_local_copy", workflow_id)
            self._verified(workflow_id)
            self._require_local_copy(workspace)
            if not _SHA_RE.fullmatch(sha):
                raise InvalidInputError("not a commit id")
            self._run(workspace, ["rev-parse", "--verify", f"{sha}^{{commit}}"])
            self._run(workspace, ["checkout", "--detach", sha, "--"])
            return self._rev_parse(workspace, "HEAD")

    def changed_files_between(self, workspace: Workspace, older: str, newer: str) -> list[FileDiff]:
        """The files that differ between two commits a local copy holds (status, +/-, binary)."""
        workflow_id = workspace.workflow_id
        with self._operation("changed_files_between", workflow_id):
            self._require_repo(workspace)
            for sha in (older, newer):
                if not _SHA_RE.fullmatch(sha):
                    raise InvalidInputError("not a commit id")
            return self._list_changed_files(workspace, older, newer)

    def diff_between(
        self,
        workspace: Workspace,
        older: str,
        newer: str,
        max_bytes: int | None = None,
        paths: Sequence[str] = (),
    ) -> str:
        """The unified diff from commit ``older`` to commit ``newer`` (both already in the copy),
        optionally limited to ``paths`` (taken literally: a pathspec is never a pattern here)."""
        workflow_id = workspace.workflow_id
        with self._operation("diff_between", workflow_id):
            budget = max_bytes if max_bytes is not None else self._settings.gitlab_max_diff_bytes
            if budget <= 0:
                raise InvalidInputError("max_bytes must be positive")
            self._require_repo(workspace)
            for sha in (older, newer):
                if not _SHA_RE.fullmatch(sha):
                    raise InvalidInputError("not a commit id")
            return self._run(
                workspace,
                [
                    "diff",
                    "-M",
                    "--no-color",
                    "--no-ext-diff",
                    "--no-textconv",
                    older,
                    newer,
                    "--",
                    *paths,
                ],
                max_output_bytes=budget,
            ).stdout

    # ----- write side, diff, MR --------------------------------------------------------

    def commit_changes(
        self,
        workspace: Workspace,
        workflow_id: str,
        story_id: str,
        message_summary: str,
        engineering_run_id: str | None = None,
    ) -> CommitInfo:
        with self._operation("commit_changes", workflow_id):
            self._check_action("commit_changes", workflow_id)
            if workflow_id != workspace.workflow_id:
                raise InvalidInputError("workflow_id does not match the workspace")
            validate_story_id(story_id)
            if engineering_run_id is not None and not _TRAILER_VALUE_RE.fullmatch(
                engineering_run_id
            ):
                raise InvalidInputError("engineering_run_id contains unsupported characters")
            subject, trailers = build_commit_message(
                story_id, message_summary, workflow_id, engineering_run_id
            )
            verification = self._verified(workflow_id)
            self._require_repo(workspace)

            branch = self._current_branch(workspace)
            self._guard_branch(branch, verification, workflow_id)

            status = self._run(
                workspace,
                ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
                max_output_bytes=_LISTING_OUTPUT_BYTES,
            )
            if status.stdout_truncated:
                raise PolicyViolationError("change set is too large to inspect")
            changed = parse_status_porcelain_z(status.stdout)
            if not changed:
                raise NoChangesError("nothing to commit")

            problems = find_forbidden_paths(
                changed,
                workspace.repo_path,
                max_file_bytes=self._policy.max_file_bytes(),
                patterns=self._policy.forbidden_file_patterns(),
                path_patterns=self._policy.forbidden_change_paths(),
            )
            if problems:
                raise PolicyViolationError(
                    "refusing to commit forbidden files",
                    details={"violations": problems[:20], "total": len(problems)},
                )

            self._configure_identity(workspace)
            self._run(workspace, ["add", "-A"])
            staged = self._run(
                workspace,
                ["diff", "--cached", "--name-only", "-z"],
                max_output_bytes=_LISTING_OUTPUT_BYTES,
            ).stdout
            files_changed = len([p for p in staged.split("\0") if p])
            if files_changed == 0:
                raise NoChangesError("nothing staged to commit")

            self._run(workspace, ["commit", "--no-gpg-sign", "-m", subject, "-m", trailers])
            sha = self._rev_parse(workspace, "HEAD")
            message = f"{subject}\n\n{trailers}"
            self._emit(
                workflow_id,
                GitLabAuditEventType.COMMIT_CREATED,
                commit_sha=sha,
                branch=branch,
                story_id=story_id,
                files_changed=files_changed,
                engineering_run_id=engineering_run_id,
            )
            return CommitInfo(sha=sha, branch=branch, files_changed=files_changed, message=message)

    def push_branch(self, workspace: Workspace) -> PushResult:
        workflow_id = workspace.workflow_id
        with self._operation("push_branch", workflow_id):
            self._check_action("push_feature_branch", workflow_id)
            verification = self._verified(workflow_id)
            project = self._project
            assert project is not None
            self._require_repo(workspace)
            branch = self._current_branch(workspace)
            self._guard_branch(branch, verification, workflow_id)
            local_sha = self._rev_parse(workspace, "HEAD")

            self._run(
                workspace,
                ["push", "--set-upstream", "origin", f"HEAD:refs/heads/{branch}"],
                credential="write",
            )

            listing = self._run(
                workspace,
                ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
                credential="read",
            ).stdout
            remote_sha = ""
            for line in listing.splitlines():
                sha, _, ref = line.partition("\t")
                if ref.strip() == f"refs/heads/{branch}":
                    remote_sha = sha.strip()
            if not remote_sha:
                raise GitCommandFailedError(
                    "branch not found on the remote after push", details={"branch": branch}
                )
            if remote_sha != local_sha:
                raise GitConflictError(
                    "remote branch does not match the local commit after push",
                    details={"branch": branch, "local": local_sha, "remote": remote_sha},
                )
            self._emit(
                workflow_id,
                GitLabAuditEventType.BRANCH_PUSHED,
                branch=branch,
                commit_sha=local_sha,
                project=project.path_with_namespace,
            )
            return PushResult(
                branch=branch,
                sha=local_sha,
                remote_sha=remote_sha,
                remote_verified=True,
                remote_url=project.http_url_to_repo,
            )

    def get_commit_history(self, workspace: Workspace, limit: int = 50) -> list[CommitSummary]:
        workflow_id = workspace.workflow_id
        with self._operation("get_commit_history", workflow_id):
            if not 1 <= limit <= 1000:
                raise InvalidInputError("limit must be between 1 and 1000")
            verification = self._verified(workflow_id)
            self._require_repo(workspace)
            fmt = "%H%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%b%x1e"
            out = self._run(
                workspace,
                [
                    "log",
                    f"--max-count={limit}",
                    f"--format={fmt}",
                    f"{self._base_ref(verification)}..HEAD",
                ],
            ).stdout
            commits: list[CommitSummary] = []
            for record in out.split("\x1e"):
                record = record.strip("\n")
                if not record.strip():
                    continue
                sha, author, email, when, subject, body = record.split("\x1f", 5)
                trailers = parse_trailers(body)
                commits.append(
                    CommitSummary(
                        sha=sha,
                        short_sha=sha[:8],
                        author_name=author,
                        author_email=email,
                        authored_at=datetime.fromisoformat(when),
                        subject=subject,
                        workflow_id=trailers.get("Workflow-ID"),
                        story_id=trailers.get("Story-ID"),
                        engineering_run=trailers.get("Engineering-Run"),
                    )
                )
            return commits

    def get_diff(self, workspace: Workspace, max_bytes: int | None = None) -> DiffResult:
        workflow_id = workspace.workflow_id
        with self._operation("get_diff", workflow_id):
            budget = max_bytes if max_bytes is not None else self._settings.gitlab_max_diff_bytes
            if budget <= 0:
                raise InvalidInputError("max_bytes must be positive")
            verification = self._verified(workflow_id)
            self._require_repo(workspace)
            base_ref = self._base_ref(verification)
            head_sha = self._rev_parse(workspace, "HEAD")
            base_sha = self._merge_base(workspace, base_ref, head_sha)

            files = self._list_changed_files(workspace, f"{base_ref}...HEAD")
            files, omitted = self._attach_patches(workspace, files, f"{base_ref}...HEAD", budget)
            result = DiffResult(
                base_sha=base_sha,
                head_sha=head_sha,
                files=files,
                files_changed=len(files),
                total_additions=sum(f.additions for f in files),
                total_deletions=sum(f.deletions for f in files),
                truncated=bool(omitted) or any(f.patch_truncated for f in files),
                omitted_files=omitted,
                max_bytes=budget,
            )
            self._emit(
                workflow_id,
                GitLabAuditEventType.DIFF_RETRIEVED,
                files_changed=result.files_changed,
                additions=result.total_additions,
                deletions=result.total_deletions,
                truncated=result.truncated,
                omitted=len(omitted),
                head_sha=head_sha,
            )
            return result

    def get_diff_via_api(
        self, workflow_id: str, head_sha: str, max_bytes: int | None = None
    ) -> DiffResult:
        """The diff of ``head_sha`` against the base branch, read over the API (no clone).

        Read-only (read credential). The fallback when a clone fails: the same files as
        ``get_diff`` (``git diff base...head``), the same budget rule (``compare_diff``).
        """
        with self._operation("get_diff_via_api", workflow_id):
            budget = max_bytes if max_bytes is not None else self._settings.gitlab_max_diff_bytes
            if budget <= 0:
                raise InvalidInputError("max_bytes must be positive")
            if not _SHA_RE.fullmatch(str(head_sha)):
                raise InvalidInputError("head_sha must be a full commit SHA")
            verification = self._verified(workflow_id)
            base = validate_ref_name(verification.base_branch, what="base branch")
            compare = self._clients.read.compare_diff(verification.project_id, base, head_sha)
            result = diff_from_compare(compare, budget)
            self._emit(
                workflow_id,
                GitLabAuditEventType.DIFF_RETRIEVED,
                files_changed=result.files_changed,
                additions=result.total_additions,
                deletions=result.total_deletions,
                truncated=result.truncated,
                omitted=len(result.omitted_files),
                head_sha=result.head_sha,
                source="api",
            )
            return result

    def read_file_via_api(self, workflow_id: str, path: str, ref: str) -> bytes:
        """A file's content at ``ref`` over the API (read credential, read-only)."""
        with self._operation("read_file_via_api", workflow_id):
            verification = self._verified(workflow_id)
            if not _SHA_RE.fullmatch(str(ref)):
                raise InvalidInputError("ref must be a full commit SHA")
            return self._clients.read.read_file(verification.project_id, path, ref)

    def _merge_base(self, workspace: Workspace, base_ref: str, head_sha: str) -> str:
        # ``git merge-base`` is not on the runner's allowlist; the first boundary
        # commit of ``base..HEAD`` is the fork point.
        out = self._run(workspace, ["rev-list", "--boundary", f"{base_ref}..HEAD"]).stdout
        for line in out.splitlines():
            if line.startswith("-") and _SHA_RE.fullmatch(line[1:].strip()):
                return line[1:].strip()
        return head_sha  # empty range: HEAD is the base (or an ancestor of it)

    def _list_changed_files(self, workspace: Workspace, *spec: str) -> list[FileDiff]:
        common = ["diff", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "-z"]
        name_status = self._run(
            workspace, [*common, "--name-status", *spec], max_output_bytes=_LISTING_OUTPUT_BYTES
        )
        numstat = self._run(
            workspace, [*common, "--numstat", *spec], max_output_bytes=_LISTING_OUTPUT_BYTES
        )
        if name_status.stdout_truncated or numstat.stdout_truncated:
            raise GitCommandFailedError("diff file listing is too large")

        stats: dict[str, tuple[int, int, bool]] = {}
        tokens = numstat.stdout.split("\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            parts = tok.split("\t", 2)
            if len(parts) < 3:
                continue
            added, deleted, path = parts
            if path == "":  # rename: two more NUL-separated paths follow (old, new)
                path = tokens[i + 1] if i + 1 < len(tokens) else ""
                i += 2
            binary = added == "-" or deleted == "-"
            stats[path] = (0 if binary else int(added), 0 if binary else int(deleted), binary)

        files: list[FileDiff] = []
        tokens = name_status.stdout.split("\0")
        i = 0
        while i < len(tokens):
            code = tokens[i]
            i += 1
            if not code:
                continue
            old_path: str | None = None
            if code[0] in "RC":
                old_path, path = tokens[i], tokens[i + 1]
                i += 2
            else:
                path = tokens[i]
                i += 1
            adds, dels, binary = stats.get(path, (0, 0, False))
            files.append(
                FileDiff(
                    path=path,
                    old_path=old_path if code[0] == "R" else None,
                    status=_STATUS_MAP.get(code[0], DiffStatus.MODIFIED),
                    additions=adds,
                    deletions=dels,
                    is_binary=binary,
                )
            )
        return files

    def _attach_patches(
        self, workspace: Workspace, files: list[FileDiff], spec: str, budget: int
    ) -> tuple[list[FileDiff], list[str]]:
        """Fill in patches, smallest change first, within ``budget`` bytes in total."""
        order = sorted(
            (i for i, f in enumerate(files) if not f.is_binary),
            key=lambda i: (files[i].additions + files[i].deletions, files[i].path),
        )
        updated: dict[int, FileDiff] = {}
        omitted: list[str] = []
        remaining = budget
        for idx in order:
            f = files[idx]
            if remaining < _MIN_USEFUL_PATCH_BYTES:
                updated[idx] = f.model_copy(update={"patch_truncated": True})
                omitted.append(f.path)
                continue
            pathspec = [p for p in (f.old_path, f.path) if p]
            result = self._run(
                workspace,
                [
                    "diff",
                    "-M",
                    "--no-color",
                    "--no-ext-diff",
                    "--no-textconv",
                    spec,
                    "--",
                    *pathspec,
                ],
                max_output_bytes=remaining + 1,
            )
            data = result.stdout.encode("utf-8")
            if len(data) <= remaining and not result.stdout_truncated:
                updated[idx] = f.model_copy(update={"patch": result.stdout})
                remaining -= len(data)
                continue
            cut = data[:remaining]
            newline = cut.rfind(b"\n")
            if newline > 0:
                cut = cut[: newline + 1]
            updated[idx] = f.model_copy(
                update={"patch": cut.decode("utf-8", "ignore"), "patch_truncated": True}
            )
            remaining = 0
        files = [updated.get(i, f) for i, f in enumerate(files)]
        return files, omitted

    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str:
        """Commit SHA of a branch as GitLab reports it (read credential, read-only).

        Lets a caller prove that the base branch did not move and that a pushed branch
        points at the commit it expects, without trusting the local clone.
        """
        with self._operation("get_remote_ref_sha", workflow_id):
            verification = self._verified(workflow_id)
            name = validate_ref_name(str(ref).removeprefix("refs/heads/"), what="ref")
            sha = self._clients.read.get_branch(verification.project_id, name).commit_sha
            if not sha or not _SHA_RE.fullmatch(sha):
                raise GitCommandFailedError(
                    "GitLab returned no commit SHA for the branch", details={"ref": name}
                )
            return sha

    def token_scopes(self, workflow_id: str) -> TokenScopes:
        """Scopes of each credential (read-only ``GET /personal_access_tokens/self``).

        Used by the online self-check to refuse tokens with ``sudo``/``admin_mode``.
        A credential whose GitLab version lacks the endpoint reports ``None``.
        """
        with self._operation("token_scopes", workflow_id):
            return TokenScopes(
                read=self._clients.read.get_token_scopes(),
                write=self._clients.write.get_token_scopes(),
                mr=self._clients.mr.get_token_scopes(),
            )

    def compare_branch_to_target(
        self, workflow_id: str, source_branch: str, target_branch: str
    ) -> BranchReadiness:
        """Does ``source_branch`` exist on the remote, and how many commits is it ahead of
        ``target_branch``? Read-only (read credential): the pre-creation gate of a Draft MR
        uses it. A missing source branch is a result (``source_exists=False``), not an error.
        """
        with self._operation("compare_branch_to_target", workflow_id):
            verification = self._verified(workflow_id)
            source = validate_ref_name(str(source_branch).removeprefix("refs/heads/"), what="ref")
            target = validate_ref_name(str(target_branch).removeprefix("refs/heads/"), what="ref")
            read = self._clients.read
            try:
                head_sha = read.get_branch(verification.project_id, source).commit_sha
            except RepositoryNotFoundError:
                return BranchReadiness(
                    source_branch=source,
                    target_branch=target,
                    source_exists=False,
                    head_sha=None,
                    commits_ahead=0,
                )
            ahead = read.compare_branches(verification.project_id, target, source).commits_ahead
            return BranchReadiness(
                source_branch=source,
                target_branch=target,
                source_exists=True,
                head_sha=head_sha if head_sha and _SHA_RE.fullmatch(head_sha) else None,
                commits_ahead=ahead,
            )

    def latest_pipeline_for_branch(self, workflow_id: str, branch: str) -> PipelineApiInfo | None:
        """The project's own newest CI pipeline for ``branch`` (read credential, read-only).

        The factory's sandbox checks are not the project's CI: an MR description that only showed
        the former said "CI passed" while GitLab's pipeline had failed (audit of six
        Flutter merge requests). ``None`` means GitLab has run no pipeline for the branch.
        """
        with self._operation("latest_pipeline_for_branch", workflow_id):
            verification = self._verified(workflow_id)
            ref = validate_ref_name(str(branch).removeprefix("refs/heads/"), what="ref")
            return self._clients.read.latest_pipeline(verification.project_id, ref)

    def find_open_mrs_for_branch(
        self, workflow_id: str, source_branch: str
    ) -> list[MergeRequestInfo]:
        """Open MRs from ``source_branch`` to any target (read credential, read-only).

        Lets a caller see an MR for a branch before creating one, whatever it targets.
        """
        with self._operation("find_open_mrs_for_branch", workflow_id):
            verification = self._verified(workflow_id)
            source = validate_ref_name(str(source_branch).removeprefix("refs/heads/"), what="ref")
            found = self._clients.read.find_open_mrs(verification.project_id, source)
            return [self._mr_info(m, reused=True) for m in found]

    # ----- the MR after it is opened (read side, then replies) ---------------------------

    def get_mr_status(self, workflow_id: str, mr_iid: int) -> MrApiInfo:
        """State, head commit, labels and merge/close times of an MR (read credential)."""
        with self._operation("get_mr_status", workflow_id):
            verification = self._verified(workflow_id)
            return self._clients.read.get_mr(verification.project_id, _positive_int(mr_iid))

    def list_mr_review_discussions(self, workflow_id: str, mr_iid: int) -> list[MrDiscussion]:
        """The MR's discussions (read credential). The note text is untrusted: the caller scrubs
        and fences it before a model sees it."""
        with self._operation("list_mr_review_discussions", workflow_id):
            verification = self._verified(workflow_id)
            return self._clients.read.list_mr_discussions(
                verification.project_id, _positive_int(mr_iid)
            )

    def list_branch_commits_since(
        self, workflow_id: str, branch: str, base_sha: str
    ) -> BranchHistory:
        """Commits on ``branch`` after ``base_sha`` and whether ``base_sha`` is still an ancestor."""
        with self._operation("list_branch_commits_since", workflow_id):
            verification = self._verified(workflow_id)
            ref = validate_ref_name(str(branch).removeprefix("refs/heads/"), what="ref")
            if not _SHA_RE.fullmatch(base_sha or ""):
                raise InvalidInputError("base commit is not a full SHA")
            commits = tuple(
                self._clients.read.list_commits_since(verification.project_id, base_sha, ref)
            )
            descends = not commits or any(base_sha in c.parent_ids for c in commits)
            return BranchHistory(commits=commits, descends_from_base=descends)

    def member_access_level(self, workflow_id: str, user_id: int) -> int:
        """A user's access level on the target project (read credential); 0 when unknown."""
        with self._operation("member_access_level", workflow_id):
            verification = self._verified(workflow_id)
            return self._clients.read.get_access_level(verification.project_id, user_id).level

    def credential_user_ids(self, workflow_id: str) -> frozenset[int]:
        """GitLab user ids behind the factory's own tokens: their notes are never feedback."""
        with self._operation("credential_user_ids", workflow_id):
            ids: set[int] = set()
            for client in (self._clients.read, self._clients.write, self._clients.mr):
                try:
                    ids.add(client.get_current_user().id)
                except GitLabIntegrationError:
                    continue
            return frozenset(ids)

    def reply_to_mr_discussion(
        self, workflow_id: str, mr_iid: int, discussion_id: str, body: str
    ) -> int:
        """Add a note to a review discussion with the MR credential. Never resolves it.

        The text is scrubbed of secrets; returns the new note's id.
        """
        with self._operation("reply_to_mr_discussion", workflow_id):
            self._check_action("reply_to_mr_discussion", workflow_id)
            verification = self._verified(workflow_id)
            if not _DISCUSSION_ID_RE.fullmatch(discussion_id or ""):
                raise InvalidInputError("discussion id is not a GitLab discussion id")
            if not isinstance(body, str) or not body.strip() or len(body) > MAX_MR_REPLY_LENGTH:
                raise InvalidInputError("reply text is empty or too long")
            iid = _positive_int(mr_iid)
            note_id = self._clients.mr.reply_to_mr_discussion(
                verification.project_id, iid, discussion_id, default_redactor.redact(body)
            )
            self._emit(
                workflow_id,
                GitLabAuditEventType.MR_REPLIED,
                iid=iid,
                discussion_id=discussion_id,
                note_id=note_id,
            )
            return note_id

    def remove_mr_label(self, workflow_id: str, mr_iid: int, label: str) -> None:
        """Take a label off the MR with the MR credential (used for the revise trigger label)."""
        with self._operation("remove_mr_label", workflow_id):
            self._check_action("update_mr_labels", workflow_id)
            verification = self._verified(workflow_id)
            if not label or len(label) > 100 or "," in label:
                raise InvalidInputError("label is empty, too long or a list")
            self._clients.mr.remove_mr_label(verification.project_id, _positive_int(mr_iid), label)

    def create_draft_merge_request(
        self,
        workflow_id: str,
        source_branch: str,
        title: str,
        description: str,
        target_branch: str | None = None,
    ) -> MergeRequestInfo:
        with self._operation("create_draft_merge_request", workflow_id):
            self._check_action("create_draft_merge_request", workflow_id)
            verification = self._verified(workflow_id)
            self._guard_branch(source_branch, verification, workflow_id)
            target = validate_ref_name(
                target_branch or verification.base_branch, what="target branch"
            )
            full_title = normalise_mr_title(title)
            if not isinstance(description, str) or len(description) > MAX_MR_DESCRIPTION_LENGTH:
                raise InvalidInputError("merge request description is missing or too long")
            safe_description = default_redactor.redact(description)

            mr = self._clients.mr
            project_id = verification.project_id
            existing = mr.find_open_mrs(project_id, source_branch, target)
            if existing:
                info = self._mr_info(existing[0], reused=True)
                self._emit(
                    workflow_id,
                    GitLabAuditEventType.MR_REUSED,
                    iid=info.iid,
                    url=info.url,
                    source_branch=source_branch,
                    target_branch=target,
                    draft=info.draft,
                )
                return info

            try:
                created = mr.create_mr(
                    project_id,
                    source_branch=source_branch,
                    target_branch=target,
                    title=full_title,
                    description=safe_description,
                )
            except GitConflictError:
                # GitLab refuses a second open MR for the same branches; a concurrent
                # creator won the race, so return theirs.
                raced = mr.find_open_mrs(project_id, source_branch, target)
                if not raced:
                    raise
                info = self._mr_info(raced[0], reused=True)
                self._emit(
                    workflow_id,
                    GitLabAuditEventType.MR_REUSED,
                    iid=info.iid,
                    url=info.url,
                    source_branch=source_branch,
                    target_branch=target,
                    draft=info.draft,
                )
                return info

            fresh = mr.get_mr(project_id, created.iid)
            if not fresh.draft:
                raise PolicyViolationError(
                    "merge request was created but is not a Draft; close it manually",
                    details={"iid": fresh.iid, "url": fresh.web_url},
                )
            info = self._mr_info(fresh, reused=False)
            self._emit(
                workflow_id,
                GitLabAuditEventType.MR_CREATED,
                iid=info.iid,
                url=info.url,
                source_branch=source_branch,
                target_branch=target,
                description_length=info.description_length,
                description_redacted=safe_description != description,
            )
            return info

    @staticmethod
    def _mr_info(mr: MrApiInfo, *, reused: bool) -> MergeRequestInfo:
        return MergeRequestInfo(
            iid=mr.iid,
            url=mr.web_url,
            state=mr.state,
            draft=mr.draft,
            source_branch=mr.source_branch,
            target_branch=mr.target_branch,
            title=mr.title,
            description_length=mr.description_length,
            reused=reused,
        )


__all__ = [
    "FORBIDDEN_DIRECTORY_NAMES",
    "GitLabService",
    "ID_RE",
    "build_commit_message",
    "find_forbidden_paths",
    "normalise_mr_title",
    "parse_status_entries",
    "parse_status_porcelain_z",
    "parse_trailers",
    "sanitize_commit_summary",
]
