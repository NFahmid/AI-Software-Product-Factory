"""A local bare repository standing in for GitLab, so a whole run works offline.

``create_fixture_remote`` turns a directory into a bare repository on ``main`` (or ``base_branch``).
``local_gitlab_service`` builds the real ``GitLabService`` on top of it: git itself (clone,
branch, commit, push) runs for real through the same hardened runner and the same policy
engine; only the GitLab *REST API* is replaced by ``LocalGitLabApi``, which answers from the
bare repository. Merge-request persistence is opt-in via ``allow_mrs=True``.

This is for development, tests, demos and local self-improvement runs.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.audit import AuditSink
from gtaf_factory.integrations.gitlab.api_client import (
    AccessLevel,
    ApiUser,
    BranchApiInfo,
    BranchCommitInfo,
    BranchComparison,
    CompareDiffResult,
    CompareFileDiff,
    GitLabClients,
    MrApiInfo,
    MrDiscussion,
    PipelineApiInfo,
    ProjectInfo,
)
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.policy_engine import PolicyEngine

LOCAL_PROJECT = "local/reading-schedule"
_SKIP_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
        "node_modules",
        ".next",
        ".factory_demo_backups",
    }
)
_PLACEHOLDER_TOKEN = "local-fixture-placeholder-token"  # never leaves the machine; no real meaning


def _ignore_local_source(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in _SKIP_NAMES or name.endswith(".pyc"):
            ignored.add(name)
        elif name == ".env" or (name.startswith(".env.") and name != ".env.example"):
            ignored.add(name)
    return ignored


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    done = subprocess.run(  # noqa: S603 - argument list, no shell
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def create_fixture_remote(source: Path, root: Path, *, base_branch: str = "main") -> Path:
    """Copy ``source`` into a fresh bare repository ``<root>/remote.git`` (branch ``base_branch``)."""
    bare = root / "remote.git"
    seed = root / "seed"
    bare.mkdir(parents=True)
    shutil.copytree(source, seed, ignore=_ignore_local_source)
    _git(bare, "init", "--bare", "-b", base_branch)
    _git(seed, "init", "-b", base_branch)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", str(bare), base_branch)
    shutil.rmtree(seed, ignore_errors=True)
    return bare


class LocalGitLabApi:
    """The slice of the GitLab API ``GitLabService`` uses, answered from a bare repository."""

    def __init__(
        self,
        role: str,
        bare: Path,
        project_path: str = LOCAL_PROJECT,
        *,
        base_branch: str = "main",
        allow_mrs: bool = False,
    ) -> None:
        self.role = role
        self._bare = bare
        self._path = project_path
        self._base_branch = base_branch
        self._allow_mrs = allow_mrs
        self._mrs_file = bare / "local_mrs.json"

    def _load_mrs(self) -> list[dict[str, Any]]:
        if not self._mrs_file.exists():
            return []
        return list(json.loads(self._mrs_file.read_text(encoding="utf-8")))

    def _save_mrs(self, rows: list[dict[str, Any]]) -> None:
        self._mrs_file.write_text(json.dumps(rows, indent=2), encoding="utf-8")

    def _to_mr_info(self, row: dict[str, Any]) -> MrApiInfo:
        desc = str(row.get("description") or "")
        return MrApiInfo(
            iid=int(row["iid"]),
            title=str(row["title"]),
            description_length=len(desc),
            state=str(row.get("state") or "opened"),
            draft=bool(row.get("draft", True)),
            source_branch=str(row["source_branch"]),
            target_branch=str(row["target_branch"]),
            web_url=str(row["web_url"]),
        )

    def get_current_user(self) -> ApiUser:
        return ApiUser(id=1000 + len(self.role), username=f"local-{self.role}", name=None)

    def get_project(self, project: str | int) -> ProjectInfo:
        return ProjectInfo(
            id=4242,
            path_with_namespace=self._path,
            name=self._path.rsplit("/", 1)[-1],
            description=None,
            default_branch=self._base_branch,
            http_url_to_repo=self._bare.as_uri(),
            web_url=f"http://localhost/{self._path}",
            visibility="private",
            last_activity_at=None,
            permission_level=30,
        )

    def get_branch(self, project_id: int, branch: str) -> BranchApiInfo:
        try:
            sha = _git(self._bare, "rev-parse", "--verify", f"refs/heads/{branch}")
        except subprocess.CalledProcessError:
            raise RepositoryNotFoundError("branch not found") from None
        return BranchApiInfo(name=branch, protected=branch == self._base_branch, commit_sha=sha)

    def list_protected_branches(self, project_id: int) -> list[str]:
        return [self._base_branch]

    def get_access_level(self, project_id: int, user_id: int) -> AccessLevel:
        return AccessLevel(level=30, source="project_permissions")

    def get_token_scopes(self) -> list[str] | None:
        return {"read": ["read_api"], "write": ["write_repository"]}.get(self.role, ["api"])

    def find_open_mrs(
        self, project_id: int, source_branch: str, target_branch: str | None = None
    ) -> list[MrApiInfo]:
        if not self._allow_mrs:
            return []
        found: list[MrApiInfo] = []
        for row in self._load_mrs():
            if row.get("state") != "opened":
                continue
            if row.get("source_branch") != source_branch:
                continue
            if target_branch is not None and row.get("target_branch") != target_branch:
                continue
            found.append(self._to_mr_info(row))
        return found

    def compare_branches(self, project_id: int, base: str, head: str) -> BranchComparison:
        try:
            count = _git(self._bare, "rev-list", "--count", f"refs/heads/{base}..refs/heads/{head}")
        except subprocess.CalledProcessError:
            raise RepositoryNotFoundError("branch not found") from None
        return BranchComparison(commits_ahead=int(count))

    def create_mr(
        self,
        project_id: int,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str = "",
        **kwargs: Any,
    ) -> MrApiInfo:
        if not self._allow_mrs:
            raise NotImplementedError("the local remote has no merge requests")
        rows = self._load_mrs()
        iid = (max((int(r["iid"]) for r in rows), default=0)) + 1
        is_draft = title.lower().startswith(("draft:", "wip:")) or bool(kwargs.get("draft", True))
        try:
            sha: str | None = _git(
                self._bare, "rev-parse", "--verify", f"refs/heads/{source_branch}"
            )
        except subprocess.CalledProcessError:
            sha = None
        row: dict[str, Any] = {
            "id": 9000 + iid,
            "iid": iid,
            "title": title,
            "description": description,
            "state": "opened",
            "draft": is_draft,
            "source_branch": source_branch,
            "target_branch": target_branch,
            "web_url": f"http://localhost/{self._path}/-/merge_requests/{iid}",
            "sha": sha,
            "created_at": datetime.now(UTC).isoformat(),
        }
        rows.append(row)
        self._save_mrs(rows)
        return self._to_mr_info(row)

    def get_mr(self, project_id: int, iid: int) -> MrApiInfo:
        if not self._allow_mrs:
            raise NotImplementedError("the local remote has no merge requests")
        for row in self._load_mrs():
            if int(row["iid"]) == int(iid):
                return self._to_mr_info(row)
        raise RepositoryNotFoundError(f"merge request !{iid} not found")

    def _rev(self, ref: str) -> str:
        """A branch name or a commit, resolved to a commit SHA in the bare repository."""
        for candidate in (f"refs/heads/{ref}", ref):
            try:
                return _git(self._bare, "rev-parse", "--verify", f"{candidate}^{{commit}}")
            except subprocess.CalledProcessError:
                continue
        raise RepositoryNotFoundError(f"ref not found: {ref}")

    def compare_diff(self, project_id: int, base: str, head: str) -> CompareDiffResult:
        """The diff from the merge base of ``base`` and ``head`` to ``head``, like the API's."""
        head_sha = self._rev(head)
        base_sha = _git(self._bare, "merge-base", self._rev(base), head_sha)
        diffs: list[CompareFileDiff] = []
        listing = _git(self._bare, "diff", "--name-status", "-M", base_sha, head_sha)
        for line in listing.splitlines():
            parts = line.split("\t")
            status, old_path = parts[0], parts[1]
            new_path = parts[2] if len(parts) > 2 else old_path
            patch = _git(self._bare, "diff", "-M", base_sha, head_sha, "--", old_path, new_path)
            hunk_start = patch.find("@@")
            diffs.append(
                CompareFileDiff(
                    old_path=old_path,
                    new_path=new_path,
                    diff=patch[hunk_start:] + "\n" if hunk_start >= 0 else "",
                    new_file=status.startswith("A"),
                    deleted_file=status.startswith("D"),
                    renamed_file=status.startswith("R"),
                )
            )
        return CompareDiffResult(base_sha=base_sha, head_sha=head_sha, diffs=tuple(diffs))

    def read_file(self, project_id: int, path: str, ref: str) -> bytes:
        try:
            done = subprocess.run(  # noqa: S603 - argument list, no shell
                ["git", "show", f"{self._rev(ref)}:{path}"],
                cwd=self._bare,
                capture_output=True,
                check=True,
            )
        except subprocess.CalledProcessError:
            raise RepositoryNotFoundError(f"file not found: {path}") from None
        return done.stdout

    def list_commits_since(
        self, project_id: int, base_sha: str, head: str
    ) -> list[BranchCommitInfo]:
        out = _git(
            self._bare, "log", "--format=%H%x1f%P%x1f%an%x1f%s", f"{base_sha}..{self._rev(head)}"
        )
        commits: list[BranchCommitInfo] = []
        for line in out.splitlines()[:100]:
            sha, parents, author, title = line.split("\x1f", 3)
            commits.append(
                BranchCommitInfo(
                    sha=sha,
                    parent_ids=tuple(parents.split()),
                    author_name=author,
                    title=title[:200],
                )
            )
        return commits

    def list_mr_discussions(self, project_id: int, iid: int) -> list[MrDiscussion]:
        """Local merge requests carry no review discussions."""
        self.get_mr(project_id, iid)
        return []

    def reply_to_mr_discussion(
        self, project_id: int, iid: int, discussion_id: str, body: str
    ) -> int:
        raise NotImplementedError("the local remote has no merge request discussions")

    def remove_mr_label(self, project_id: int, iid: int, label: str) -> None:
        """Local merge requests carry no labels; the MR must exist."""
        self.get_mr(project_id, iid)

    def latest_pipeline(self, project_id: int, ref: str) -> PipelineApiInfo | None:
        return None


def local_gitlab_settings(
    workspace_root: str,
    project_path: str = LOCAL_PROJECT,
    *,
    base_branch: str = "",
) -> GitLabSettings:
    return GitLabSettings(
        _env_file=None,  # type: ignore[call-arg]
        gitlab_url="http://localhost",
        gitlab_target_project=project_path,
        gitlab_base_branch=base_branch,
        gitlab_read_token=_PLACEHOLDER_TOKEN + "-read",  # type: ignore[arg-type]
        gitlab_write_token=_PLACEHOLDER_TOKEN + "-write",  # type: ignore[arg-type]
        gitlab_mr_token=_PLACEHOLDER_TOKEN + "-mr",  # type: ignore[arg-type]
        factory_workspace_root=workspace_root,
    )


def local_gitlab_service(
    bare: Path,
    settings: GitLabSettings,
    engine: PolicyEngine,
    audit_sink: AuditSink | None = None,
    *,
    base_branch: str = "main",
    allow_mrs: bool = False,
) -> GitLabService:
    project_path = settings.require_target_project()
    clients = GitLabClients(
        read=LocalGitLabApi(
            "read", bare, project_path, base_branch=base_branch, allow_mrs=allow_mrs
        ),
        write=LocalGitLabApi(
            "write", bare, project_path, base_branch=base_branch, allow_mrs=allow_mrs
        ),
        mr=LocalGitLabApi("mr", bare, project_path, base_branch=base_branch, allow_mrs=allow_mrs),
    )
    return GitLabService(
        settings,
        policy=engine,
        audit_sink=audit_sink,
        clients=clients,
        git_runner=GitRunner(
            timeout_seconds=engine.timeout_for("git_command"), allow_local_transport=True
        ),
    )
