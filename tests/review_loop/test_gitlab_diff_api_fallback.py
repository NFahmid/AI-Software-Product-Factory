"""When the clone fails for a temporary reason, the review reads the same diff over the API.

A clone of a large repository can drop half-way (``early EOF``, exit 128) while GitLab itself
answers; the workflow of 2026-12-05 failed exactly so. ``GitLabDiffSource`` then asks the
read-only API for the diff of the run's commit and the changed files' text, with the same head
check. Real git (a local bare remote) and the real service; only the clone is made to fail.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.integrations.gitlab.errors import NetworkError, PermissionDeniedError
from gtaf_factory.integrations.gitlab.models import DiffResult, DiffStatus, FileDiff
from gtaf_factory.orchestrator.review import (
    DiffFailureReason,
    DiffUnavailableError,
    GitLabDiffSource,
)
from tests.engineering.run_support import make_run_env
from tests.review_loop.test_gitlab_diff import engineering_run, push_feature_commit

CLONE_FAILED = NetworkError(
    "git clone failed (exit 128)",
    details={"command": ["git", "clone", "u", "r"], "returncode": 128, "stderr": "early EOF"},
)


class CloneFails:
    """The real service, except that the clone fails and the API answers from ``api_diff``."""

    def __init__(
        self,
        target: Any,
        *,
        clone_error: Exception = CLONE_FAILED,
        api_diff: DiffResult | Exception | None = None,
        files: dict[str, bytes] | None = None,
    ) -> None:
        self._target = target
        self._clone_error = clone_error
        self._api_diff = api_diff
        self._files = files or {}
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    def clone_repository(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("clone_repository")
        raise self._clone_error

    def get_diff_via_api(self, workflow_id: str, head_sha: str, max_bytes: int | None = None):
        self.calls.append("get_diff_via_api")
        if isinstance(self._api_diff, Exception):
            raise self._api_diff
        assert self._api_diff is not None
        return self._api_diff

    def read_file_via_api(self, workflow_id: str, path: str, ref: str) -> bytes:
        self.calls.append(f"read_file_via_api:{path}")
        return self._files[path]


def api_diff(head: str, *files: FileDiff) -> DiffResult:
    return DiffResult(
        base_sha="b" * 40,
        head_sha=head,
        files=list(files),
        files_changed=len(files),
        total_additions=sum(f.additions for f in files),
        total_deletions=0,
        truncated=False,
        max_bytes=100_000,
    )


APP = FileDiff(path="app.py", status=DiffStatus.ADDED, additions=1, patch="+x = 1\n")


def test_a_failed_clone_falls_back_to_the_api(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    gitlab = CloneFails(env.deps.gitlab, api_diff=api_diff(head, APP), files={"app.py": b"x = 1\n"})
    source = GitLabDiffSource(gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]

    diff = source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert diff.head_sha == head and [f.path for f in diff.files] == ["app.py"]
    assert gitlab.calls == ["clone_repository", "get_diff_via_api", "read_file_via_api:app.py"]
    (full,) = source.files_for(head)
    assert (full.path, full.text) == ("app.py", "x = 1\n")
    assert env.run_dirs() == []  # the disposable workspace was removed


def test_an_api_head_that_is_not_the_runs_commit_is_refused(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    gitlab = CloneFails(env.deps.gitlab, api_diff=api_diff("d" * 40, APP))
    source = GitLabDiffSource(gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]

    with pytest.raises(DiffUnavailableError) as raised:
        source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert raised.value.reason is DiffFailureReason.HEAD_MISMATCH


def test_when_the_api_fails_too_the_clone_error_is_reported(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    gitlab = CloneFails(env.deps.gitlab, api_diff=RuntimeError("API down too"))
    source = GitLabDiffSource(gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]

    with pytest.raises(DiffUnavailableError) as raised:
        source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert raised.value.reason is DiffFailureReason.TRANSIENT and raised.value.retryable
    assert raised.value.details["returncode"] == 128  # git's evidence, not the API's


def test_a_clone_failure_a_retry_cannot_cure_does_not_fall_back(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    gitlab = CloneFails(
        env.deps.gitlab,
        clone_error=PermissionDeniedError("git clone failed (exit 128)"),
        api_diff=api_diff(head, APP),
    )
    source = GitLabDiffSource(gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]

    with pytest.raises(DiffUnavailableError) as raised:
        source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert raised.value.reason is DiffFailureReason.PERMISSION_DENIED
    assert "get_diff_via_api" not in gitlab.calls
