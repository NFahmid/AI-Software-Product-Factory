"""Typed result models. None of these ever carries a credential."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class CredentialIdentity(_Frozen):
    role: str  # "read" | "write" | "mr"
    user_id: int
    username: str
    name: str | None = None


class TokenScopes(_Frozen):
    """Scopes per credential; ``None`` when GitLab does not support the lookup."""

    read: list[str] | None
    write: list[str] | None
    mr: list[str] | None


class AuthenticatedIdentity(_Frozen):
    read: CredentialIdentity
    write: CredentialIdentity
    mr: CredentialIdentity


class RepositoryVerification(_Frozen):
    project_id: int
    path_with_namespace: str
    default_branch: str | None
    base_branch: str
    base_branch_protected: bool
    # "protected_branches_api" or "branch_api" (fallback when the former is 403).
    protection_source: str
    gitlab_protected_branches: list[str]
    # Union of GitLab-reported, default branch, base branch and configured extras:
    # this is the set that feeds the branch policy.
    protected_branches: list[str]
    write_access_level: int
    mr_access_level: int
    elevated_access_allowed: bool
    verified_at: datetime


class RepositoryMetadata(_Frozen):
    project_id: int
    path_with_namespace: str
    name: str
    description: str | None
    default_branch: str | None
    base_branch: str
    clone_url: str  # plain HTTPS URL, never contains credentials
    web_url: str
    visibility: str | None
    last_activity_at: datetime | None


class CloneResult(_Frozen):
    repo_path: Path
    base_branch: str
    base_commit_sha: str
    depth: int | None


class CheckoutResult(_Frozen):
    branch: str
    head_sha: str


class WorkingTreeChanges(_Frozen):
    """What differs in a local copy's working tree from its checked-out commit.

    ``modified``: tracked files that were edited, staged, deleted or renamed. These block a
    checkout. ``untracked``: files git does not know (and does not ignore); they only matter when
    a checkout would overwrite one.
    """

    modified: list[str]
    untracked: list[str]

    @property
    def clean(self) -> bool:
        return not self.modified and not self.untracked


class BranchInfo(_Frozen):
    name: str
    base_branch: str
    base_sha: str
    head_sha: str
    reused: bool
    existed_remotely: bool


class CommitInfo(_Frozen):
    sha: str
    branch: str
    files_changed: int
    message: str


class PushResult(_Frozen):
    branch: str
    sha: str
    remote_sha: str
    remote_verified: bool
    remote_url: str


class CommitSummary(_Frozen):
    sha: str
    short_sha: str
    author_name: str
    author_email: str
    authored_at: datetime
    subject: str
    workflow_id: str | None = None
    story_id: str | None = None
    engineering_run: str | None = None


class DiffStatus(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class FileDiff(_Frozen):
    path: str
    old_path: str | None = None
    status: DiffStatus
    additions: int = 0
    deletions: int = 0
    is_binary: bool = False
    patch: str = ""
    # True when ``patch`` is cut short *or* was left out entirely (the file is
    # then also listed in ``DiffResult.omitted_files``). Binary files carry no
    # patch by design and are not flagged.
    patch_truncated: bool = False


class DiffResult(_Frozen):
    base_sha: str
    head_sha: str
    files: list[FileDiff]
    files_changed: int
    total_additions: int
    total_deletions: int
    truncated: bool
    omitted_files: list[str] = Field(default_factory=list)
    max_bytes: int

    def to_markdown(self) -> str:
        """Human-readable rendering. The JSON model remains authoritative."""
        lines = [
            "# Diff against base",
            "",
            f"- Base: `{self.base_sha[:12]}`  Head: `{self.head_sha[:12]}`",
            f"- Files changed: {self.files_changed} "
            f"(+{self.total_additions} / -{self.total_deletions})",
        ]
        if self.truncated:
            lines.append(
                f"- **WARNING: output is incomplete** (limit {self.max_bytes} bytes). "
                "Truncated or omitted patches are marked below; do not treat this "
                "as the full change."
            )
        if self.omitted_files:
            lines.append(f"- Omitted entirely ({len(self.omitted_files)}):")
            lines.extend(f"  - `{path}`" for path in self.omitted_files)
        lines.append("")
        lines.append("| Status | File | + | - |")
        lines.append("|---|---|---|---|")
        for f in self.files:
            name = f"{f.old_path} -> {f.path}" if f.old_path else f.path
            note = " (binary)" if f.is_binary else ""
            lines.append(f"| {f.status.value} | `{name}`{note} | {f.additions} | {f.deletions} |")
        for f in self.files:
            if f.is_binary:
                continue
            lines.append("")
            lines.append(f"## {f.path}")
            if not f.patch:
                lines.append(
                    "_Patch omitted: diff size limit reached._" if f.patch_truncated else ""
                )
                continue
            fence = _fence_for(f.patch)
            lines.append(f"{fence}diff")
            lines.append(f.patch.rstrip("\n"))
            lines.append(fence)
            if f.patch_truncated:
                lines.append("_Patch truncated: diff size limit reached._")
        return "\n".join(lines) + "\n"


def _fence_for(content: str) -> str:
    """A backtick fence longer than any backtick run inside ``content``."""
    longest = 0
    run = 0
    for ch in content:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


class BranchReadiness(_Frozen):
    """What GitLab reports about a feature branch relative to the branch an MR would target."""

    source_branch: str
    target_branch: str
    source_exists: bool
    head_sha: str | None
    commits_ahead: int


class MergeRequestInfo(_Frozen):
    iid: int
    url: str
    state: str
    draft: bool
    source_branch: str
    target_branch: str
    title: str
    description_length: int
    reused: bool
