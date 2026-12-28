"""Shared fixtures: a fake GitLab API and a local bare repository as the "remote"."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.integrations.gitlab.api_client import (
    AccessLevel,
    ApiUser,
    BranchApiInfo,
    BranchComparison,
    GitLabClients,
    MrApiInfo,
    ProjectInfo,
)
from gtaf_factory.integrations.gitlab.audit import AuditEvent
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import PermissionDeniedError, RepositoryNotFoundError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.redaction import default_redactor
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from tests.policy_support import make_engine

# Policy engine built from tests/fixtures/policies/valid (a copy of the shipped policy).
ENGINE = make_engine()


def gitlab_service(settings: GitLabSettings, **kwargs: Any) -> GitLabService:
    """``GitLabService`` with the fixture policy engine supplied."""
    return GitLabService(settings, policy=ENGINE, **kwargs)


READ_TOKEN = "glpat-FAKEreadTOKEN0123456789"
WRITE_TOKEN = "glpat-FAKEwriteTOKEN012345678"
MR_TOKEN = "glpat-FAKEmrTOKEN0123456789012"
ALL_TOKENS = (READ_TOKEN, WRITE_TOKEN, MR_TOKEN)


@pytest.fixture(autouse=True)
def _reset_redactor():
    default_redactor.clear()
    yield
    default_redactor.clear()


def git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Seed",
        "GIT_AUTHOR_EMAIL": "seed@example.invalid",
        "GIT_COMMITTER_NAME": "Seed",
        "GIT_COMMITTER_EMAIL": "seed@example.invalid",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """A bare repository with one commit on ``main``."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "--bare", "-b", "main")
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-b", "main")
    (seed / "README.md").write_text("hello\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-m", "initial")
    git(seed, "push", str(bare), "main")
    return bare


@dataclass
class FakeGitLab:
    project: ProjectInfo
    branch_protected: bool = True
    protected_list: list[str] | Exception = field(default_factory=lambda: ["main"])
    access: dict[str, int] = field(default_factory=lambda: {"write": 30, "mr": 30})
    existing_mrs: list[MrApiInfo] = field(default_factory=list)
    created_mrs: list[MrApiInfo] = field(default_factory=list)
    mr_is_draft: bool = True
    calls: list[str] = field(default_factory=list)
    missing_base: bool = False
    commits_ahead: int = 1


class FakeApi:
    def __init__(self, role: str, state: FakeGitLab) -> None:
        self.role = role
        self.state = state

    def get_current_user(self) -> ApiUser:
        self.state.calls.append(f"{self.role}.get_current_user")
        return ApiUser(id=100 + len(self.role), username=f"bot-{self.role}", name=None)

    def get_project(self, project: str | int) -> ProjectInfo:
        self.state.calls.append(f"{self.role}.get_project")
        return self.state.project

    def get_branch(self, project_id: int, branch: str) -> BranchApiInfo:
        self.state.calls.append(f"{self.role}.get_branch")
        if self.state.missing_base:
            raise RepositoryNotFoundError("branch 404")
        return BranchApiInfo(
            name=branch, protected=self.state.branch_protected, commit_sha="a" * 40
        )

    def list_protected_branches(self, project_id: int) -> list[str]:
        self.state.calls.append(f"{self.role}.list_protected_branches")
        if isinstance(self.state.protected_list, Exception):
            raise self.state.protected_list
        return list(self.state.protected_list)

    def get_access_level(self, project_id: int, user_id: int) -> AccessLevel:
        return AccessLevel(level=self.state.access.get(self.role, 30), source="members_api")

    def get_token_scopes(self) -> list[str] | None:
        return {"read": ["read_api"], "write": ["write_repository"]}.get(self.role, ["api"])

    def find_open_mrs(self, project_id: int, source_branch: str, target_branch: str | None = None):
        self.state.calls.append(f"{self.role}.find_open_mrs")
        pool = [*self.state.existing_mrs, *self.state.created_mrs]
        return [
            m
            for m in pool
            if m.source_branch == source_branch
            and (target_branch is None or m.target_branch == target_branch)
        ]

    def compare_branches(self, project_id: int, base: str, head: str):
        self.state.calls.append(f"{self.role}.compare_branches")
        return BranchComparison(commits_ahead=self.state.commits_ahead)

    def create_mr(
        self, project_id, *, source_branch, target_branch, title, description
    ) -> MrApiInfo:
        self.state.calls.append(f"{self.role}.create_mr")
        mr = MrApiInfo(
            iid=7,
            web_url="https://gitlab.example.com/group/proj/-/merge_requests/7",
            state="opened",
            draft=self.state.mr_is_draft,
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description_length=len(description),
        )
        self.state.created_mrs.append(mr)
        return mr

    def get_mr(self, project_id: int, iid: int) -> MrApiInfo:
        self.state.calls.append(f"{self.role}.get_mr")
        return next(m for m in self.state.created_mrs if m.iid == iid)


def make_project(url: str) -> ProjectInfo:
    return ProjectInfo(
        id=42,
        path_with_namespace="group/proj",
        name="proj",
        description="d" * 900,
        default_branch="main",
        http_url_to_repo=url,
        web_url="https://gitlab.example.com/group/proj",
        visibility="private",
        last_activity_at=None,
        permission_level=30,
    )


def make_settings(tmp_path: Path, **overrides: Any) -> GitLabSettings:
    values: dict[str, Any] = {
        "gitlab_url": "https://gitlab.example.com",
        "gitlab_target_project": "group/proj",
        "gitlab_read_token": READ_TOKEN,
        "gitlab_write_token": WRITE_TOKEN,
        "gitlab_mr_token": MR_TOKEN,
        "factory_workspace_root": str(tmp_path / "ws"),
    }
    values.update(overrides)
    return GitLabSettings(_env_file=None, **values)  # type: ignore


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [e.event_type for e in self.events]


@pytest.fixture
def fake_gitlab(remote: Path) -> FakeGitLab:
    return FakeGitLab(project=make_project(remote.as_uri()))


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def service(tmp_path: Path, fake_gitlab: FakeGitLab, sink: RecordingSink) -> GitLabService:
    clients = GitLabClients(
        read=FakeApi("read", fake_gitlab),
        write=FakeApi("write", fake_gitlab),
        mr=FakeApi("mr", fake_gitlab),
    )
    return gitlab_service(
        make_settings(tmp_path),
        audit_sink=sink,
        clients=clients,
        git_runner=GitRunner(timeout_seconds=60, allow_local_transport=True),
    )


@pytest.fixture
def workspace(tmp_path: Path):
    ws = WorkspaceManager(tmp_path / "ws").create("wf-1")
    yield ws
    ws.cleanup()


@pytest.fixture
def cloned(service: GitLabService, workspace):
    service.clone_repository(workspace)
    return workspace


@pytest.fixture
def branched(service: GitLabService, cloned):
    service.create_feature_branch(cloned, "US-001", "Reading schedule")
    return cloned


__all__ = ["PermissionDeniedError"]
