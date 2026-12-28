"""Shared fixtures for the repo profile tests: a tiny source repository on a local bare remote.

Git runs for real (clone, rev-parse) through the real ``GitLabService``; only the GitLab REST API is
the local stand-in from ``gtaf_factory.engineering.local_remote``. The language model is ``FakeLLMProvider``.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.repo_profile.agent import RepoProfileAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.session import engine as db_engine
from gtaf_factory.engineering.local_remote import (
    LOCAL_PROJECT,
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.policy_support import make_engine

README = "# Reading Schedule\n\nSchedules reading sessions and tracks streaks.\n"
PYPROJECT = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n\n[tool.ruff]\nline-length = 100\n'
PACKAGE_JSON = json.dumps({"scripts": {"test": "jest", "lint": "eslint .", "postinstall": "x"}})


def write_source(root: Path) -> Path:
    files = {
        "README.md": README,
        "pyproject.toml": PYPROJECT,
        "package.json": PACKAGE_JSON,
        "Makefile": "test:\n\tpytest\n\nbuild:\n\tpython -m build\n\nVAR := 1\n",
        "src/schedule.py": "def schedule():\n    return []\n",
        "src/streaks.py": "def streak():\n    return 0\n",
        "docs/architecture.md": "# Architecture\n\nA Python service in src/.\n",
        # Never read, never listed, never sent to the model.
        ".env": "API_KEY=super-secret-value-123\n",
        "id_rsa": "-----BEGIN " + "PRIVATE KEY-----\nxx\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def analysis_json(**overrides: object) -> str:
    body: dict[str, object] = {
        "summary": "A Python service that schedules reading sessions and tracks streaks.",
        "key_modules": [{"path": "src", "responsibility": "Scheduling and streak logic."}],
        "features": [
            {
                "name": "Session scheduling",
                "description": "Schedules reading sessions.",
                "evidence_paths": ["src/schedule.py"],
            },
            {
                "name": "Streak tracking",
                "description": "Counts consecutive reading days.",
                "evidence_paths": ["src/streaks.py"],
            },
        ],
        "conventions": ["Python modules live under src/", "Tests run with pytest"],
        "constraints": ["Python service; no web UI in this repository"],
    }
    body.update(overrides)
    return json.dumps(body)


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


def make_workflow(db: Session) -> Workflow:
    workflow = Workflow(name="Profile test", created_by="tester@example.com")
    db.add(workflow)
    db.flush()
    return workflow


class Env:
    """A bare remote with one commit, a GitLab service on it, and a way to add commits."""

    def __init__(self, tmp_path: Path, *, only_secrets: bool = False) -> None:
        self.tmp_path = tmp_path
        if only_secrets:  # a repository with nothing worth profiling (only a denied file)
            self.source = tmp_path / "source"
            self.source.mkdir()
            # (a .env file would not even be copied into the fixture remote)
            (self.source / "server.key").write_text("not a real key\n", encoding="utf-8")
        else:
            self.source = write_source(tmp_path / "source")
        self.bare = create_fixture_remote(self.source, tmp_path / "remote-root")
        self.workspaces = WorkspaceManager(tmp_path / "ws")
        self.settings = local_gitlab_settings(str(self.workspaces.root))
        self.gitlab: GitLabService = local_gitlab_service(self.bare, self.settings, make_engine())

    def head(self) -> str:
        done = subprocess.run(
            ["git", "rev-parse", "refs/heads/main"],
            cwd=self.bare,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def push_commit(self, name: str, text: str) -> str:
        """Add a file to ``main`` on the remote and return the new head SHA."""
        clone = self.tmp_path / f"work-{name}"
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        full = {**os.environ, **env}
        subprocess.run(["git", "clone", "-q", str(self.bare), str(clone)], check=True, env=full)
        (clone / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=clone, check=True, env=full)
        subprocess.run(["git", "commit", "-qm", name], cwd=clone, check=True, env=full)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=clone, check=True, env=full)
        return self.head()

    def service(
        self,
        db: Session,
        fake: FakeLLMProvider,
        *,
        gitlab: object | None = None,
        retries: int = 2,
        stack_onboarding: bool = False,
        progress: ProgressSink | None = None,
    ) -> RepoProfileService:
        return RepoProfileService(
            db,
            gitlab or self.gitlab,  # type: ignore[arg-type]
            self.workspaces,
            RepoProfileAgent(fake),
            Settings(repo_profile_max_validation_retries=retries),
            sleep=lambda _s: None,
            stack_onboarding=stack_onboarding,
            progress=progress,
        )


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


__all__ = ["LOCAL_PROJECT", "Env", "analysis_json", "make_workflow", "write_source"]
