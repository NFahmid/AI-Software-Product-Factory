"""A bare remote standing in for GitLab, with the real ``GitLabService`` and service on it.

Only the GitLab REST API is replaced (``gtaf_factory.engineering.local_remote``); git itself runs for real
through the hardened runner, so cloning, fetching, refs and detached checkouts behave as they do
against GitLab.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.engineering.local_remote import (
    LOCAL_PROJECT,
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.orchestrator.local_copies.models import CopyIdentity, LocalCopyConfig
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from tests.policy_support import make_engine

BRANCH = "ai-factory/US-001-reading-schedule"
HOST = "test-host"
GITLAB_URL = "http://localhost"


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class Env:
    """A remote with one commit on ``main`` and a way to add commits to it and to branches."""

    def __init__(
        self,
        tmp_path: Path,
        files: dict[str, str] | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.ws_root = workspace_root or tmp_path / "ws"
        source = tmp_path / "source"
        source.mkdir()
        (source / "README.md").write_text("hello\n", encoding="utf-8")
        (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
        for name, text in (files or {}).items():
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.bare = create_fixture_remote(source, tmp_path / "remote-root")
        self.settings = local_gitlab_settings(str(self.ws_root))
        self.gitlab: GitLabService = local_gitlab_service(self.bare, self.settings, make_engine())
        self.root = tmp_path / "copies"
        self.identity = CopyIdentity(
            gitlab_url=GITLAB_URL, project_path=LOCAL_PROJECT, base_branch="main"
        )
        self._work = 0

    def remote_sha(self, branch: str) -> str:
        return git(self.bare, "rev-parse", f"refs/heads/{branch}")

    def remote_has(self, branch: str) -> bool:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self.bare,
            env=_env(),
            capture_output=True,
            check=False,
        )
        return done.returncode == 0

    def push_commit(self, branch: str, name: str, text: str = "x\n", *, base: str = "main") -> str:
        """Add a file as a new commit on ``branch`` (created from ``base`` when new)."""
        self._work += 1
        work = self.tmp_path / f"work-{self._work}"
        git(self.tmp_path, "clone", "-q", str(self.bare), str(work))
        if self.remote_has(branch):
            git(work, "checkout", "-q", "-B", branch, f"origin/{branch}")
        else:
            git(work, "checkout", "-q", "-B", branch, f"origin/{base}")
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", name)
        git(work, "push", "-q", "origin", f"{branch}:{branch}")
        return git(work, "rev-parse", "HEAD")

    def run(self, iteration: int | None, sha: str, base: str, **overrides: Any) -> dict[str, Any]:
        """The stored engineering run the service reads."""
        content: dict[str, Any] = {
            "iteration": iteration,
            "run_id": f"run-{iteration}",
            "branch": BRANCH,
            "commit_sha": sha,
            "pushed": True,
            "base_sha_before": base,
            "story_id": "US-001",
        }
        content.update(overrides)
        return content

    def service(
        self,
        db: Session,
        *,
        enabled: bool = True,
        soft_limit_bytes: int = 5 * 1024**3,
        host: str = HOST,
        gitlab_for: Callable[[uuid.UUID | None], GitLabService] | None = None,
    ) -> LocalCopyService:
        @contextmanager
        def session() -> Iterator[Session]:
            try:
                yield db
            finally:
                db.rollback()

        return LocalCopyService(
            session,
            LocalCopyConfig(enabled=enabled, root=self.root, soft_limit_bytes=soft_limit_bytes),
            host=host,
            gitlab_for=gitlab_for or (lambda _connection: self.gitlab),
        )
